#!/usr/bin/env python3
"""GitHub Actions — Timesheet Fetch.

Pulls the monthly timesheet detail from DokoKin for the current month +
N-1 trailing months, normalizes per-day rows, and stores them in the Gist
file `timesheet-history.json` for the PWA "Timesheet" tab to consume.

Why this exists:
  After every checkin/checkout, the user wants to verify that the
  ACTUAL recognized working time matches the OT REQUEST hours. Any gap
  ⇒ "lost OT yen" because the payslip pays the lesser of the two.
  This script feeds the dashboard with the data needed to flag those gaps.

Inputs (env):
  AZURE_REFRESH_TOKEN   required
  GH_PAT                required
  MONTHS_KEEP           optional (workflow sets 6 for cron, 24 for manual by default)
  FETCH_WORKERS         optional, default 4 (1..8)
  ACCOUNT               optional, default "tanvc"

Stdlib only.
"""
import os, sys, json, urllib.request, traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

# Reuse helpers from gh_ot_creator
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gh_ot_creator import (  # type: ignore
    JST, API_BASE, ACCOUNT as DEFAULT_ACCOUNT,
    log, refresh_azure_token, get_kintai_token, api_headers,
    get_fes_token, fes_api_headers
)
# Use the timesheet-specific gist shard (falls back to GIST_ID when unset).
from user_config import GIST_ID_TIMESHEET as GIST_ID  # noqa: E402
from gist_safety import (  # type: ignore
    read_gist_file, safe_patch_gist_file,
    GistSafetyError, RaceDetected,
)

TIMESHEET_GIST_FILE = "timesheet-history.json"


def fetch_timesheet_list(token: str) -> dict:
    """GET /api/timesheet/list."""
    url = f"{API_BASE}timesheet/list"
    req = urllib.request.Request(url, headers=fes_api_headers(token), method="GET")
    try:
        req.add_header('X-Pagination-Page', '0')
        req.add_header('X-Pagination-Size', '50')
        req.add_header('User-Agent', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36')
        req.add_header('Accept', 'application/json, text/plain, */*')
        req.add_header('Referer', 'https://dokokin.fjpservice.com/')
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read() or b"[]")
        if not isinstance(data, list):
            return {}
        return {(item.get("year"), item.get("month")): item.get("id") for item in data if isinstance(item, dict)}
    except Exception as e:
        log(f"  ⚠ Timesheet list fetch failed: {e}")
        return {}


def fetch_timesheet_id(token: str, ts_id: int) -> dict | None:
    """GET /api/timesheet/{id}."""
    url = f"{API_BASE}timesheet/{ts_id}"
    req = urllib.request.Request(url, headers=fes_api_headers(token), method="GET")
    try:
        req.add_header('User-Agent', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36')
        req.add_header('Accept', 'application/json, text/plain, */*')
        req.add_header('Referer', 'https://dokokin.fjpservice.com/')
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read() or b"{}")
        if not isinstance(data, dict):
            return None
        return data
    except Exception as e:
        log(f"  ⚠ Timesheet ID {ts_id} fetch failed: {e}")
        return None


def _date_str(iso_dt) -> str:
    if not iso_dt:
        return ""
    if isinstance(iso_dt, str):
        try:
            return datetime.fromisoformat(iso_dt.replace("Z", "+00:00")).strftime("%Y-%m-%d")
        except Exception:
            return iso_dt[:10] if len(iso_dt) >= 10 else ""
    return ""


def _hours_to_hhmm(h) -> str:
    """Format float hours like 1.5 → '01:30'. Returns '' for None/0."""
    if h is None:
        return ""
    try:
        f = float(h)
    except Exception:
        return ""
    if f == 0:
        return ""
    sign = "-" if f < 0 else ""
    a = abs(f)
    hh = int(a)
    mm = int(round((a - hh) * 60))
    if mm == 60:
        hh += 1
        mm = 0
    return f"{sign}{hh:02d}:{mm:02d}"


