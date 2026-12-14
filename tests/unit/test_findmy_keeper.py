"""Unit tests for findmy-browser/keeper.py pure helpers (no Chrome needed).

Covers the PLAN.md invariants that are cheap to lock down: quiet-hours math
(wrap-around), device selection, history pruning, lock semantics, and the
Apple-timestamp conversion.
"""
import importlib.util
import json
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
KEEPER_PATH = ROOT / "findmy-browser" / "keeper.py"


@pytest.fixture(scope="module")
def keeper():
    spec = importlib.util.spec_from_file_location("keeper", KEEPER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ─── quiet hours ───────────────────────────────────────────────────────────

class TestQuietHours:
    def test_wrap_around_window(self, keeper):
        # 23:00 → 06:59 local is quiet; 07:00 onward is not.
        assert keeper.in_quiet_hours(23, 23, 7) is True
        assert keeper.in_quiet_hours(0, 23, 7) is True
        assert keeper.in_quiet_hours(6, 23, 7) is True
        assert keeper.in_quiet_hours(7, 23, 7) is False
        assert keeper.in_quiet_hours(12, 23, 7) is False

    def test_same_day_window(self, keeper):
        assert keeper.in_quiet_hours(2, 1, 5) is True
        assert keeper.in_quiet_hours(4, 1, 5) is True
        assert keeper.in_quiet_hours(5, 1, 5) is False
        assert keeper.in_quiet_hours(0, 1, 5) is False

    def test_empty_window_never_quiet(self, keeper):
        assert keeper.in_quiet_hours(3, 7, 7) is False

    def test_exit_seconds_never_negative(self, keeper):
        # Evening side must wrap past midnight, not go negative.
        assert keeper.seconds_until_exit_quiet(23, 23, 7) == 8 * 3600
        assert keeper.seconds_until_exit_quiet(3, 23, 7) == 4 * 3600
        assert keeper.seconds_until_exit_quiet(6, 23, 7) == 1 * 3600
        assert keeper.seconds_until_exit_quiet(2, 1, 5) == 3 * 3600
        for h in range(24):
            assert keeper.seconds_until_exit_quiet(h, 23, 7) > 0


# ─── device selection ──────────────────────────────────────────────────────

DEVICES = [
    {"id": "4~c~iPhone15~#ABC", "name": "iPhone cua toi",
     "location": {"lat": 35.0, "lon": 139.0}},
    {"id": "4~d~iPad~#XYZ", "name": "iPad", "location": None},
    {"id": "4~e~Mac~#Q", "name": "MacBook", "location": {"lat": 1, "lon": 2}},
]


class TestPickDevices:
    def test_matches_by_id_substring(self, keeper):
        out = keeper.pick_devices(DEVICES, {"cua toi": "iPhone15"})
        assert [lab for lab, _ in out] == ["cua toi"]
        assert out[0][1]["id"].endswith("#ABC")

    def test_matches_by_name_substring_case_insensitive(self, keeper):
        out = keeper.pick_devices(DEVICES, {"mac": "macbook"})
        assert [d["name"] for _, d in out] == ["MacBook"]

    def test_blank_needle_skipped_then_fallback_to_first_located(self, keeper):
        out = keeper.pick_devices(DEVICES, {"iphone": ""})
        assert [lab for lab, _ in out] == ["device"]
        assert out[0][1]["location"] is not None

    def test_no_mapping_falls_back_to_first_located_device(self, keeper):
        out = keeper.pick_devices(DEVICES, None)
        assert len(out) == 1
        assert out[0][1]["id"].endswith("#ABC")

    def test_devices_without_location_never_auto_selected(self, keeper):
        devices = [{"id": "x", "name": "AirTag", "location": None}]
        assert keeper.pick_devices(devices, {}) == []


# ─── history pruning ───────────────────────────────────────────────────────

class TestPruneHistory:
    def test_keeps_recent_drops_old_and_malformed(self, keeper):
        lines = [
            json.dumps({"t": "2026-12-13T10:00:00+00:00", "lat": 1}),
            json.dumps({"t": "2026-11-01T10:00:00+00:00", "lat": 2}),  # too old
            "not json at all",
            "",
            json.dumps({"t": "2026-12-12T10:00:00+00:00", "lat": 3}),
        ]
        kept = keeper.prune_history_lines(lines, "2026-11-30T00:00:00+00:00")
        assert len(kept) == 2
        assert all("2026-11-01" not in k for k in kept)

    def test_empty_input(self, keeper):
        assert keeper.prune_history_lines([], "2026-01-01") == []


# ─── Apple timestamp conversion ────────────────────────────────────────────

class TestAppleTime:
    def test_milliseconds_to_iso(self, keeper):
        # 2026-12-13T10:00:00Z == 1797156000000 ms
        assert keeper.parse_apple_time(1797156000000).startswith("2026-12-13T10:00:00")

    def test_none_and_garbage(self, keeper):
        assert keeper.parse_apple_time(None) == ""
        assert keeper.parse_apple_time("abc") == ""
        assert keeper.parse_apple_time(0) == ""


# ─── lock semantics ────────────────────────────────────────────────────────

class TestLock:
    def test_second_acquire_raises_while_first_alive(self, keeper, tmp_path):
        base = tmp_path / "fm"
        keeper.acquire_lock(base)  # this process is alive by definition
        with pytest.raises(keeper.LockHeld):
            keeper.acquire_lock(base)
        keeper.release_lock(base)
        # after release, reacquire works
        keeper.acquire_lock(base)
        keeper.release_lock(base)
        assert not (base / "keeper.lock").exists()

    def test_stale_lock_is_stolen(self, keeper, tmp_path):
        base = tmp_path / "fm"
        base.mkdir(parents=True)
        # A pid that cannot exist on any sane system.
        (base / "keeper.lock").write_text(json.dumps({"pid": 4_000_000_001}))
        keeper.acquire_lock(base)  # must not raise
        keeper.release_lock(base)


# ─── login door helpers ────────────────────────────────────────────────────

class TestDoorHelpers:
    def test_scale_coords_maps_ratios_and_clamps(self, keeper):
        assert keeper.scale_coords(0.0, 0.0, 1280, 720) == (0, 0)
        assert keeper.scale_coords(1.0, 1.0, 1280, 720) == (1280, 720)
        assert keeper.scale_coords(0.5, 0.25, 1280, 720) == (640, 180)
        # out-of-range clicks clamp to the edges instead of clicking outside
        assert keeper.scale_coords(-0.5, 1.7, 100, 100) == (0, 100)

    def test_door_token_ok(self, keeper):
        assert keeper._door_token_ok("abc123", "abc123") is True
        assert keeper._door_token_ok("abc124", "abc123") is False
        assert keeper._door_token_ok("", "abc123") is False
        assert keeper._door_token_ok("abc123", "") is False