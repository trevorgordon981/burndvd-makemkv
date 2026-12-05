"""Regression tests for TV multi-disc tracker matching (Bug 2) and dual-drive
simultaneous TV disc non-overlapping episode planning (Bug 3).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from auto_ripper import AutoRipper, OpticalVolumeInfo, normalize_volume_metadata
from catalog_matcher import CatalogStore
from drive_monitor import extract_disc_number, parse_volume_guess


def _write_catalog(path: Path, *, movies=None, tv_shows=None) -> None:
    payload = {
        "version": 1,
        "spreadsheet_id": "test-sheet",
        "synced_at_iso": "2026-12-01T00:00:00Z",
        "synced_at_ts": 1_796_000_000.0,
        "movies_count": len(movies or []),
        "tv_shows_count": len(tv_shows or []),
        "movies": movies or [],
        "tv_shows": tv_shows or [],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _sample_catalog_entries():
    movies = [
        {
            "row": 2,
            "tab": "Movies",
            "title": "The Matrix",
            "year": "1999",
            "canonical_title": "The Matrix (1999)",
            "owned": "Yes",
            "notes": "",
        },
        {
            "row": 3,
            "tab": "Movies",
            "title": "The Godfather",
            "year": "1972",
            "canonical_title": "The Godfather (1972)",
            "owned": "Yes",
            "notes": "",
        },
    ]
    tv_shows = [
        {
            "row": 48,
            "tab": "TV Shows",
            "title": "Arrested Development",
            "years": "2003-2019",
            "year": "2003",
            "canonical_title": "Arrested Development",
            "owned": "Yes",
            "notes": "",
        },
        {
            "row": 49,
            "tab": "TV Shows",
            "title": "Breaking Bad",
            "years": "2008-2013",
            "year": "2008",
            "canonical_title": "Breaking Bad",
            "owned": "Yes",
            "notes": "",
        },
    ]
    return movies, tv_shows


def test_arrested_development_labels_match_tv_show_without_aliases(tmp_path: Path):
    movies, tv_shows = _sample_catalog_entries()
    cat_path = tmp_path / "catalog_cache.json"
    _write_catalog(cat_path, movies=movies, tv_shows=tv_shows)
    store = CatalogStore(
        catalog_path=cat_path,
        aliases_path=tmp_path / "disc_aliases.json",
        ledger_path=tmp_path / "rip_ledger.json",
    )

    expected = [
        ("ARRESTED_D1", 1, 1),
        ("ARRESTED_D2", 1, 2),
        ("ARRESTED_D3", 1, 3),
        ("ARRESTED_DEVELOPMENT_S2D1", 2, 1),
        ("ARRESTED_DEVELOPMENT_S2D2", 2, 2),
        ("ARRESTED_DEVELOPMENT_S2D3", 2, 3),
    ]
    for label, want_season, want_disc in expected:
        prelim = normalize_volume_metadata(
            label,
            optical_media_type="DVD-ROM",
            structure_markers=["VIDEO_TS"],
            nas_root=tmp_path / "nas",
        )
        m = store.match_disc_to_catalog(
            label,
            media_type_hint=prelim["media_type"],
            auto_refresh=False,
            persist_learned=False,
        )
        assert m.matched, f"{label} failed to match tracker TV show: {m.reason}"
        assert m.canonical_title == "Arrested Development", label
        assert m.media_type == "tv-season", label
        assert m.tab == "TV Shows", label

        meta = normalize_volume_metadata(
            label,
            optical_media_type="DVD-ROM",
            structure_markers=["VIDEO_TS"],
            nas_root=tmp_path / "nas",
            catalog_match=m,
        )
        assert meta["title"] == "Arrested Development", label
        assert meta["media_type"] == "tv-season", label
        assert meta["season"] == want_season, f"{label}: got season={meta['season']}"
        assert meta["disc_num"] == want_disc, f"{label}: got disc_num={meta['disc_num']}"
        assert meta["disc_format"] == "DVD", label
        assert meta["target_root"].endswith("TV Shows/Arrested Development"), label


def test_ambiguous_tv_prefix_still_rejected_and_movie_disc_matches_movie(tmp_path: Path):
    movies, tv_shows = _sample_catalog_entries()
    tv_shows.extend(
        [
            {
                "row": 60,
                "tab": "TV Shows",
                "title": "American Dad",
                "years": "2005-",
                "year": "2005",
                "canonical_title": "American Dad",
                "owned": "Yes",
                "notes": "",
            },
            {
                "row": 61,
                "tab": "TV Shows",
                "title": "American Horror Story",
                "years": "2011-",
                "year": "2011",
                "canonical_title": "American Horror Story",
                "owned": "Yes",
                "notes": "",
            },
        ]
    )
    cat_path = tmp_path / "catalog_cache.json"
    _write_catalog(cat_path, movies=movies, tv_shows=tv_shows)
    store = CatalogStore(
        catalog_path=cat_path,
        aliases_path=tmp_path / "disc_aliases.json",
        ledger_path=tmp_path / "rip_ledger.json",
    )

    amb = store.match_disc_to_catalog("AMERICAN_D1", auto_refresh=False)
    assert not amb.matched
    assert "ambiguous" in amb.reason

    mov = store.match_disc_to_catalog("THE_GODFATHER_DISC1", auto_refresh=False)
    assert mov.matched
    assert mov.canonical_title == "The Godfather (1972)"
    assert mov.media_type == "movie"


def test_extract_disc_number_and_parse_volume_guess():
    assert extract_disc_number("ARRESTED_D1") == 1
    assert extract_disc_number("ARRESTED_D2") == 2
    assert extract_disc_number("ARRESTED_D3") == 3
    assert extract_disc_number("ARRESTED_DEVELOPMENT_S2D1") == 1
    assert extract_disc_number("ARRESTED_DEVELOPMENT_S2D2") == 2
    assert extract_disc_number("ARRESTED_DEVELOPMENT_S2D3") == 3
    assert extract_disc_number("THE_MATRIX_UHD") is None
    assert extract_disc_number("AVATAR_3D") is None

    g = parse_volume_guess("ARRESTED_DEVELOPMENT_S2D2")
    assert g["media_type"] == "tv-season"
    assert g["season"] == 2
    assert g["disc_num"] == 2


class _FakeMonitor:
    def __init__(self, cache_dir: Path, drives: list[dict], active_rips: list[dict] | None = None):
        self.cache_dir = cache_dir
        self._drives = drives
        self._active_rips = active_rips or []
        self.started: list[dict] = []

    def get_drives_snapshot(self, **kwargs):
        return {
            "drives": self._drives,
            "drives_count": len(self._drives),
            "active_rips": self._active_rips,
            "active_rips_count": len(self._active_rips),
            "drutil_bus_busy": False,
        }

    def _locked_disc_slots(self):
        return set()

    def preview_start(self, *, drive_num: int):
        drv = next(d for d in self._drives if d["drive_num"] == drive_num)
        g = parse_volume_guess(drv["volume_name"])
        return {
            "media_type": g["media_type"],
            "season": g["season"],
            "disc_num": g["disc_num"],
            "episode_start": 1,
            "target_root": None,
        }

    def start_rip(self, **kwargs):
        self.started.append(kwargs)
        idx = len(self.started)
        return {
            "pid": 50000 + idx,
            "device": f"disc:{kwargs['drive_num'] - 1}",
            "title": kwargs["title"],
            "target_root": kwargs["target_root"],
            "log_file": f"/tmp/rip-{idx}.log",
            "state_file": f"/tmp/state-{idx}.json",
            "queue_file": f"/tmp/queue-{idx}.csv",
        }


def test_dual_drive_simultaneous_s2d1_and_s2d2_launch_non_overlapping(tmp_path: Path, monkeypatch):
    movies, tv_shows = _sample_catalog_entries()
    cat_path = tmp_path / "catalog_cache.json"
    _write_catalog(cat_path, movies=movies, tv_shows=tv_shows)
    store = CatalogStore(
        catalog_path=cat_path,
        aliases_path=tmp_path / "disc_aliases.json",
        ledger_path=tmp_path / "rip_ledger.json",
    )

    vols = tmp_path / "Volumes"
    (vols / "ARRESTED_DEVELOPMENT_S2D2" / "VIDEO_TS").mkdir(parents=True)
    (vols / "ARRESTED_DEVELOPMENT_S2D1" / "VIDEO_TS").mkdir(parents=True)
    nas_root = tmp_path / "nas"
    (nas_root / "TV Shows").mkdir(parents=True)

    drives = [
        {
            "drive_num": 1,
            "disk_id": "disk5",
            "device": "disc:0",
            "volume_name": "ARRESTED_DEVELOPMENT_S2D1",
            "media_present": True,
            "active_rip": None,
            "optical_free": True,
        },
        {
            "drive_num": 2,
            "disk_id": "disk6",
            "device": "disc:1",
            "volume_name": "ARRESTED_DEVELOPMENT_S2D2",
            "media_present": True,
            "active_rip": None,
            "optical_free": True,
        },
    ]
    mon = _FakeMonitor(tmp_path / "cache", drives)

    def fake_inspect(entry: Path, **kwargs):
        disk_id = "disk5" if entry.name.endswith("S2D1") else "disk6"
        return OpticalVolumeInfo(
            mount_path=str(entry),
            volume_name=entry.name,
            is_optical=True,
            reason="optical_video_ts",
            disk_id=disk_id,
            optical_media_type="DVD-ROM",
            structure_markers=["VIDEO_TS"],
            disk_size_bytes=7_000_000_000,
            needs_settle=False,
        )

    import auto_ripper as ar_mod

    monkeypatch.setattr(ar_mod, "inspect_volume_optical", fake_inspect)
    monkeypatch.setattr(ar_mod, "get_mount_table", lambda **kw: {})

    ripper = AutoRipper(
        monitor=mon,
        catalog_store=store,
        volumes_dir=vols,
        nas_root=nas_root,
        cache_dir=tmp_path / "cache",
        logs_dir=tmp_path / "logs",
        state_path=tmp_path / "state.json",
        global_lock_path=tmp_path / "global.lock",
        locks_dir=tmp_path / "locks",
        sleep_fn=lambda _: None,
    )
    # Pass 1: S2D1 launches immediately, S2D2 defers cleanly until S2D1 finishes probing and publishes its slot file
    res = ripper.scan_once(dry_run=False, debounce_seconds=0.0)
    assert res["ok"] is True
    assert len(mon.started) == 1
    assert mon.started[0]["expected_volume"] == "ARRESTED_DEVELOPMENT_S2D1"
    assert mon.started[0]["season"] == 2
    assert mon.started[0]["episode_start"] == 1
    d2_decs = [d for d in res["decisions"] if d.get("volume_name") == "ARRESTED_DEVELOPMENT_S2D2"]
    assert d2_decs and d2_decs[0]["action"] == "skipped"
    assert d2_decs[0]["reason"].startswith("waiting_for_earlier_disc_slot:")

    # Pass 2: Once S2D1 is active and has published its finalized slot reservation (e.g. 4 episodes),
    # S2D2 launches at episode_start=5 (never using a bogus hardcoded 6-per-disc guess!)
    d1_pid = os.getpid()
    slots_dir = tmp_path / "cache" / "active-tv-slots"
    slots_dir.mkdir(parents=True, exist_ok=True)
    (slots_dir / f"pid-{d1_pid}.json").write_text(
        json.dumps(
            {
                "pid": d1_pid,
                "title": "Arrested Development",
                "season": 2,
                "episode_start": 1,
                "episode_count": 4,
            }
        ),
        encoding="utf-8",
    )
    drives[0]["active_rip"] = {
        "pid": d1_pid,
        "disk_id": "disk5",
        "device": "disc:0",
        "expected_volume": "ARRESTED_DEVELOPMENT_S2D1",
        "queue_meta": {"title": "Arrested Development", "season": 2, "episode_start": 1},
    }
    res2 = ripper.scan_once(dry_run=False, debounce_seconds=0.0)
    assert res2["ok"] is True
    assert len(mon.started) == 2
    by_vol = {call["expected_volume"]: call for call in mon.started}
    assert by_vol["ARRESTED_DEVELOPMENT_S2D2"]["season"] == 2
    assert by_vol["ARRESTED_DEVELOPMENT_S2D2"]["episode_start"] == 5


def test_disc2_after_disc1_on_nas_starts_at_max_plus_one(tmp_path: Path):
    movies, tv_shows = _sample_catalog_entries()
    cat_path = tmp_path / "catalog_cache.json"
    _write_catalog(cat_path, movies=movies, tv_shows=tv_shows)
    store = CatalogStore(
        catalog_path=cat_path,
        aliases_path=tmp_path / "disc_aliases.json",
        ledger_path=tmp_path / "rip_ledger.json",
    )

    nas_root = tmp_path / "nas"
    s01_dir = nas_root / "TV Shows" / "Arrested Development" / "Season 01"
    s01_dir.mkdir(parents=True)
    for ep in range(1, 8):
        (s01_dir / f"Arrested Development - S01E{ep:02d}.mkv").write_bytes(b"ep-data")

    mon = _FakeMonitor(tmp_path / "cache", [])
    ripper = AutoRipper(
        monitor=mon,
        catalog_store=store,
        volumes_dir=tmp_path / "Volumes",
        nas_root=nas_root,
        cache_dir=tmp_path / "cache",
        logs_dir=tmp_path / "logs",
        state_path=tmp_path / "state.json",
        global_lock_path=tmp_path / "global.lock",
        locks_dir=tmp_path / "locks",
    )
    ep_start = ripper._resolve_tv_disc_episode_start(
        title="Arrested Development",
        season=1,
        disc_num=2,
        explicit_ep_start=None,
        explicit_episode_range=False,
        snap={"active_rips": [], "drives": []},
        launched_tv_plans=[],
    )
    assert ep_start == 8


def test_disc2_respects_active_burndvd_slot_reservation(tmp_path: Path):
    cache_dir = tmp_path / "cache"
    slots_dir = cache_dir / "active-tv-slots"
    slots_dir.mkdir(parents=True)
    # Use our own live PID so _pid_alive() returns True
    (slots_dir / f"pid-{os.getpid()}.json").write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "title": "Arrested Development",
                "season": 2,
                "episode_start": 1,
                "episode_count": 6,
            }
        ),
        encoding="utf-8",
    )

    mon = _FakeMonitor(cache_dir, [])
    ripper = AutoRipper(
        monitor=mon,
        volumes_dir=tmp_path / "Volumes",
        nas_root=tmp_path / "nas",
        cache_dir=cache_dir,
        logs_dir=tmp_path / "logs",
        state_path=tmp_path / "state.json",
        global_lock_path=tmp_path / "global.lock",
        locks_dir=tmp_path / "locks",
    )
    ep_start = ripper._resolve_tv_disc_episode_start(
        title="Arrested Development",
        season=2,
        disc_num=2,
        explicit_ep_start=None,
        explicit_episode_range=False,
        snap={"active_rips": [], "drives": []},
        launched_tv_plans=[],
    )
    assert ep_start == 7