def _slim_detail(d: dict) -> dict:
    """Keep only fields the dashboard renders. Cuts payload ~90%."""
    # OT request: API only returns numeric `otRequestTime` at detail level.
    ot_req_num = d.get("otRequestTime") or 0
    ot_req_mid_num = d.get("otRequestTimeMidNight") or 0
    # Actual midnight OT recognized (numeric — needed to compute night-premium loss)
    actual_mid_num = d.get("weekdayLateNightOvertime") or 0
    return {
        "date":           _date_str(d.get("workingDate") or d.get("partTimeWorkingDate")),
        "dow":            d.get("dayOfWeek") or "",
        "in":             d.get("displayStartWorkingTime") or "",
        "out":            d.get("displayEndWorkingTime") or "",
        "break":          d.get("displayTotalOfBreakTime") or "",
        "workingHours":   d.get("displayTotalWorkingTime") or "",
        "actualWorking":  d.get("displayActualWorkingTime") or "",
        "gap":            d.get("displayWorkingTimeGap") or "",
        "lackWorking":    d.get("displayWeekdayNoWorkingTime") or "",
        "otNormal":       d.get("displayWeekdayNormalOvertime") or "",
        "otMidnight":     d.get("displayWeekdayLateNightOvertime") or "",
        "otSat":          d.get("displayHolidaysWorkingTime") or "",
        "otSun":          d.get("displaySundayWorkingTime") or "",
        "otRequest":      _hours_to_hhmm(ot_req_num),
        "otRequestNum":   ot_req_num,
        "otRequestMidNum": ot_req_mid_num,
        "actualMidNum":   actual_mid_num,
        "specialLeave":   d.get("displaySpecialLeavesTime") or "",
        "leave":          d.get("displayTotalLeaveTime") or "",
        "isHoliday":      bool(d.get("isFjpHoliday")),
        "isSaturday":     bool(d.get("isSaturday")),
        "isSunday":       bool(d.get("isSunday")),
        "isWorking":      bool(d.get("isCalculated")),
        "hasUnapprovedOT": bool(d.get("hasUnapprovedOTRequest")),
        "description":    d.get("description") or "",
    }


def normalize_month(raw: dict) -> dict:
    """Build month snapshot {summary, details}."""
    details_raw = raw.get("details") or []
    details = [_slim_detail(x) for x in details_raw if isinstance(x, dict)]
    summary = {
        "displayStandardWorkingHour":    raw.get("displayStandardWorkingHour") or "",
        "displayTotalWorkingHours":      raw.get("displayTotalWorkingHours") or "",
        "displayTotalActualWorkingTime": raw.get("displayTotalActualWorkingTime") or "",
        "displayTotalWorkingTimeGap":    raw.get("displayTotalWorkingTimeGap") or "",
        "displayWeekdayNoWorkingTime":   raw.get("displayWeekdayNoWorkingTime") or "",
        "displayOTRequestHours":         raw.get("displayOTRequestHours") or "",
        "displayWeekdayNormalOvertime":  raw.get("displayWeekdayNormalOvertime") or "",
        "displayWeekdayLateNightOvertime": raw.get("displayWeekdayLateNightOvertime") or "",
        "displayHolidaysWorkingTime":    raw.get("displayHolidaysWorkingTime") or "",
        "displaySundayWorkingTime":      raw.get("displaySundayWorkingTime") or "",
        "displayOvertimeHours":          raw.get("displayOvertimeHours") or "",
        "displayNightWorkingHours":      raw.get("displayNightWorkingHours") or "",
        "displaySpecialLeavesHours":     raw.get("displaySpecialLeavesHours") or "",
        "displayAnnualLeaveHours":       raw.get("displayAnnualLeaveHours") or "",
        "displaySubstituteHolidayHours": raw.get("displaySubstituteHolidayHours") or "",
        "displayHolidayOvertimeHours":   raw.get("displayHolidayOvertimeHours") or "",
        "displaySundayOvertimeHours":    raw.get("displaySundayOvertimeHours") or "",
        "overtimeHours":                 raw.get("overtimeHours"),
        "nightWorkingHours":             raw.get("nightWorkingHours"),
        "holidayOvertimeHours":          raw.get("holidayOvertimeHours"),
        "sundayOvertimeHours":           raw.get("sundayOvertimeHours"),
        "oTRequestHours":                raw.get("oTRequestHours"),
        "noWorkingTimeHours":            raw.get("noWorkingTimeHours"),
        "totalWorkingHours":             raw.get("totalWorkingHours"),
        "standardWorkingHours":          raw.get("standardWorkingHours"),
        "status":                        raw.get("status"),
        "statusDisplay":                 raw.get("statusDisplay"),
    }
    return {
        "fetched_at": datetime.now(JST).isoformat(timespec="seconds"),
        "summary": summary,
        "details": details,
    }


