#!/usr/bin/env python3
"""FindMy Browser Keeper — resident-Chrome keeper for iCloud Find My.

Design: see findmy-browser/PLAN.md (repo).

Core idea: a REAL Chrome keeps a trusted-browser iCloud session in a
persistent profile (%LOCALAPPDATA%\\FindMyBrowser\\profile). The keeper
attaches over CDP, polls the Find My web service (FMIP) from inside the
page context every N minutes, and writes location/history/status to
%LOCALAPPDATA%\\FindMyBrowser\\state.

Security invariants (from PLAN.md — do not violate):
  * This script NEVER stores or types an Apple password. The first login is
    done by the user with a passkey (Windows Hello) in the headed window
    opened by `setup` / `renew`.
  * A daemon run NEVER opens a headed window on its own; when the session
    lapses it sets NEEDS_LOGIN and waits (re-checking every 5 min) instead
    of trying to log in.
  * All state (profile, cookies, logs) lives outside the repo.

Subcommands:
  setup    Open a headed window for the user to sign in (passkey) once.
  renew    Same as setup — use when status says NEEDS_LOGIN.
  run      Headless daemon: poll Find My, write state. (Task Scheduler.)
  status   Print current state + recent log lines.
"""
from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

# ─── Paths & constants ────────────────────────────────────────────────────

BASE = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".local" / "share"))) / "FindMyBrowser"
PROFILE_DIR = BASE / "profile"
STATE_DIR = BASE / "state"
LOG_DIR = BASE / "logs"

CDP_PORT = 9333
FINDMY_URL = "https://www.icloud.com/find"
VALIDATE_URL = "https://setup.icloud.com/setup/ws/1/validate"

DEFAULT_FMIP = {
    # Captured from the real app 2026-12-14 (probe during first logins):
    #   host p39-fmipweb, FMIP app build 2638Build19. dsid + a stable
    #   client_id live in state/fmip_override.json (account identifiers
    #   never go into the repo).
    "endpoint": "https://p39-fmipweb.icloud.com/fmipservice/client/web/refreshClient",
    "client_build_number": "2638Build19",
    "dsid": "",
    "client_id": "",
    "poll_seconds": 300,       # 5 min: FMIP web session idle-expires in
                               # ~8-17 min (HA core #190817) — keepalive via
                               # refreshClient, not 15-min polls
    "quiet_start": 23,         # local hour; no proactive locate 23:00–06:59
    "quiet_end": 7,
}
HISTORY_DAYS = 30
SESSION_RECHECK_SECONDS = 300  # NEEDS_LOGIN idle loop cadence

log = logging.getLogger("findmy-keeper")


# ─── Pure helpers (unit-tested, no side effects) ──────────────────────────

def in_quiet_hours(hour: int, quiet_start: int, quiet_end: int) -> bool:
    """True when `hour` (0-23 local) falls inside the quiet window.
    Handles the wrap-around case (start=23, end=7)."""
    if quiet_start == quiet_end:
        return False
    if quiet_start < quiet_end:
        return quiet_start <= hour < quiet_end
    return hour >= quiet_start or hour < quiet_end


def seconds_until_exit_quiet(hour: int, quiet_start: int, quiet_end: int) -> int:
    """Approx seconds until the quiet window ends at quiet_end:00 local.
    Handles the wrap-around evening case (23 → 7 must yield ~8h, not −16h)."""
    delta_hours = quiet_end - hour
    if delta_hours <= 0:
        delta_hours += 24
    return delta_hours * 3600


def pick_devices(devices: list, mapping: dict | None):
    """Map {label: id-or-name substring} onto device dicts.

    Returns [(label, device)] for every mapping entry that matched. When no
    mapping matches (or mapping is empty), falls back to the FIRST device
    that actually has a location, labelled "device". Devices without a
    location are never auto-selected (battery-only entries stay in raw)."""
    out = []
    for label, needle in (mapping or {}).items():
        needle = (needle or "").strip().lower()
        if not needle:
            continue
        for d in devices:
            blob = f"{d.get('id','')} {d.get('name','')}".lower()
            if needle in blob:
                out.append((label, d))
                break
    if not out:
        for d in devices:
            if d.get("location"):
                out.append(("device", d))
                break
    return out


def prune_history_lines(lines: list, cutoff_iso: str) -> list:
    """Keep history lines whose "t" >= cutoff_iso. Drops malformed lines."""
    kept = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            t = rec.get("t", "")
            if t >= cutoff_iso:  # ISO-8601 strings compare lexicographically
                kept.append(line)
        except (json.JSONDecodeError, TypeError):
            continue
    return kept


def parse_apple_time(ms: int | None) -> str:
    """Apple FMIP timestamps are epoch MILLISECONDS → ISO-8601 UTC string."""
    if not ms:
        return ""
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat()
    except (ValueError, OSError, OverflowError):
        return ""


def scale_coords(rx: float, ry: float, width: int, height: int) -> tuple:
    """Door-page click ratios (0..1 of the displayed screenshot) → page
    pixel coordinates. Screenshot pixels == CSS pixels at scale 1."""
    def clamp(v: float) -> float:
        return 0.0 if v < 0 else 1.0 if v > 1 else float(v)
    return round(clamp(rx) * width), round(clamp(ry) * height)


def _door_token_ok(provided: str, expected: str) -> bool:
    """Constant-time token check for the login door (no timing oracle)."""
    return bool(expected) and hmac.compare_digest(provided or "", expected)


# ─── State / config IO ────────────────────────────────────────────────────

