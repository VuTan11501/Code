"""Brief-attach experiment v2 — waits for login completion WITHOUT attach.

Login-complete signal (zero attach): the Find tab title flips from
"Find Devices - Apple iCloud" (signed-out shell) to "iCloud Find Devices"
(signed-in app), observed via /json/list HTTP only.

Then 6 cycles of brief attach: connect -> refreshClient fetch (with
initClient retry on 421/450, mirroring keeper._FETCH_JS) -> disconnect,
50s apart. Verdict: session survives brief attaches or not.

Run: python probe_brief2.py [--cycles 6] [--gap 50] [--login-timeout 300]
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

for s in (sys.stdout, sys.stderr):
    if hasattr(s, "reconfigure"):
        s.reconfigure(encoding="utf-8", errors="replace")

BASE = Path(os.environ["LOCALAPPDATA"]) / "FindMyBrowser"
PROFILE = BASE / "profile"
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
CFG = json.loads((BASE / "state" / "fmip_override.json").read_text(encoding="utf-8"))

FETCH_JS = """async (cfg) => {
    const mk = (action) => {
        const u = new URL(cfg.endpoint.replace(/refreshClient$/, action));
        u.searchParams.set('clientBuildNumber', cfg.client_build_number);
        u.searchParams.set('clientMasteringNumber', cfg.client_build_number);
        u.searchParams.set('clientId', cfg.client_id);
        u.searchParams.set('dsid', cfg.dsid);
        return u.toString();
    };
    const call = async (a) => fetch(mk(a), {method: 'POST', credentials: 'include'});
    try {
        let r = await call('refreshClient');
        if (r.status === 421 || r.status === 450) {
            const init = await call('initClient');
            if (init.ok) r = await call('refreshClient');
        }
        const body = await r.text().catch(() => '');
        return {status: r.status, snippet: body.slice(0, 220)};
    } catch (e) { return {status: -1, error: String(e)}; }
}"""


def find_title():
    try:
        with urllib.request.urlopen("http://127.0.0.1:9333/json/list", timeout=3) as r:
            lst = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return ""
    for t in lst:
        if t.get("type") == "page" and "icloud.com/find" in (t.get("url") or ""):
            return t.get("title") or ""
    return ""


def brief_poll():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp("http://127.0.0.1:9333")
        ctx = browser.contexts[0]
        page = next((p for p in ctx.pages if "icloud.com/find" in p.url), None)
        if page is None:
            browser.close()
            return {"status": -2, "error": "no find page"}
        res = page.evaluate(FETCH_JS, CFG)
        res["iframe"] = page.evaluate("""() => {
            const f = document.querySelector('iframe[src*="idmsa.apple.com"]');
            if (!f) return 'absent';
            const cs = getComputedStyle(f);
            return cs.visibility + '/' + cs.display;
        }""")
        browser.close()
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cycles", type=int, default=6)
    ap.add_argument("--gap", type=int, default=50)
    ap.add_argument("--login-timeout", type=int, default=300)
    args = ap.parse_args()

    proc = subprocess.Popen([
        CHROME,
        f"--user-data-dir={PROFILE}",
        "--remote-debugging-port=9333",
        "--no-first-run",
        "--no-default-browser-check",
        "https://www.icloud.com/find",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(f"Chrome (no-attach wait phase) pid={proc.pid}", flush=True)
    print(">>> Đăng nhập iCloud trong cửa sổ vừa mở — script tự chờ tới khi vào được trang Find, không attach gì cả.", flush=True)

    deadline = time.time() + args.login_timeout
    streak = 0
    login_at = None
    last_report = 0.0
    while time.time() < deadline:
        title = find_title()
        if title == "iCloud Find Devices":
            streak += 1
            if streak >= 2:
                login_at = time.time()
                break
        else:
            streak = 0
        if time.time() - last_report >= 30:
            print(f"   …đang chờ login (title hiện tại: {title!r})", flush=True)
            last_report = time.time()
        if proc.poll() is not None:
            print("Chrome exited during login wait!", flush=True)
            return 1
        time.sleep(5)

    if login_at is None:
        print("VERDICT: LOGIN-NOT-DETECTED (title never flipped in timeout)", flush=True)
        proc.terminate()
        return 1
    print(f">>> Login detected (no attach used). Brief-attach cycles bắt đầu…", flush=True)

    results = []
    for i in range(1, args.cycles + 1):
        try:
            res = brief_poll()
        except Exception as e:
            res = {"status": -3, "error": str(e)[:200]}
        elapsed = time.time() - login_at
        line = {"t": datetime.now().isoformat(timespec="seconds"),
                "cycle": i, "since_login_s": round(elapsed), **res}
        results.append(line)
        print(json.dumps(line, ensure_ascii=False)[:500], flush=True)
        if res.get("status") != 200:
            print(f">>> Session dead at cycle {i} (login+{elapsed:.0f}s)", flush=True)
            break
        if i < args.cycles:
            time.sleep(args.gap)

    alive = len(results) == args.cycles and all(r.get("status") == 200 for r in results)
    print("VERDICT:", "BRIEF-ATTACH SURVIVES" if alive else "BRIEF-ATTACH KILLS SESSION",
          f"({sum(1 for r in results if r.get('status') == 200)}/{args.cycles} cycles 200)", flush=True)
    try:
        proc.terminate()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())