def _months_back(now: datetime, count: int):
    """Return list of (year, month) from oldest → newest, length=count (inclusive of current)."""
    y, m = now.year, now.month
    out = []
    for _ in range(count):
        out.append((y, m))
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    out.reverse()
    return out


def _content_only(months: dict) -> dict:
    """Month snapshots with per-fetch timestamps stripped.

    `fetched_at` is stamped fresh on every fetch even when the DokoKin content
    is byte-identical, so it must not take part in the "unchanged → skip PATCH"
    equality check. Everything else (summary + details) is content.
    """
    out = {}
    for k, v in months.items():
        out[k] = ({kk: vv for kk, vv in v.items() if kk != "fetched_at"}
                  if isinstance(v, dict) else v)
    return out


def _merge_months(existing_months, fetched: dict, months_keep: int):
    """Merge freshly fetched month snapshots into a COPY of the existing months
    dict, then prune to the rolling `months_keep` window.

    Returns ``(new_months, pruned_keys)``. The input is never mutated — callers
    rely on the pristine pre-merge state for change detection. (Aliasing the
    input and comparing after mutation made every run look "unchanged" and
    froze the Gist between month rollovers; see KNOWLEDGE.md §3.41.)
    """
    months_obj = dict(existing_months) if isinstance(existing_months, dict) else {}
    for k, v in (fetched or {}).items():
        months_obj[k] = v
    sorted_keys = sorted(months_obj.keys())
    pruned = sorted_keys[:-months_keep] if len(sorted_keys) > months_keep else []
    new_months = {k: months_obj[k] for k in sorted_keys[-months_keep:]}
    return new_months, pruned


def _fetch_month_snapshot(token: str, account: str, year: int, month: int, ts_id: int) -> tuple[dict | None, str]:
    if not ts_id:
        return None, f"  · {year}-{month:02d}: skipped (no ID found in list)"
    raw = fetch_timesheet_id(token, ts_id)
    if not raw:
        return None, f"  · {year}-{month:02d}: skipped (no data / fetch error)"
    snap = normalize_month(raw)
    # Skip empty calendar shells (months before user joined FJP).
    # Heuristic: no actual working time AND no OT request AND no checkins.
    s = snap["summary"]
    actual = (s.get("displayTotalActualWorkingTime") or "00:00").strip()
    otreq = (s.get("displayOTRequestHours") or "00:00").strip()
    has_checkin = any(d.get("in") for d in snap["details"])
    if actual in ("", "00:00") and otreq in ("", "00:00") and not has_checkin:
        return None, f"  · {year}-{month:02d}: empty (pre-FJP or no activity) — skipped"
    msg = (f"  ✓ {year}-{month:02d}: {len(snap['details'])} days, "
           f"actual={s.get('displayTotalActualWorkingTime')}, "
           f"OT={s.get('displayOvertimeHours')}, "
           f"OTreq={s.get('displayOTRequestHours')}")
    return snap, msg


