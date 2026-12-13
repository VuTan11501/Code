"""Regression tests for the Timesheet Fetch Gist write-decision logic.

Bug (KNOWLEDGE.md §3.41 — Gist frozen 2026-12-01 → 2026-12-13): main() mutated
``existing["months"]`` in place and only THEN captured ``old_months`` for the
"unchanged → skip PATCH" comparison. The comparison therefore compared the
merged result against itself → always "unchanged" → the Gist only ever updated
on month rollovers, while daily fetches logged success. The dashboard showed
12-day-old timesheet data.

Second half of the fix: ``fetched_at`` is a per-fetch timestamp; including it
in the equality check would force a PATCH every day even when the DokoKin
content is identical (defeating the original "reduce gist patch pressure"
intent of 4f94533). ``_content_only`` strips it.
"""
import copy
import os
import sys

SCRIPTS_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), os.pardir, os.pardir, ".github", "scripts")
)
sys.path.insert(0, SCRIPTS_DIR)

from gh_timesheet_fetch import _content_only, _merge_months  # noqa: E402


def _snap(tag, hours="08:00", days=1):
    """A normalized month snapshot shaped like normalize_month() output."""
    return {
        "fetched_at": tag,
        "summary": {"displayTotalActualWorkingTime": hours},
        "details": [
            {"date": f"2026-12-{d:02d}", "actualWorking": hours}
            for d in range(1, days + 1)
        ],
    }


def test_merge_months_does_not_mutate_input():
    """The aliasing bug: merging must leave the pre-merge state pristine so the
    caller can still detect that content changed."""
    existing = {"2026-11": _snap("t0", "187:23"), "2026-12": _snap("t0", "")}
    pristine = copy.deepcopy(existing)

    new_months, pruned = _merge_months(existing, {"2026-12": _snap("t1", "92:20", 12)}, 6)

    assert existing == pristine, "_merge_months must not mutate its input (alias bug froze the Gist)"
    assert pruned == []
    assert new_months["2026-12"]["summary"]["displayTotalActualWorkingTime"] == "92:20"
    assert new_months["2026-11"] == pristine["2026-11"]


def test_stale_gist_content_is_detected():
    """The freeze scenario end-to-end: Gist holds Dec-1 data (empty month),
    DokoKin now returns Dec-12 data → content check must say CHANGED."""
    old_months = {"2026-12": _snap("2026-12-01T14:37:07+09:00", "")}
    fetched = {"2026-12": _snap("2026-12-13T14:53:22+09:00", "92:20", 12)}

    new_months, _ = _merge_months(old_months, fetched, 6)

    assert _content_only(old_months) != _content_only(new_months)


def test_identical_content_skips_despite_new_fetched_at():
    """Same DokoKin content re-fetched a day later: fetched_at differs but the
    content check must say UNCHANGED (skip the no-op PATCH)."""
    old_months = {"2026-12": _snap("2026-12-12T14:00:00+09:00", "92:20", 12)}
    fetched = {"2026-12": _snap("2026-12-13T14:00:00+09:00", "92:20", 12)}

    new_months, _ = _merge_months(old_months, fetched, 6)

    assert _content_only(old_months) == _content_only(new_months)


def test_single_day_change_is_detected():
    """One new day's record inside an otherwise identical month must write."""
    old_months = {"2026-12": _snap("t0", "84:00", 11)}
    fetched = {"2026-12": _snap("t1", "92:20", 12)}

    new_months, _ = _merge_months(old_months, fetched, 6)

    assert _content_only(old_months) != _content_only(new_months)


def test_month_rollover_prunes_oldest_and_writes():
    """Rollover is the one case the buggy code still wrote (key set changes).
    Keep that behavior: prune the oldest month, report it, differ from old."""
    old_months = {f"2026-{m:02d}": _snap("t0", "100:00") for m in range(6, 12)}  # 06..11
    fetched = {"2026-12": _snap("t1", "08:00")}

    new_months, pruned = _merge_months(old_months, fetched, 6)

    assert pruned == ["2026-06"]
    assert sorted(new_months) == [f"2026-{m:02d}" for m in range(7, 13)]
    assert _content_only(old_months) != _content_only(new_months)


def test_missing_or_broken_existing_months_is_tolerated():
    """Gist file absent / months key missing or wrong type → start from empty."""
    snap = {"2026-12": _snap("t", "08:00")}
    for broken in (None, {}, [], "garbage"):
        new_months, pruned = _merge_months(broken, snap, 6)
        assert new_months == snap
        assert pruned == []


def test_content_only_strips_fetched_at_only():
    m = {"2026-12": {"fetched_at": "x", "summary": {"a": 1}, "details": []}}
    assert _content_only(m) == {"2026-12": {"summary": {"a": 1}, "details": []}}
    # non-dict month values pass through untouched
    assert _content_only({"2026-12": "oops"}) == {"2026-12": "oops"}
