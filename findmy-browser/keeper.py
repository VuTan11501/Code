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
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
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
    # p{NN}-fmipweb.icloud.com host + clientBuildNumber are confirmed/adjusted
    # by probe_traffic.py (Phase 0a) — until then these defaults follow the
    # values used by pyicloud and the MiscUtilities PowerShell reference.
    "endpoint": "https://p36-fmipweb.icloud.com/fmipservice/client/web/refreshClient",
    "client_build_number": "2237",
    "poll_seconds": 900,       # 15 min — polling faster buys nothing (PLAN)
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


def spawn_chrome(headed: bool = True, port: int = CDP_PORT) -> subprocess.Popen:
    """Spawn Chrome with MINIMAL flags (PLAN: no automation flags — Apple
    binds the session to an ordinary Chrome fingerprint)."""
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
    return pw, browser, page


# ─── Session & FMIP polling ───────────────────────────────────────────────

def session_is_live(page) -> bool:
    """200 from /setup/ws/1/validate inside the icloud.com origin == trusted
    web session alive. Cross-origin (sign-in page) → fetch fails → False."""
    try:
        status = page.evaluate(
            """async (url) => {
                try {
                    const r = await fetch(url, { credentials: 'include' });
                    return r.status;
                } catch (e) { return -1; }
            }""",
            VALIDATE_URL,
        )
        return int(status) == 200
    except Exception:
        return False


# Executed inside the page: validate → build refreshClient URL → parse devices.
_FETCH_JS = """async (cfg) => {
    try {
        const v = await fetch('%s', { credentials: 'include' });
        if (v.status !== 200) return { error: 'validate_' + v.status };
        const vj = await v.json();
        const ds = (vj && vj.dsInfo) || {};
        const url = new URL(cfg.endpoint);
        url.searchParams.set('clientBuildNumber', String(cfg.client_build_number));
        url.searchParams.set('clientId', ds.aDsID || '');
        url.searchParams.set('dsid', ds.dsid || '');
        const r = await fetch(url.toString(), { credentials: 'include' });
        if (!r.ok) return { error: 'refresh_' + r.status };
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
}""" % VALIDATE_URL


def poll_once(page, fmip_cfg: dict) -> dict:
    """One FMIP round-trip. Returns {devices:[...]} or {error:...}."""
    try:
        return page.evaluate(_FETCH_JS, fmip_cfg)
    except Exception as e:  # navigation died, CDP hiccup, timeout…
        return {"error": f"evaluate: {e}"}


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
        print("\n=== FindMy Keeper — đăng nhập ===")
        print("1. Trong cửa sổ Chrome vừa mở, đăng nhập iCloud bằng PASSKEY")
        print("   (Sign in with a passkey → Windows Hello).")
        print("2. QUAN TRỌNG: tick 'Trust this browser' khi Apple hỏi.")
        print("3. Script tự phát hiện khi đăng nhập xong — không cần bấm gì thêm.")
        print("   (Chờ tối đa %ds…)\n" % args.wait)
        deadline = time.time() + args.wait
        last_log = 0.0
        while time.time() < deadline:
            if session_is_live(page):
                print("✅ Phiên iCloud đã sẵn sàng (trusted web session).")
                write_status("ready", base)
                toast("FindMy Keeper", "Đăng nhập iCloud thành công — chạy 'keeper.py run' để bắt đầu poll.")
                input("Nhấn Enter để đóng cửa sổ Chrome (profile vẫn được giữ)… ")
                break
            if time.time() - last_log > 15:
                log.info("Waiting for sign-in…")
                last_log = time.time()
            time.sleep(5)
        else:
            print("⏰ Hết thời gian chờ — chưa thấy phiên iCloud. Chạy lại 'setup'.")
    except KeyboardInterrupt:
        print("\nĐã dừng theo yêu cầu.")
    finally:
        if pw is not None:
            _teardown(pw, browser, launched)
        release_lock(base)
    return 0