def _emit_token_rotation(new_refresh: str):
    # Phase 3 hardening: queue rotation; token-monitor drains centrally.
    print(f"::add-mask::{new_refresh}")
    try:
        from pending_rotation import write_pending_or_alert as write_pending  # noqa: E402
        gh_pat = os.environ.get("GH_PAT") or os.environ.get("GH_TOKEN")
        if gh_pat:
            write_pending(new_refresh, source="gh_timesheet_fetch", gh_pat=gh_pat)
            log("🔄 Refresh token rotated; queued for centralized rotation.")
        else:
            log("⚠️ Refresh token rotated but GH_PAT missing — cannot queue.")
    except Exception as _e:
        log(f"⚠️ Failed to queue pending rotation (non-fatal): {_e}")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write("token_rotated=true\n")


def main():
    now = datetime.now(JST)
    # Local fallback default (24) is used only when MONTHS_KEEP env is missing.
    # In workflow runs: cron passes 6, manual dispatch defaults to 24.
    months_keep = max(1, int(os.environ.get("MONTHS_KEEP", "24")))
    try:
        fetch_workers = int(os.environ.get("FETCH_WORKERS", "4"))
    except Exception:
        fetch_workers = 4
    fetch_workers = max(1, min(fetch_workers, 8))
    account = (os.environ.get("ACCOUNT") or DEFAULT_ACCOUNT).strip()
    log(f"Timesheet Fetch — account={account}, keeping {months_keep} months "
        f"ending {now:%Y-%m} (workers={fetch_workers})")

    refresh_token = os.environ.get("AZURE_REFRESH_TOKEN")
    if not refresh_token:
        raise RuntimeError("AZURE_REFRESH_TOKEN not set")
    pat = os.environ.get("GH_PAT")
    if not pat:
        raise RuntimeError("GH_PAT not set (needed to PATCH Gist)")

    log("Refreshing Azure → FES token…")
    az_tok, new_refresh = refresh_azure_token(refresh_token)
    fes_tok = get_fes_token(az_tok)
    log("Token OK ✓")
    
    ts_map = fetch_timesheet_list(fes_tok)
    log(f"Found {len(ts_map)} timesheets in list.")

    # ─── DEBUG MODE: dump raw current-month payload and exit ───
    if os.environ.get("DEBUG_DUMP", "").lower() in ("1", "true", "yes"):
        log("⚠ DEBUG_DUMP=1 — fetching current month raw and printing, then exit (no Gist write)")
        ts_id = ts_map.get((now.year, now.month))
        if not ts_id:
            log("  · no data (ID not found)")
            return
        raw = fetch_timesheet_id(fes_tok, ts_id)
        if not raw:
            log("  · no data")
            return
        log("── MONTH ROOT KEYS ──")
        log(repr(sorted(raw.keys())))
        log("── MONTH timesheetAdjust ──")
        log(json.dumps(raw.get("timesheetAdjust"), indent=2, ensure_ascii=False)[:2000])
        details = raw.get("details") or []
        log(f"── DETAILS COUNT: {len(details)} ──")
        # Find a day with checkin AND known OT to maximize useful keys
        sample = None
        for d in details:
            if isinstance(d, dict) and (d.get("displayStartWorkingTime") or d.get("startWorkingTime")):
                sample = d
                break
        if not sample and details:
            sample = details[0]
        if sample:
            log("── FULL RAW DETAIL (first day with checkin) ──")
            log(json.dumps(sample, indent=2, ensure_ascii=False, default=str))
        if new_refresh != refresh_token:
            _emit_token_rotation(new_refresh)
        return

    targets = _months_back(now, months_keep)
    fetched: dict[str, dict] = {}
    month_results: dict[tuple[int, int], tuple[dict | None, str]] = {}
    with ThreadPoolExecutor(max_workers=fetch_workers) as pool:
        future_map = {
            pool.submit(_fetch_month_snapshot, fes_tok, account, y, m, ts_map.get((y, m))): (y, m)
            for (y, m) in targets
        }
        for fut in as_completed(future_map):
            y, m = future_map[fut]
            try:
                month_results[(y, m)] = fut.result()
            except Exception as e:
                month_results[(y, m)] = (None, f"  ⚠ {y}-{m:02d}: worker failed: {e}")

    for (y, m) in targets:
        snap, msg = month_results.get((y, m), (None, f"  ⚠ {y}-{m:02d}: missing worker result"))
        log(msg)
        if snap:
            fetched[f"{y}-{m:02d}"] = snap

    if not fetched:
        log("Nothing fetched — aborting (no write).")
        if new_refresh != refresh_token:
            _emit_token_rotation(new_refresh)
        return

    log("Reading existing Gist file…")
    snapshot = read_gist_file(pat, GIST_ID, TIMESHEET_GIST_FILE, log=log)
    existing = snapshot.get("parsed")
    if not isinstance(existing, dict) or "months" not in existing:
        existing = {"months": {}, "account": account}

    # ── Capture PRE-MERGE state ─────────────────────────────────────────────
    # This MUST happen before the merge below. The old code aliased
    # `existing["months"]` (months_obj = existing.get("months")) and mutated it
    # in place, then captured `old_months = existing.get("months")` afterwards —
    # i.e. it compared the merged result against itself, which is always
    # "equal". The skip therefore fired on every run and the Gist only ever
    # updated on month rollovers (the one event that changes the key set):
    # timesheet-history.json froze at 2026-12-01 → 2026-12-13 while daily
    # fetches kept "succeeding", leaving the dashboard 12 days stale.
    # See KNOWLEDGE.md §3.41.
    old_months = existing.get("months")
    old_months = dict(old_months) if isinstance(old_months, dict) else None
    old_account = existing.get("account")
    try:
        old_keep = int(existing.get("months_keep"))
    except Exception:
        old_keep = None

    new_months, pruned_keys = _merge_months(existing.get("months"), fetched, months_keep)
    if pruned_keys:
        log(f"Pruning {len(pruned_keys)} old months: {pruned_keys}")

    # Skip PATCH if content is unchanged. `updated_at` is metadata only and should
    # not force a write when month snapshots are identical. Per-fetch `fetched_at`
    # timestamps are excluded too (_content_only) — identical DokoKin content
    # re-fetched a day later must not look "changed", but real changes always write.
    if (isinstance(old_months, dict)
            and _content_only(old_months) == _content_only(new_months)
            and str(old_account or "") == str(account)
            and old_keep == months_keep):
        log("No month-level changes detected — skip Gist PATCH.")
        if new_refresh != refresh_token:
            _emit_token_rotation(new_refresh)
        return

    new_payload = {
        "account": account,
        "updated_at": datetime.now(JST).isoformat(timespec="seconds"),
        "months_keep": months_keep,
        "months": new_months,
    }
    # Compact JSON (no indent) — this is a regenerable cache, not human-edited.
    # Keeps the gist small so it never approaches size/secondary-write limits.
    new_content = json.dumps(new_payload, separators=(",", ":"), ensure_ascii=False)

    # Shape validator: gist_safety passes the already-parsed object (not raw string).
    def _shape_ok(parsed):
        if not isinstance(parsed, dict) or "months" not in parsed:
            raise ValueError("missing 'months' key")

    log("PATCHing Gist (with rolling backup + race detection)…")
    try:
        st = safe_patch_gist_file(
            pat, GIST_ID, TIMESHEET_GIST_FILE,
            new_content=new_content,
            snapshot=snapshot,
            shape_validator=_shape_ok,
            backup=False,  # regenerable cache → no in-gist .bak (purges stale one)
            log=log,
        )
        log(f"Gist PATCH HTTP {st} ✓ ({len(new_months)} months total)")
    except RaceDetected as e:
        log(str(e))
        log("⛔ Aborting — will retry on next scheduled run.")
        sys.exit(3)
    except GistSafetyError as e:
        log(f"⛔ Safety check failed: {e}")
        sys.exit(2)

    if new_refresh != refresh_token:
        _emit_token_rotation(new_refresh)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"❌ {e}")
        traceback.print_exc()
        sys.exit(1)
