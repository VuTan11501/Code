#!/usr/bin/env python3
"""Japanese public holidays — single source of truth loader.

Canonical data lives in docs/data/jp-holidays.json (repo root relative).
Consumers: gh_checkin.py, generate_schedule.py. The dashboard copy
(docs/js/jp-holidays.js) is generated from the same JSON by
scripts/build-js.mjs — never edit holiday lists anywhere else.

Zero external dependencies (stdlib only).

Run `python jp_holidays.py --self-test` to validate the data file,
JS parity, and known tricky dates (e.g. 23 Dec is NOT a holiday —
that was the pre-2019 Emperor's Birthday; the current one is 23 Feb).
"""
import json
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
HOLIDAYS_JSON = REPO_ROOT / "docs" / "data" / "jp-holidays.json"
HOLIDAYS_JS = REPO_ROOT / "docs" / "js" / "jp-holidays.js"

JST = timezone(timedelta(hours=9))


def _load():
    with open(HOLIDAYS_JSON, encoding="utf-8") as f:
        data = json.load(f)
    meta = data.get("_meta", {})
    holidays = data["holidays"]
    return meta, holidays


_META, _HOLIDAY_NAMES = _load()

COVERS = list(_META.get("covers", []))
HOLIDAY_NAMES = dict(_HOLIDAY_NAMES)
JAPANESE_HOLIDAYS = frozenset(date.fromisoformat(k) for k in _HOLIDAY_NAMES)

_current_year = datetime.now(JST).year
if COVERS and _current_year not in COVERS:
    _msg = (
        f"jp_holidays: current year {_current_year} is not covered by "
        f"{HOLIDAYS_JSON} (covers={COVERS}). Holiday checks for "
        f"{_current_year} will all return False — add the new year to "
        f"docs/data/jp-holidays.json and rebuild the JS bundle."
    )
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning title=JP holidays data stale::{_msg}")
    print(f"WARNING: {_msg}", file=sys.stderr)


def is_japanese_holiday(d):
    """Check if a date is a Japanese public holiday."""
    return d in JAPANESE_HOLIDAYS


def _self_test():
    failures = []

    def check(cond, label):
        print(f"  {'PASS' if cond else 'FAIL'}: {label}")
        if not cond:
            failures.append(label)

    print(f"jp_holidays self-test ({HOLIDAYS_JSON})")

    # Raw-text checks: keys sorted, unique, ISO format (json.load would
    # silently drop duplicates, so inspect the file text directly).
    raw = HOLIDAYS_JSON.read_text(encoding="utf-8")
    keys = re.findall(r'"(\d{4}-\d{2}-\d{2})"\s*:', raw)
    check(keys == sorted(keys), "holiday keys sorted ascending")
    check(len(keys) == len(set(keys)), "holiday keys unique")
    iso_ok = True
    for k in keys:
        try:
            if date.fromisoformat(k).isoformat() != k:
                iso_ok = False
        except ValueError:
            iso_ok = False
    check(iso_ok, "holiday keys valid ISO dates")
    check(set(keys) == set(_HOLIDAY_NAMES), "raw keys match parsed holidays")
    check(all(isinstance(v, str) and v for v in _HOLIDAY_NAMES.values()),
          "every holiday has a non-empty name")

    # Coverage: each covered year has a plausible number of holidays,
    # and no stray years sneak in.
    check(bool(COVERS), "_meta.covers is non-empty")
    for year in COVERS:
        n = sum(1 for d in JAPANESE_HOLIDAYS if d.year == year)
        check(n >= 15, f"{year} has >= 15 holidays (got {n})")
    stray = sorted({d.year for d in JAPANESE_HOLIDAYS} - set(COVERS))
    check(not stray, f"no holidays outside covers years (stray: {stray})")

    # Tricky dates — the 2026-12-23 incident class of bug.
    for d in (date(2026, 12, 23), date(2027, 12, 23)):
        check(not is_japanese_holiday(d), f"{d} is NOT a holiday")
    for d in (date(2026, 2, 23), date(2027, 2, 23),      # 天皇誕生日
              date(2026, 5, 6),                           # 振替休日
              date(2026, 9, 22),                          # 国民の休日
              date(2027, 3, 22)):                         # 振替休日 (3/21 Sun)
        check(is_japanese_holiday(d), f"{d} IS a holiday")

    # JS parity: generated docs/js/jp-holidays.js must match the JSON.
    if HOLIDAYS_JS.exists():
        js_dates = set(re.findall(r"'(\d{4}-\d{2}-\d{2})'",
                                   HOLIDAYS_JS.read_text(encoding="utf-8")))
        check(js_dates == set(_HOLIDAY_NAMES),
              "docs/js/jp-holidays.js dates == JSON keys "
              f"(js-only: {sorted(js_dates - set(_HOLIDAY_NAMES))}, "
              f"json-only: {sorted(set(_HOLIDAY_NAMES) - js_dates)})")
    else:
        check(False, f"{HOLIDAYS_JS} exists (run node scripts/build-js.mjs)")

    # Downstream consumer sanity.
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import generate_schedule  # noqa: E402
    check(generate_schedule.is_workday(date(2026, 12, 23)) is True,
          "generate_schedule.is_workday(2026-12-23) is True")
    check(generate_schedule.is_workday(date(2026, 2, 23)) is False,
          "generate_schedule.is_workday(2026-02-23) is False")

    if failures:
        print(f"jp_holidays self-test FAILED ({len(failures)} failure(s))")
        return 1
    print("jp_holidays self-test OK")
    return 0


if __name__ == "__main__":
    if "--self-test" in sys.argv[1:]:
        sys.exit(_self_test())
    print(f"covers={COVERS} holidays={len(JAPANESE_HOLIDAYS)}")
    for d in sorted(JAPANESE_HOLIDAYS):
        print(d.isoformat(), HOLIDAY_NAMES[d.isoformat()])
