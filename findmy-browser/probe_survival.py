"""Survival experiment: does merely ATTACHING Playwright/CDP kill the
FMIP session in ~90s?

Phase A (no attach at all): spawn keeper-profile Chrome headed via plain
subprocess. User logs in manually. Poll /json/list over plain HTTP for
6 minutes (zero CDP-WS attach, zero evaluate).
Phase B (one brief attach): connect Playwright once, evaluate iframe
visibility + one refreshClient fetch. Verdict printed.

Run: python probe_survival.py [--minutes 6]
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
LOG = Path(os.environ["TEMP"]) / "opencode" / "probe_survival.jsonl"


def snapshot():
    try:
        with urllib.request.urlopen("http://127.0.0.1:9333/json/list", timeout=3) as r:
            lst = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        return {"error": str(e)}
    pages = []
    for t in lst:
        if t.get("type") in ("page", "iframe"):
            pages.append({"type": t["type"], "title": (t.get("title") or "")[:60],
                          "url": (t.get("url") or "")[:80], "id": t.get("id", "")[:8]})
    return {"pages": pages}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=int, default=6)
    args = ap.parse_args()

    proc = subprocess.Popen([
        CHROME,
        f"--user-data-dir={PROFILE}",
        "--remote-debugging-port=9333",
        "--no-first-run",
        "--no-default-browser-check",
        "https://www.icloud.com/find",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(f"Chrome (no-attach phase) pid={proc.pid}", flush=True)
    print(">>> Đăng nhập iCloud trong cửa sổ vừa mở (phút đầu tiên), rồi để yên 6 phút.", flush=True)

    LOG.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + args.minutes * 60
    with LOG.open("w", encoding="utf-8") as logf:
        while time.time() < deadline:
            snap = snapshot()
            snap["t"] = datetime.now().isoformat(timespec="seconds")
            line = json.dumps(snap, ensure_ascii=False)
            logf.write(line + "\n")
            logf.flush()
            if proc.poll() is not None:
                print("Chrome exited early!", flush=True)
                break
            time.sleep(15)

    print(">>> Phase B: attach Playwright MỘT lần để kiểm tra phiên…", flush=True)
    verdict = {"phaseA_alive_unknown": True}
    try:
        from playwright.sync_api import sync_playwright
        cfg = json.loads((BASE / "state" / "fmip_override.json").read_text(encoding="utf-8"))
        with sync_playwright() as pw:
            browser = pw.chromium.connect_over_cdp("http://127.0.0.1:9333")
            ctx = browser.contexts[0]
            page = next((p for p in ctx.pages if "icloud.com/find" in p.url), ctx.pages[0])
            info = page.evaluate("""() => {
                const ifr = document.querySelector('iframe[src*="idmsa.apple.com"]');
                let vis = null;
                if (ifr) {
                    const r = ifr.getBoundingClientRect();
                    const cs = getComputedStyle(ifr);
                    vis = {w: r.width, h: r.height, display: cs.display, visibility: cs.visibility};
                }
                return {title: document.title, iframe: vis};
            }""")
            print("DOM:", json.dumps(info, ensure_ascii=False), flush=True)
            res = page.evaluate("""async (cfg) => {
                const u = new URL(cfg.endpoint);
                u.searchParams.set('clientBuildNumber', cfg.client_build_number);
                u.searchParams.set('clientMasteringNumber', cfg.client_build_number);
                u.searchParams.set('clientId', cfg.client_id);
                u.searchParams.set('dsid', cfg.dsid);
                try {
                    const r = await fetch(u.toString(), {method: 'POST', credentials: 'include'});
                    const body = await r.text().catch(() => '');
                    return {status: r.status, snippet: body.slice(0, 400)};
                } catch (e) { return {status: -1, error: String(e)}; }
            }""", cfg)
            print("refreshClient:", json.dumps(res, ensure_ascii=False)[:600], flush=True)
            verdict = {"dom": info, "refresh": res}
            browser.close()
    except Exception as e:
        print("Phase B failed:", e, flush=True)

    try:
        proc.terminate()
    except Exception:
        pass
    print("VERDICT_JSON:", json.dumps(verdict, ensure_ascii=False)[:1200], flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())