def cmd_run(args) -> int:
    """Headless daemon. Poll loop; NEEDS_LOGIN waits instead of retrying
    credentials. Task Scheduler target."""
    base = ensure_dirs()
    _setup_logging(base)
    try:
        acquire_lock(base)
    except LockHeld as e:
        log.error("%s", e)
        return 1

    fmip = load_fmip_config(base)
    mapping = load_device_mapping(base)
    _install_signal_handlers()  # early: covers the spawn/attach window too
    launched = None
    pw = browser = None
    interrupted = False
    # EVERYTHING after lock acquisition lives inside this try: an interrupt
    # during spawn/attach/toast must still run teardown + release the lock
    # (found by smoke test 2026-12-13: Ctrl+Break during the pre-loop toast
    # escaped cmd_run and leaked the lock + orphaned Chrome).
    try:
        if not cdp_ready():
            launched = spawn_chrome(headed=False)
        pw, browser, page = wait_for_session_page(base)

        write_status("starting", base)
        if not session_is_live(page):
            log.warning("No live iCloud session — entering NEEDS_LOGIN wait.")
            write_status("needs_login", base)
            toast("FindMy Keeper", "Chưa có phiên iCloud — chạy 'keeper.py renew' (passkey).")

        while True:
            now = datetime.now()
            if not session_is_live(page):
                if read_status(base).get("state") != "needs_login":
                    write_status("needs_login", base)
                    toast("FindMy Keeper", "Phiên iCloud hết hạn — chạy 'keeper.py renew'.")
                log.info("NEEDS_LOGIN — waiting (no auto-login, by design).")
                time.sleep(SESSION_RECHECK_SECONDS)
                continue
            if read_status(base).get("state") == "needs_login":
                log.info("Session restored — resuming poll.")
                toast("FindMy Keeper", "Phiên iCloud hoạt động lại — poll tiếp.")
            if in_quiet_hours(now.hour, fmip["quiet_start"], fmip["quiet_end"]):
                wait_s = min(seconds_until_exit_quiet(now.hour, fmip["quiet_start"], fmip["quiet_end"]), 3600)
                write_status("quiet", base)
                time.sleep(max(wait_s, 60))
                continue
            result = poll_once(page, fmip)
            if result.get("error"):
                err = str(result["error"])
                if "validate_4" in err or "refresh_4" in err or "validate_-1" in err:
                    log.warning("Auth error during poll: %s", err)
                    write_status("needs_login", base, last_error=err)
                    toast("FindMy Keeper", "FMIP trả lỗi xác thực — chạy 'keeper.py renew'.")
                    time.sleep(SESSION_RECHECK_SECONDS)
                    continue
                log.warning("Poll error: %s", err)
                write_status("ok", base, last_error=err)
            else:
                devices = result.get("devices", [])
                record_poll(base, devices, mapping)
                write_status("ok", base,
                             last_poll=datetime.now().isoformat(timespec="seconds"),
                             device_count=len(devices))
                log.info("Polled %d device(s).", len(devices))
            time.sleep(fmip["poll_seconds"])
    except KeyboardInterrupt:
        interrupted = True
    finally:
        if pw is not None:
            _teardown(pw, browser, launched, interrupted=interrupted)
        elif launched is not None and launched.poll() is None:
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
    p_setup.set_defaults(fn=cmd_setup)
    p_renew = sub.add_parser("renew", help="alias of setup — re-auth after NEEDS_LOGIN")
    p_renew.add_argument("--wait", type=int, default=600)
    p_renew.set_defaults(fn=cmd_setup)
    p_run = sub.add_parser("run", help="headless daemon (Task Scheduler)")
    p_run.set_defaults(fn=cmd_run)
    p_status = sub.add_parser("status", help="print status/location/log tail")
    p_status.set_defaults(fn=cmd_status)
    args = ap.parse_args(argv)
    _setup_logging(BASE)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())