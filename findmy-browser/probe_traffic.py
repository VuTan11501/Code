#!/usr/bin/env python3
"""Phase 0a probe — capture the real FMIP traffic of icloud.com/find.

Attaches to (or spawns) the keeper's headed Chrome, listens to every
network request while the Find My page is open, and records:
  * state/fmip_capture.jsonl  — raw request/response URLs (no headers,
    no cookies — the file stays local and gitignored anyway)
  * state/fmip_override.json  — auto-discovered endpoint + clientBuildNumber
    taken from any captured refreshClient URL, so keeper.py replays the
    EXACT parameters the real page uses instead of the hard-coded defaults.

Usage:
  python probe_traffic.py [--minutes 30] [--no-spawn]

Sign-in is NOT done here — run `keeper.py setup` first (passkey), or sign
in during the probe if you spawned Chrome yourself.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

import keeper  # same folder — plain script-mode import


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--minutes", type=int, default=30,
                    help="capture duration in minutes (default 30)")
    ap.add_argument("--no-spawn", action="store_true",
                    help="attach only; fail if no Chrome CDP on the port")
    ap.add_argument("--port", type=int, default=keeper.CDP_PORT)
    args = ap.parse_args(argv)

    base = keeper.ensure_dirs()
    keeper._setup_logging(base)

    launched = None
    if not keeper.cdp_ready(args.port):
        if args.no_spawn:
            print("✗ Không có Chrome CDP trên port %d — chạy với --no-spawn nhưng chưa mở Chrome." % args.port)
            return 1
        launched = keeper.spawn_chrome(headed=True, port=args.port)
        print("→ Đã mở Chrome. Đăng nhập iCloud (passkey) nếu được hỏi, rồi để tab Find mở yên.")
    else:
        print("→ Attach vào Chrome đang chạy trên port %d." % args.port)

    from playwright.sync_api import sync_playwright
    pw = sync_playwright().start()
    browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{args.port}")
    ctx = browser.contexts[0] if browser.contexts else browser.new_context()

    # Prefer an existing icloud.com tab; else open Find My. The response
    # listener MUST be attached before navigation (else every sub-resource
    # has already loaded — found by smoke run capturing 0 requests).
    page = next((p for p in ctx.pages if "icloud.com" in p.url), None)
    if page is None:
        page = ctx.new_page()

    capture_file = base / "state" / "fmip_capture.jsonl"
    captured: list = []
    seen: set = set()

    def on_response(resp):
        try:
            url = resp.url
        except Exception:
            return
        if not any(k in url for k in ("fmip", "icloud.com", "appleid.apple.com", "setup.icloud")):
            return
        key = (resp.request.method, url.split("?")[0])
        # FMIP/auth endpoints: record EVERY occurrence (need the timeline of
        # validate/refreshClient statuses to see the moment a session dies);
        # static assets: dedupe per path.
        is_fmip = "fmip" in url or "validate" in url or "refreshClient" in url
        if not is_fmip and key in seen:
            return
        seen.add(key)
        rec = {
            "t": datetime.now().isoformat(timespec="seconds"),
            "method": resp.request.method,
            "status": resp.status,
            "url": url[:500],  # truncate; full URLs can be long
        }
        captured.append(rec)
        with capture_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    page.on("response", on_response)

    if "icloud.com/find" not in page.url:
        page.goto(keeper.FINDMY_URL, wait_until="domcontentloaded", timeout=60_000)

    deadline = time.time() + args.minutes * 60
    print(f"→ Đang bắt traffic trong {args.minutes} phút… (Ctrl+C để dừng sớm)")
    try:
        while time.time() < deadline:
            time.sleep(2)
            # Keep the page alive/active like a real user tab would be.
    except KeyboardInterrupt:
        print("\n→ Dừng sớm theo yêu cầu.")

    # ── Summarise: find refreshClient URL → auto-write fmip_override.json ──
    rc_url = next((r["url"] for r in captured if "refreshClient" in r["url"]), None)
    override = {}
    if rc_url:
        parts = urlsplit(rc_url)
        qs = parse_qs(parts.query)
        override["endpoint"] = f"{parts.scheme}://{parts.netloc}{parts.path}"
        if "clientBuildNumber" in qs:
            override["client_build_number"] = qs["clientBuildNumber"][0]
    if override:
        out = base / "state" / "fmip_override.json"
        out.write_text(json.dumps(override, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"✅ Đã ghi {out}: {json.dumps(override, ensure_ascii=False)}")
    else:
        print("⚠ Chưa bắt được refreshClient nào trong phiên này — giữ nguyên default của keeper.")
        print("  (Mở tab Find, bấm vào một thiết bị để trang gọi locate; chạy lại nếu cần.)")

    print(f"→ Tổng {len(captured)} request đã ghi vào {capture_file}")
    try:
        browser.close()
    except Exception:
        pass
    pw.stop()
    if launched is not None and launched.poll() is None:
        launched.terminate()
    return 0


if __name__ == "__main__":
    sys.exit(main())