def ensure_dirs(base: Path = BASE) -> Path:
    for d in (base, base / "profile", base / "state", base / "logs"):
        d.mkdir(parents=True, exist_ok=True)
    return base


def _repo_dir() -> Path:
    return Path(__file__).resolve().parent


def load_fmip_config(base: Path = BASE) -> dict:
    """Defaults + optional state/fmip_override.json (written by probe)."""
    cfg = dict(DEFAULT_FMIP)
    override_file = base / "state" / "fmip_override.json"
    if override_file.exists():
        try:
            cfg.update(json.loads(override_file.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            pass
    return cfg


def load_device_mapping(base: Path = BASE) -> dict:
    """devices.json next to the script, else state/devices.json."""
    for p in (_repo_dir() / "devices.json", base / "state" / "devices.json"):
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                return data.get("mapping", {}) if isinstance(data, dict) else {}
            except (json.JSONDecodeError, OSError):
                pass
    return {}


def write_json_atomic(path: Path, obj: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def read_status(base: Path = BASE) -> dict:
    p = base / "state" / "status.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def write_status(state: str, base: Path = BASE, **extra) -> None:
    ensure_dirs(base)
    payload = {
        "state": state,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "pid": os.getpid(),
        **extra,
    }
    write_json_atomic(base / "state" / "status.json", payload)


# ─── Lock ──────────────────────────────────────────────────────────────────

class LockHeld(RuntimeError):
    pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            r = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                capture_output=True, text=True, timeout=10,
            )
            return str(pid) in (r.stdout or "")
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def acquire_lock(base: Path = BASE) -> None:
    """Exclusive keeper lock (one process owns the session)."""
    ensure_dirs(base)
    lock_path = base / "keeper.lock"
    if lock_path.exists():
        try:
            info = json.loads(lock_path.read_text(encoding="utf-8"))
            pid = int(info.get("pid", -1))
        except (json.JSONDecodeError, ValueError, OSError):
            pid = -1
        if _pid_alive(pid):
            raise LockHeld(f"keeper already running (pid {pid})")
        # stale lock — steal it
    lock_path.write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")


def release_lock(base: Path = BASE) -> None:
    try:
        (base / "keeper.lock").unlink(missing_ok=True)
    except OSError:
        pass


# ─── Chrome process management ────────────────────────────────────────────

def find_chrome() -> str:
    candidates = [
        Path(os.environ.get("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
        # Edge fallback (Chromium, same CDP surface)
        Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft/Edge/Application/msedge.exe",
        Path(os.environ.get("PROGRAMFILES", "")) / "Microsoft/Edge/Application/msedge.exe",
    ]
    for p in candidates:
        if p.exists():
            return str(p)
    raise FileNotFoundError("Google Chrome (or Edge) not found")


def cdp_ready(port: int = CDP_PORT, timeout: float = 2.0) -> bool:
    try:
        with urlopen(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def spawn_chrome(headed: bool = True, port: int = CDP_PORT, offscreen: bool = False) -> subprocess.Popen:
    """Spawn Chrome with MINIMAL flags (PLAN: no automation flags — Apple
    binds the session to an ordinary Chrome fingerprint).
    offscreen=True parks the headed window far off-screen: the window
    exists (FMIP app timers/page behave like a real headed tab — proven
    by the brief-attach experiment) without covering the desktop."""
    chrome = find_chrome()
    args = [
        chrome,
        f"--user-data-dir={PROFILE_DIR}",
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if not headed:
        args.append("--headless=new")
    elif offscreen:
        args += ["--window-position=-32000,-32000", "--window-size=1280,800"]
    log.info("Spawning Chrome: %s", " ".join(args[1:]))
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 30
    while time.time() < deadline:
        if cdp_ready(port):
            return proc
        if proc.poll() is not None:
            raise RuntimeError(f"Chrome exited immediately (code {proc.returncode})")
        time.sleep(0.5)
    raise RuntimeError("Chrome CDP endpoint never came up")


def wait_for_session_page(base: Path = BASE):
    """Attach via CDP; return (playwright, browser, page) with the Find My
    tab open. Reuses an existing icloud.com/find tab when present."""
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")
    ctx = browser.contexts[0] if browser.contexts else browser.new_context()
    page = next((p for p in ctx.pages if "icloud.com/find" in p.url), None)
    if page is None:
        page = ctx.new_page()
        page.goto(FINDMY_URL, wait_until="domcontentloaded", timeout=60_000)
    page.set_default_timeout(30_000)
    # Watch the app's own FMIP traffic: the basis for session_is_live().
    try:
        page.on("response", _fmip_watch_handler)
    except Exception:
        pass
    return pw, browser, page


# ─── Session & FMIP polling ───────────────────────────────────────────────
# Live signal = the app's OWN refreshClient calls succeeding recently.
# Diagnosis 2026-12-14: (1) synthetic /validate fetches never return 200
# (app calls carry clientId/requestId params); (2) the sign-in iframe is
# ALWAYS in the DOM (hidden when authenticated) so presence checks lie;
# (3) the FMIP session dies ~90s after login regardless — whether merely
# ATTACHING Playwright/CDP is the killer is what probe_survival.py tests.
_FMIP_WATCH = {"last_ok": 0.0}


def _fmip_watch_handler(resp) -> None:
    try:
        if "refreshClient" in resp.url and resp.status == 200:
            _FMIP_WATCH["last_ok"] = time.time()
    except Exception:
        pass


def session_is_live(page=None) -> bool:
    """Live == the idmsa sign-in iframe is absent or HIDDEN.

    Diagnosis 2026-12-14 (three logins + survival experiment): the sign-in
    iframe is always in the DOM (hidden via visibility once authenticated),
    so presence checks lie. Visibility is the truthful signal — BUT the
    survival experiment proved that merely STAYING ATTACHED via
    Playwright/CDP kills the FMIP session in ~90s (6-min no-attach control
    survived fine). Prefer poll_once()'s refreshClient status as truth in
    the daemon; this helper is only a convenience for setup/door flows."""
    try:
        return page.evaluate("""() => {
            const f = document.querySelector('iframe[src*="idmsa.apple.com"]');
            if (!f) return true;
            const cs = getComputedStyle(f);
            const r = f.getBoundingClientRect();
            return cs.visibility === 'hidden' || cs.display === 'none'
                || (r.width === 0 && r.height === 0);
        }""")
    except Exception:
        return False


# Executed inside the page: refreshClient directly with the captured
# account parameters (p39 host / 2638Build19 / dsid — see fmip_override.json,
# auto-discovered by probe_traffic.py from the real app's own URLs).
# NO synthetic /validate call: malformed validates appear to poison the
# FMIP session (2026-12-14 diagnosis). On 421 we retry once behind an
# initClient call (the app's own login sequence), then give up → NEEDS_LOGIN.
_FETCH_JS = """async (cfg) => {
    const base = cfg.endpoint;  // .../fmipservice/client/web/refreshClient
    const mk = (action) => {
        const u = new URL(base.replace(/refreshClient$/, action));
        u.searchParams.set('clientBuildNumber', String(cfg.client_build_number));
        u.searchParams.set('clientMasteringNumber', String(cfg.client_build_number));
        u.searchParams.set('clientId', String(cfg.client_id || ''));
        u.searchParams.set('dsid', String(cfg.dsid || ''));
        return u.toString();
    };
    const call = async (action) => {
        const r = await fetch(mk(action), { method: 'POST', credentials: 'include' });
        return r;
    };
    try {
        let r = null;
        // Fresh headless page: the app still has to run accountLogin +
        // initClient itself before refreshClient works (observed 450 when
        // racing it). Retry with backoff until the app session is ready.
        for (let attempt = 0; attempt < 6; attempt++) {
            r = await call('refreshClient');
            if (r.status === 421 || r.status === 450) {
                const init = await call('initClient');
                if (init.ok) r = await call('refreshClient');
            }
            if (r.ok) break;
            if (attempt < 5) await new Promise(res => setTimeout(res, 5000));
        }
        if (!r.ok) {
            const body = await r.text().catch(() => '');
            return { error: 'refresh_' + r.status + ': ' + body.slice(0, 300) };
        }
        const j = await r.json();
        const apps = (j && j.apps) || {};
        const fm = apps.findmyiPhone || apps.FindMyiPhone || {};
        const devs = fm.devices || [];
        return {
            devices: devs.map(d => ({
                id: d.id || '',
                name: d.deviceDisplayName || d.name || '',
                model: d.modelDisplayName || '',
                battery: (typeof d.batteryLevel === 'number') ? d.batteryLevel : null,
                batteryState: d.batteryLevelState || '',
                deviceStatus: d.deviceStatus || '',
                location: d.location ? {
                    lat: d.location.latitude,
                    lon: d.location.longitude,
                    time: d.location.timeStamp || null,
                    acc: d.location.horizontalAccuracy,
                    finished: !!d.location.locationFinished,
                } : null,
            })),
        };
    } catch (e) {
        return { error: String(e) };
    }
}"""


def poll_once(page, fmip_cfg: dict) -> dict:
    """One FMIP round-trip. Returns {devices:[...]} or {error:...}."""
    try:
        res = page.evaluate(_FETCH_JS, fmip_cfg)
    except Exception as e:  # navigation died, CDP hiccup, timeout…
        return {"error": f"evaluate: {e}"}
    if isinstance(res, dict) and not res.get("error"):
        _FMIP_WATCH["last_ok"] = time.time()
    return res


def _norm_device(raw: dict) -> dict:
    loc = raw.get("location") or {}
    return {
        "id": raw.get("id", ""),
        "name": raw.get("name", ""),
        "model": raw.get("model", ""),
        "battery": raw.get("battery"),
        "batteryState": raw.get("batteryState", ""),
        "status": raw.get("deviceStatus", ""),
        "location": {
            "lat": loc.get("lat"),
            "lon": loc.get("lon"),
            "time": parse_apple_time(loc.get("time")),
            "acc": loc.get("acc"),
        } if loc.get("lat") is not None else None,
    }


def record_poll(base: Path, devices_raw: list, mapping: dict) -> None:
    """Write location.json + append history.jsonl for matched devices."""
    devices = [_norm_device(d) for d in devices_raw]
    selected = pick_devices(devices, mapping)
    now_iso = datetime.now().isoformat(timespec="seconds")

    write_json_atomic(base / "state" / "location.json", {
        "updated_at": now_iso,
        "device_count": len(devices),
        "selected": [label for label, _ in selected],
        "devices": devices,
    })

    hist_file = base / "state" / "history.jsonl"
    lines = hist_file.read_text(encoding="utf-8").splitlines() if hist_file.exists() else []
    cutoff = (datetime.now(timezone.utc) - timedelta(days=HISTORY_DAYS)).isoformat()
    new_lines = []
    for label, d in selected:
        loc = d.get("location")
        if not loc or loc.get("lat") is None:
            continue
        new_lines.append(json.dumps({
            "t": loc.get("time") or now_iso,   # Apple's own timestamp first
            "device": label,
            "device_id": d.get("id", ""),
            "lat": loc.get("lat"), "lon": loc.get("lon"),
            "acc": loc.get("acc"), "battery": d.get("battery"),
        }, ensure_ascii=False))
    prune = prune_history_lines(lines + new_lines, cutoff)
    hist_file.write_text("\n".join(prune) + ("\n" if prune else ""), encoding="utf-8")


# ─── Toast (best-effort) ──────────────────────────────────────────────────

def toast(title: str, body: str) -> None:
    """Windows toast notification; silently no-ops on failure."""
    if os.name != "nt":
        return
    def esc(s: str) -> str:
        return s.replace("'", "''")[:120]
    ps = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
        "ContentType = WindowsRuntime] > $null;"
        "$t = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
        "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
        "$n = $t.GetElementsByTagName('text');"
        f"$n.Item(0).AppendChild($t.CreateTextNode('{esc(title)}')) > $null;"
        f"$n.Item(1).AppendChild($t.CreateTextNode('{esc(body)}')) > $null;"
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($t);"
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
        "'FindMy Keeper').Show($toast)"
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, timeout=20,
        )
    except Exception:
        pass


# ─── Commands ─────────────────────────────────────────────────────────────

# ─── Login door (remote sign-in without sitting at this PC) ───────────────
# Streams screenshots of the keeper's Chrome page to the user's browser and
# forwards mouse/keyboard back via CDP. Used when the user is away (e.g.
# SSH via Terminus) and cannot touch this machine's keyboard — Windows
# Hello biometrics are local-only, so the remote path is: type the Apple ID
# password + the 6-digit code from the iPhone, tick "Trust this browser".
# Playwright's sync API is single-threaded, so HTTP handler threads never
# touch the page directly: they enqueue work that the main thread pumps.

class _DoorBridge:
    """Queue bridge: HTTP threads submit page actions; the main thread
    (door loop) executes them via pump()."""

    def __init__(self, page):
        self.page = page
        self.q: queue.Queue = queue.Queue()

    def call(self, fn, timeout: float = 30.0):
        ev = threading.Event()
        box: dict = {}
        self.q.put((fn, ev, box))
        if not ev.wait(timeout):
            raise TimeoutError("door bridge pump timeout")
        if "error" in box:
            raise box["error"]
        return box.get("result")

    def pump_once(self, timeout: float = 0.05) -> bool:
        try:
            fn, ev, box = self.q.get(timeout=timeout)
        except queue.Empty:
            return False
        try:
            box["result"] = fn(self.page)
        except Exception as e:  # page-level errors go back to the caller
            box["error"] = e
        finally:
            ev.set()
        return True


_DOOR_HTML = """<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>FindMy Login Door</title>
<style>
  body{margin:0;background:#111;color:#eee;font-family:system-ui,sans-serif}
  #bar{position:sticky;top:0;background:#222;padding:8px 12px;font-size:14px;z-index:2}
  #shot{width:100%;height:auto;display:block;cursor:pointer}
  #fbwrap{position:sticky;bottom:0;background:#222;padding:8px 12px}
  input{width:62%;padding:8px;font-size:16px} button{padding:8px 12px;font-size:14px}
</style>
<div id="bar">🖥️ Chrome trên PC của bạn — bấm vào ảnh để click, gõ phím sẽ chuyển tới trang iCloud.
  <span id="st">…</span></div>
<img id="shot" alt="screenshot">
<div id="fbwrap"><input id="fb" placeholder="Ô gõ dự phòng: nhập rồi Enter…">
<button id="paste">Dán từ clipboard</button></div>
<script>
const T = new URLSearchParams(location.search).get('t');
const img = document.getElementById('shot'), st = document.getElementById('st');
function post(path, body){ return fetch(path + '?t=' + T, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)}); }
function pollShot(){ img.src = '/shot?t=' + T + '&r=' + Date.now(); }
setInterval(pollShot, 700); pollShot();
setInterval(async () => { try { const r = await (await fetch('/status?t=' + T)).json();
  st.textContent = r.live ? '✅ ĐÃ ĐĂNG NHẬP — door sẽ tự đóng' : ('Trang: ' + r.url); } catch(e){} }, 3000);
img.addEventListener('click', async e => {
  const r = img.getBoundingClientRect();
  await post('/mouse', {rx:(e.clientX-r.left)/r.width, ry:(e.clientY-r.top)/r.height});
  pollShot();
});
let buf = '', timer = null;
const specials = {Enter:1,Backspace:1,Tab:1,Escape:1,ArrowLeft:1,ArrowRight:1,ArrowUp:1,ArrowDown:1,Delete:1};
document.addEventListener('keydown', e => {
  if (document.activeElement === document.getElementById('fb')) return;
  if (specials[e.key]) { e.preventDefault(); clearTimeout(timer); buf = '';
    post('/key', {key: e.key}); return; }
  if (e.key.length === 1) { buf += e.key; clearTimeout(timer);
    timer = setTimeout(() => { post('/type', {text: buf}); buf = ''; }, 180); }
});
const fb = document.getElementById('fb');
fb.addEventListener('keydown', e => { if (e.key === 'Enter') { const v = fb.value; fb.value = '';
  if (v) post('/type', {text: v}); }});
document.getElementById('paste').onclick = async () => {
  try { const t = await navigator.clipboard.readText();
    if (t) await post('/type', {text: t}); }
  catch(e){ st.textContent = 'Clipboard bị chặn — dán vào ô dự phòng.'; } };
</script>"""


def _make_door_handler(bridge: _DoorBridge, token: str):
    class DoorHandler(BaseHTTPRequestHandler):
        def log_message(self, *a):  # keep console clean
            pass

        def _tok_ok(self, qs) -> bool:
            provided = (qs.get("t") or [""])[0] or self.headers.get("X-Door-Token", "")
            return _door_token_ok(provided, token)

        def _send(self, code: int, body, ctype: str = "application/json"):
            data = body if isinstance(body, (bytes, bytearray)) \
                else json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _json_body(self) -> dict:
            try:
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n) or b"{}") if n else {}
            except Exception:
                return {}

        def do_GET(self):
            u = urlsplit(self.path)
            qs = parse_qs(u.query)
            if not self._tok_ok(qs):
                return self._send(403, {"error": "bad token"})
            if u.path == "/shot":
                try:
                    shot = bridge.call(lambda p: p.screenshot(type="jpeg", quality=50))
                except Exception as e:
                    return self._send(500, {"error": str(e)})
                return self._send(200, shot, "image/jpeg")
            if u.path == "/status":
                try:
                    live, url = bridge.call(lambda p: (session_is_live(p), p.url))
                except Exception as e:
                    live, url = False, str(e)
                return self._send(200, {"live": live, "url": url})
            if u.path in ("/", "/index.html"):
                return self._send(200, _DOOR_HTML.encode("utf-8"),
                                  "text/html; charset=utf-8")
            return self._send(404, {"error": "not found"})

        def do_POST(self):
            u = urlsplit(self.path)
            qs = parse_qs(u.query)
            if not self._tok_ok(qs):
                return self._send(403, {"error": "bad token"})
            body = self._json_body()
            try:
                if u.path == "/mouse":
                    rx = float(body.get("rx", 0))
                    ry = float(body.get("ry", 0))
                    def act(p):
                        vs = p.viewport_size or {"width": 1280, "height": 720}
                        x, y = scale_coords(rx, ry, vs["width"], vs["height"])
                        p.mouse.click(x, y)
                    bridge.call(act)
                elif u.path == "/type":
                    text = str(body.get("text", ""))[:500]
                    if text:
                        bridge.call(lambda p: p.keyboard.type(text, delay=15))
                elif u.path == "/key":
                    bridge.call(lambda p: p.keyboard.press(str(body.get("key", "Enter"))))
                else:
                    return self._send(404, {"error": "not found"})
            except Exception as e:
                return self._send(500, {"error": str(e)})
            return self._send(200, {"ok": True})

    return DoorHandler


def find_cloudflared() -> str | None:
    """PATH lookup, plus the standard MSI install locations (winget's
    install does not always refresh PATH for already-running parents)."""
    found = shutil.which("cloudflared")
    if found:
        return found
    for root_name in ("PROGRAMFILES", "PROGRAMFILES(X86)"):
        p = Path(os.environ.get(root_name, "")) / "cloudflared" / "cloudflared.exe"
        if p.exists():
            return str(p)
    return None


def _start_tunnel(port: int, attempts: int = 3, wait_s: float = 150.0):
    """cloudflared quick tunnel → (proc, public_url|None).

    trycloudflare rate-limits tunnel creation per egress IP (HTTP 429 —
    observed on this machine 2026-12-14), so retry with backoff instead of
    failing on the first 429. The URL is a capability URL (random
    subdomain) — treat it like a password."""
    exe = find_cloudflared()
    if not exe:
        raise FileNotFoundError(
            "cloudflared not found — cài: winget install --id Cloudflare.cloudflared -e")
    deadline = time.time() + wait_s
    last_proc = None
    for attempt in range(1, attempts + 1):
        proc = subprocess.Popen(
            [exe, "tunnel", "--url", f"http://127.0.0.1:{port}", "--no-autoupdate"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            encoding="utf-8", errors="replace", bufsize=1,
        )
        last_proc = proc
        state = {"url": None, "rate_limited": False}

        def reader(p=proc, st=state):
            try:
                for line in iter(p.stdout.readline, ""):  # type: ignore[union-attr]
                    if "429" in line or "Tunnelstore request failed" in line:
                        st["rate_limited"] = True
                    m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line or "")
                    if m and not st["url"]:
                        st["url"] = m.group(0)
            except Exception:
                pass

        threading.Thread(target=reader, daemon=True).start()
        while time.time() < deadline and not state["url"]:
            if proc.poll() is not None:
                break
            if state["rate_limited"]:
                break
            time.sleep(0.3)
        if state["url"]:
            return proc, state["url"]
        # failed attempt: kill it, back off, retry (429 clears unpredictably)
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        left = deadline - time.time()
        if left <= 5 or attempt == attempts:
            break
        backoff = min(20 * attempt, left - 2)
        log.warning("quick tunnel attempt %d failed (429?) — retry sau %.0fs", attempt, backoff)
        time.sleep(max(backoff, 1))
    return last_proc, None


def cmd_login_door(args) -> int:
    """Remote sign-in door: streams the keeper Chrome page to the user's
    browser (locally or via Cloudflare quick tunnel) and forwards input.
    Auto-closes as soon as the iCloud session is live — the user just types
    the Apple ID password + 2FA code from their phone into the door."""
    base = ensure_dirs()
    _setup_logging(base)
    try:
        acquire_lock(base)
    except LockHeld as e:
        print(f"✗ {e} — dừng daemon trước khi mở door.")
        return 1
    _install_signal_handlers()

    launched = None
    pw = browser = None
    server = None
    tunnel_proc = None
    try:
        if not cdp_ready():
            launched = spawn_chrome(headed=True, offscreen=True)
        pw, browser, page = wait_for_session_page(base)
        bridge = _DoorBridge(page)
        token = secrets.token_urlsafe(24)

        if args.public_url:
            # Tunnel managed externally (named tunnel run separately, or any
            # other HTTPS front door) — the door just prints this address.
            pub = args.public_url.rstrip("/")
        elif args.tunnel:
            tunnel_proc, pub = _start_tunnel(args.port)
            if not pub:
                print("✗ cloudflared quick tunnel không tạo được URL (thường do 429 rate-limit ở IP này).")
                print("  Cách khác: tạo named tunnel một lần (xem README) rồi chạy với")
                print("  --public-url https://door.example.com của bạn.")
                return 2
        else:
            pub = f"http://127.0.0.1:{args.port}"

        server = ThreadingHTTPServer(("127.0.0.1", args.port),
                                     _make_door_handler(bridge, token))
        threading.Thread(target=server.serve_forever, daemon=True).start()

        print("\n=== FindMy Login Door ===")
        print(f"Mở link này trên trình duyệt của bạn (điện thoại/laptop):\n\n  {pub}/?t={token}\n")
        print("• Đăng nhập iCloud: nhập Apple ID + MẬT KHẨU THẬT (không phải")
        print("  app-specific password) → mã 2FA từ iPhone → tick 'Trust this browser'.")
        print("• Không có Windows Hello trên máy này: passkey không dùng được,")
        print("  đường mật khẩu + mã là đường chuẩn cho door.")
        print(("• Door tự đóng ngay khi đăng nhập xong (tối đa %g phút). Ai có link"
               " + token đều điều khiển được Chrome — chỉ chia sẻ link này cho chính bạn.\n")
              % args.minutes)
        toast("FindMy Keeper", "Login door đang mở — đăng nhập iCloud qua link trong terminal.")

        deadline = time.time() + args.minutes * 60
        last_check = 0.0
        while time.time() < deadline:
            bridge.pump_once(timeout=0.1)
            if time.time() - last_check >= 3:
                last_check = time.time()
                if session_is_live(page):
                    print("✅ Phiên iCloud đã sẵn sàng — door đóng, chạy 'keeper.py run' để poll.")
                    write_status("ready", base)
                    toast("FindMy Keeper", "Đăng nhập từ xa thành công. Chạy keeper.py run.")
                    break
        else:
            print("⏰ Door hết giờ mà chưa đăng nhập xong — mở lại khi sẵn sàng.")
    except KeyboardInterrupt:
        print("\nĐã đóng door theo yêu cầu.")
    finally:
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
        if tunnel_proc is not None and tunnel_proc.poll() is None:
            tunnel_proc.terminate()
        if pw is not None:
            # Detach only — Chrome stays up with the trusted session so the
            # next `keeper.py run` attaches straight to it.
            _teardown(pw, browser, None)
        release_lock(base)
    return 0


def cmd_setup(args) -> int:
    """Open a HEADED window; the user signs in with a passkey themselves.
    The script never touches credentials — it only waits for the session."""
    base = ensure_dirs()
    try:
        acquire_lock(base)
    except LockHeld as e:
        print(f"✗ {e}")
        return 1
    _install_signal_handlers()
    launched = None
    pw = browser = None
    try:
        if not cdp_ready():
            launched = spawn_chrome(headed=True)
        pw, browser, page = wait_for_session_page(base)
        if launched is None:
            _bring_onscreen(browser, page)  # daemon's offscreen window → visible for login
        if getattr(args, "probe", False):
            probe_file = base / "state" / "fmip_capture.jsonl"
            seen_paths: set = set()

            def _on_resp(resp, _file=probe_file, _seen=seen_paths):
                try:
                    url = resp.url
                except Exception:
                    return
                if not any(k in url for k in ("fmip", "icloud.com", "appleid.apple.com",
                                              "setup.icloud", "idmsa.apple.com")):
                    return
                is_fmip = "fmip" in url or "validate" in url or "refreshClient" in url
                key = (resp.request.method, url.split("?")[0])
                if not is_fmip and key in _seen:
                    return
                _seen.add(key)
                rec = {"t": datetime.now().isoformat(timespec="seconds"),
                       "method": resp.request.method, "status": resp.status,
                       "url": url[:500]}
                try:
                    with _file.open("a", encoding="utf-8") as f:
                        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                except OSError:
                    pass

            page.on("response", _on_resp)
            print(f"→ Probe ON: ghi traffic vào {probe_file}")
        print("\n=== FindMy Keeper — đăng nhập ===")
        print("1. Trong cửa sổ Chrome vừa mở, đăng nhập iCloud:")
        print("   - Có Windows Hello: chọn 'Sign in with a passkey'.")
        print("   - Không có: nhập Apple ID + MẬT KHẨU THẬT + mã 2FA từ iPhone")
        print("     (app-specific password KHÔNG dùng được cho web sign-in).")
        print("   Hoặc không cần ngồi tại máy: 'keeper.py login-door --tunnel'.")
        print("2. QUAN TRỌNG: tick 'Trust this browser' khi Apple hỏi.")
        print("3. Script tự phát hiện khi đăng nhập xong — không cần bấm gì thêm.")
        print("   (Chờ tối đa %ds…)\n" % args.wait)
        deadline = time.time() + args.wait
        last_log = 0.0
        live_since: float | None = None
        live_streak = 0
        observe = getattr(args, "observe", 0) or 0
        fmip_cfg = load_fmip_config(base)
        while time.time() < deadline:
            live = session_is_live(page)
            now_t = time.time()
            # Require TWO consecutive live checks before trusting it: on a
            # fresh page the sign-in iframe takes seconds to inject, so a
            # single iframe-absent read is a false positive (observed
            # 2026-12-14: "died after 16s" on a page nobody had logged into).
            live_streak = live_streak + 1 if live else 0
            if live_streak >= 2 and live_since is None:
                live_since = now_t
                print("✅ Phiên iCloud đã sẵn sàng (trusted web session).")
                write_status("ready", base)
                toast("FindMy Keeper", "Đăng nhập iCloud thành công — chạy 'keeper.py run' để bắt đầu poll.")
                if not observe:
                    if sys.stdin.isatty():
                        try:
                            input("Nhấn Enter để đóng cửa sổ Chrome (profile vẫn được giữ)… ")
                        except EOFError:
                            pass
                    else:
                        print("→ Phiên đã sẵn sàng. Chrome sẽ đóng (profile/session được giữ trên đĩa).")
                    break
                print(f"→ Observe mode: theo dõi phiên trong {observe}s (đo tuổi thọ phiên)…")
            if live_since is not None:
                if not live:
                    died_after = now_t - live_since
                    print(f"⚠ Session died after {died_after:.0f}s — xem fmip_capture.jsonl để biết endpoint nào trả lỗi cuối.")
                    write_status("needs_login", base, last_error=f"died_after_{died_after:.0f}s")
                    break
                # Real FMIP poll each iteration: acts as keepalive AND
                # captures the exact death signature (status + body snippet).
                res = poll_once(page, fmip_cfg)
                if res.get("error"):
                    print(f"   poll@{now_t - live_since:.0f}s ERROR: {res['error']}")
                else:
                    print(f"   poll@{now_t - live_since:.0f}s OK devices={len(res.get('devices', []))}")
                if observe and now_t - live_since >= observe:
                    print(f"✅ Session survived observation window ({observe}s) — phiên bền.")
                    break
            elif now_t - last_log > 15:
                log.info("Waiting for sign-in…")
                last_log = now_t
            time.sleep(15)
        else:
            print("⏰ Hết thời gian chờ — chưa thấy phiên iCloud. Chạy lại 'setup'.")
    except KeyboardInterrupt:
        print("\nĐã dừng theo yêu cầu.")
    finally:
        if pw is not None:
            # Detach ONLY — never terminate Chrome here. The FMIP session
            # lives in this Chrome process (title-watch experiment
            # 2026-12-16: a fresh Chrome does NOT restore the session);
            # the daemon attaches briefly to this same process forever.
            _teardown(pw, browser, None)
        release_lock(base)
    return 0


def _bring_onscreen(browser, page) -> None:
    """Move an offscreen keeper window back on-screen (setup/renew)."""
    try:
        page_cdp = page.context.new_cdp_session(page)
        target_id = page_cdp.send("Target.getTargetInfo")["targetInfo"]["targetId"]
        bcdp = browser.new_browser_cdp_session()
        wid = bcdp.send("Browser.getWindowForTarget", {"targetId": target_id})["windowId"]
        bcdp.send("Browser.setWindowBounds", {
            "windowId": wid,
            "bounds": {"left": 80, "top": 80, "width": 1280, "height": 800,
                       "windowState": "normal"},
        })
        page.bring_to_front()
    except Exception:
        pass


def _brief_poll(fmip_cfg: dict) -> dict:
    """One attach-poll-detach cycle against the resident Chrome.

    Proven necessary 2026-12-14/16: a CONTINUOUS Playwright/CDP attach
    kills the FMIP session in ~90s; brief attaches (connect, one
    refreshClient fetch, disconnect) every ~50s survived 6/6 cycles, and
    a fully detached Chrome survived 6 minutes untouched. The daemon
    therefore attaches only for the few seconds each poll needs."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{CDP_PORT}")
        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        page = next((p for p in ctx.pages if "icloud.com/find" in p.url), None)
        if page is None:
            page = ctx.new_page()
            page.goto(FINDMY_URL, wait_until="domcontentloaded", timeout=60_000)
        page.set_default_timeout(30_000)
        res = poll_once(page, fmip_cfg)
        browser.close()
    return res


def cmd_run(args) -> int:
    """Headless daemon, brief-attach model (see _brief_poll).

    Chrome stays DETACHED between polls; each cycle attaches for one
    refreshClient fetch. The 300s cadence doubles as FMIP keepalive
    (idle expiry ~8-17 min) — including overnight: no quiet-hours skip,
    brief attach is the minimal-footprint option that survives."""
    base = ensure_dirs()
    _setup_logging(base)
    try:
        acquire_lock(base)
    except LockHeld as e:
        log.error("%s", e)
        return 1

    fmip = load_fmip_config(base)
    mapping = load_device_mapping(base)
    _install_signal_handlers()
    launched = None
    prev_state = None
    # EVERYTHING after lock acquisition lives inside this try: an interrupt
    # during spawn/attach must still terminate our Chrome and free the lock
    # (found by smoke test 2026-12-13: Ctrl+Break during spawn escaped and
    # leaked the lock + orphaned Chrome).
    try:
        write_status("starting", base)
        while True:
            if not cdp_ready():
                launched = spawn_chrome(headed=True, offscreen=True)
            try:
                result = _brief_poll(fmip)
            except Exception as e:
                result = {"error": f"brief_poll: {e}"}
            err = str(result.get("error") or "")
            if result.get("error") and ("refresh_4" in err or "refresh_-1" in err):
                log.warning("Auth error during poll: %s", err)
                write_status("needs_login", base, last_error=err)
                if prev_state != "needs_login":
                    toast("FindMy Keeper", "Phiên iCloud hết hạn — chạy 'keeper.py renew'.")
                prev_state = "needs_login"
            elif result.get("error"):
                log.warning("Poll error: %s", err)
                write_status("ok", base, last_error=err)
                prev_state = "ok"
            else:
                devices = result.get("devices", [])
                record_poll(base, devices, mapping)
                write_status("ok", base,
                             last_poll=datetime.now().isoformat(timespec="seconds"),
                             device_count=len(devices))
                log.info("Polled %d device(s).", len(devices))
                if prev_state == "needs_login":
                    toast("FindMy Keeper", "Phiên iCloud hoạt động lại — poll tiếp.")
                prev_state = "ok"
            time.sleep(fmip["poll_seconds"])
    except KeyboardInterrupt:
        pass
    finally:
        if launched is not None and launched.poll() is None:
            try:
                launched.terminate()
            except Exception:
                pass
        release_lock(base)
    return 0


def _install_signal_handlers() -> None:
    """Map SIGTERM/SIGBREAK to KeyboardInterrupt so the finally/teardown
    path runs on graceful stops (Ctrl+C already raises KeyboardInterrupt;
    Ctrl+Break on Windows otherwise hard-kills with 0xC000013A, leaking the
    lock and orphaning Chrome). NOTE: Task Scheduler 'End task' uses
    TerminateProcess — nothing can intercept that; recovery then relies on
    the stale-lock-steal + CDP-attach-reuse logic in acquire_lock/spawn."""
    import signal as _signal

    def _handler(signum, frame):  # noqa: ARG001
        raise KeyboardInterrupt

    for sig_name in ("SIGTERM", "SIGBREAK"):
        sig = getattr(_signal, sig_name, None)
        if sig is not None:
            try:
                _signal.signal(sig, _handler)
            except (ValueError, OSError):
                pass  # not main thread — handlers unavailable, loop still fine


def _teardown(pw, browser, launched_proc, interrupted: bool = False) -> None:
    """Close the CDP attach. If WE spawned the Chrome, kill it (daemon exit);
    if we attached to a user-opened one, leave it alone."""
    try:
        browser.close()
    except Exception:
        pass
    try:
        pw.stop()
    except Exception:
        pass
    if launched_proc is not None and launched_proc.poll() is None:
        try:
            launched_proc.terminate()
        except Exception:
            pass


def cmd_status(args) -> int:
    base = ensure_dirs()
    st = read_status(base)
    if not st:
        print("Chưa có status — chạy 'keeper.py setup' rồi 'keeper.py run'.")
    else:
        print(json.dumps(st, ensure_ascii=False, indent=2))
    loc = base / "state" / "location.json"
    if loc.exists():
        print("\n--- location.json ---")
        print(loc.read_text(encoding="utf-8"))
    log_file = base / "logs" / "keeper.log"
    if log_file.exists():
        lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        print("\n--- keeper.log (tail) ---")
        print("\n".join(lines[-10:]))
    return 0


def _setup_logging(base: Path) -> None:
    if log.handlers:
        return
    ensure_dirs(base)
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = RotatingFileHandler(base / "logs" / "keeper.log", maxBytes=5_000_000,
                             backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    log.addHandler(fh)
    log.addHandler(sh)


def main(argv=None) -> int:
    # Vietnamese output on cp1252 Windows consoles would crash — force UTF-8.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    ap = argparse.ArgumentParser(prog="keeper.py", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_setup = sub.add_parser("setup", help="headed passkey login (user does the sign-in)")
    p_setup.add_argument("--wait", type=int, default=600, help="seconds to wait for sign-in")
    p_setup.add_argument("--probe", action="store_true",
                         help="capture FMIP/auth traffic to state/fmip_capture.jsonl during sign-in")
    p_setup.add_argument("--observe", type=int, default=0,
                         help="after sign-in detected, keep observing this many seconds (session-lifetime diagnostic)")
    p_setup.set_defaults(fn=cmd_setup)
    p_renew = sub.add_parser("renew", help="alias of setup — re-auth after NEEDS_LOGIN")
    p_renew.add_argument("--wait", type=int, default=600)
    p_renew.add_argument("--probe", action="store_true")
    p_renew.add_argument("--observe", type=int, default=0)
    p_renew.set_defaults(fn=cmd_setup)
    p_run = sub.add_parser("run", help="headless daemon (Task Scheduler)")
    p_run.set_defaults(fn=cmd_run)
    p_status = sub.add_parser("status", help="print status/location/log tail")
    p_status.set_defaults(fn=cmd_status)
    p_door = sub.add_parser("login-door",
                            help="remote sign-in: browser-stream door (password + 2FA typed by user)")
    p_door.add_argument("--port", type=int, default=8765)
    p_door.add_argument("--minutes", type=float, default=20.0,
                        help="auto-close after N minutes (default 20)")
    p_door.add_argument("--tunnel", action="store_true",
                        help="expose via Cloudflare quick tunnel (needs cloudflared; may 429-rate-limit)")
    p_door.add_argument("--public-url", default="",
                        help="public base URL of an externally managed tunnel (named tunnel); overrides --tunnel")
    p_door.set_defaults(fn=cmd_login_door)
    args = ap.parse_args(argv)
    _setup_logging(BASE)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())