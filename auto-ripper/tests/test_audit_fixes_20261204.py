"""Comprehensive regression tests for the 2026-12-04 adversarial ripper audit fixes
(Bugs #1, #2, #3, #5, #6, #7, #8 in auto-ripper)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import auto_ripper as ar_mod
from auto_ripper import (
    AutoRipper,
    OpticalVolumeInfo,
    check_nas_duplicate,
    format_skip_reason,
    normalize_volume_metadata,
)
from catalog_matcher import CatalogStore
from drive_monitor import parse_volume_guess


def _make_audit_store(tmp_path: Path) -> CatalogStore:
    catalog = {
        "fetched_at": "2026-12-04T00:00:00Z",
        "fetched_ts": 9999999999.0,
        "movies": [
            {"title": "Watchmen", "canonical_title": "Watchmen (2009)", "year": "2009", "tab": "Movies", "row": 406, "owned": "Yes", "notes": ""},
            {"title": "Guardians of the Galaxy", "canonical_title": "Guardians of the Galaxy (2014)", "year": "2014", "tab": "Movies", "row": 493, "owned": "Yes", "notes": ""},
            {"title": "Guardians of the Galaxy Vol. 2", "canonical_title": "Guardians of the Galaxy Vol. 2 (2017)", "year": "2017", "tab": "Movies", "row": 553, "owned": "", "notes": ""},
            {"title": "Jackass 2.5", "canonical_title": "Jackass 2.5 (2007)", "year": "2007", "tab": "Movies", "row": 363, "owned": "Yes", "notes": ""},
            {"title": "Jackass 3.5", "canonical_title": "Jackass 3.5 (2011)", "year": "2011", "tab": "Movies", "row": 436, "owned": "Yes", "notes": ""},
            {"title": "Mobile Suit Gundam F91", "canonical_title": "Mobile Suit Gundam F91 (1991)", "year": "1991", "tab": "Movies", "row": 168, "owned": "Yes", "notes": ""},
        ],
        "tv_shows": [
            {"title": "Peanuts Holiday Specials (4-Pack)", "canonical_title": "Peanuts Holiday Specials (4-Pack)", "year": "1965", "tab": "TV Shows", "row": 2, "owned": "Yes", "notes": ""},
            {"title": "Mobile Suit Gundam (UC Library)", "canonical_title": "Mobile Suit Gundam (UC Library)", "year": "1979", "tab": "TV Shows", "row": 3, "owned": "Yes", "notes": ""},
            {"title": "Dragon Ball Z", "canonical_title": "Dragon Ball Z", "year": "1989", "tab": "TV Shows", "row": 4, "owned": "Yes", "notes": ""},
            {"title": "Batman: The Animated Series", "canonical_title": "Batman: The Animated Series", "year": "1992", "tab": "TV Shows", "row": 7, "owned": "Yes", "notes": ""},
            {"title": "Jackass", "canonical_title": "Jackass", "year": "2000", "tab": "TV Shows", "row": 36, "owned": "Yes", "notes": ""},
            {"title": "The Office (UK)", "canonical_title": "The Office (UK)", "year": "2001", "tab": "TV Shows", "row": 42, "owned": "", "notes": ""},
            {"title": "Naruto", "canonical_title": "Naruto", "year": "2002", "tab": "TV Shows", "row": 45, "owned": "Yes", "notes": ""},
            {"title": "Fullmetal Alchemist", "canonical_title": "Fullmetal Alchemist", "year": "2003", "tab": "TV Shows", "row": 50, "owned": "Yes", "notes": ""},
            {"title": "The Office (US)", "canonical_title": "The Office (US)", "year": "2005", "tab": "TV Shows", "row": 60, "owned": "Yes", "notes": ""},
            {"title": "Fullmetal Alchemist: Brotherhood", "canonical_title": "Fullmetal Alchemist: Brotherhood", "year": "2009", "tab": "TV Shows", "row": 74, "owned": "Yes", "notes": ""},
            {"title": "Attack on Titan", "canonical_title": "Attack on Titan", "year": "2013", "tab": "TV Shows", "row": 93, "owned": "Yes", "notes": ""},
            {"title": "True Detective (Season 1)", "canonical_title": "True Detective (Season 1)", "year": "2014", "tab": "TV Shows", "row": 109, "owned": "Yes", "notes": ""},
            {"title": "Demon Slayer: Kimetsu no Yaiba", "canonical_title": "Demon Slayer: Kimetsu no Yaiba", "year": "2019", "tab": "TV Shows", "row": 141, "owned": "Yes", "notes": ""},
            {"title": "Watchmen", "canonical_title": "Watchmen", "year": "2019", "tab": "TV Shows", "row": 144, "owned": "Yes", "notes": ""},
            {"title": "True Detective: Night Country", "canonical_title": "True Detective: Night Country", "year": "2024", "tab": "TV Shows", "row": 164, "owned": "", "notes": ""},
        ],
    }
    cat_path = tmp_path / "catalog_cache.json"
    cat_path.write_text(json.dumps(catalog), encoding="utf-8")
    return CatalogStore(
        catalog_path=cat_path,
        aliases_path=tmp_path / "disc_aliases.json",
        ledger_path=tmp_path / "rip_ledger.json",
    )


class _StubMonitor:
    def __init__(self, cache_dir: Path, drives=None, active_rips=None):
        self.cache_dir = cache_dir
        self._drives = drives or []
        self._active_rips = active_rips or []
        self.started = []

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
        return {"media_type": g["media_type"], "season": g["season"], "disc_num": g["disc_num"], "episode_start": 1}

    def start_rip(self, **kwargs):
        self.started.append(kwargs)
        idx = len(self.started)
        return {
            "pid": 60000 + idx,
            "device": f"disc:{kwargs['drive_num'] - 1}",
            "title": kwargs["title"],
            "target_root": kwargs["target_root"],
            "log_file": f"/tmp/audit-rip-{idx}.log",
            "state_file": f"/tmp/audit-state-{idx}.json",
            "queue_file": f"/tmp/audit-queue-{idx}.csv",
        }


# --- Bug #1 & #7: No hardcoded 6-ep inflation & defer Disc N+1 while earlier disc probes ---

def test_bug1_disc2_empty_nas_passes_sentinel_1_instead_of_inflated_7(tmp_path: Path):
    mon = _StubMonitor(tmp_path / "cache")
    ripper = AutoRipper(
        monitor=mon,
        volumes_dir=tmp_path / "Volumes",
        nas_root=tmp_path / "nas",
        cache_dir=tmp_path / "cache",
        logs_dir=tmp_path / "logs",
        state_path=tmp_path / "state.json",
        global_lock_path=tmp_path / "global.lock",
        locks_dir=tmp_path / "locks",
    )
    # Empty NAS, no active earlier disc -> sentinel 1 so burndvd computes from actual probed episode_count
    ep_start = ripper._resolve_tv_disc_episode_start(
        title="True Detective",
        season=1,
        disc_num=2,
        explicit_ep_start=None,
        explicit_episode_range=False,
        snap={"active_rips": [], "drives": []},
        launched_tv_plans=[],
    )
    assert ep_start == 1


def test_bug7_disc2_defers_while_disc1_probing_without_slot_file(tmp_path: Path):
    mon = _StubMonitor(tmp_path / "cache")
    ripper = AutoRipper(
        monitor=mon,
        volumes_dir=tmp_path / "Volumes",
        nas_root=tmp_path / "nas",
        cache_dir=tmp_path / "cache",
        logs_dir=tmp_path / "logs",
        state_path=tmp_path / "state.json",
        global_lock_path=tmp_path / "global.lock",
        locks_dir=tmp_path / "locks",
    )
    snap = {
        "active_rips": [
            {
                "pid": os.getpid(),
                "expected_volume": "TRUE_DETECTIVE_DISC1",
                "queue_meta": {"title": "True Detective", "season": 1, "episode_start": 1},
            }
        ],
        "drives": [],
    }
    reason = ripper._check_same_season_earlier_disc_pending(
        title="True Detective",
        season=1,
        disc_num=2,
        explicit_episode_range=False,
        snap=snap,
        launched_tv_plans=[],
    )
    assert reason is not None and reason.startswith("waiting_for_earlier_disc_slot:")
    ui = format_skip_reason(reason)
    assert ui["code"] == "waiting_for_earlier_disc_slot"
    assert ui["safe_to_eject"] is False

    # Once Disc 1 publishes its finalized slot file with 3 episodes, deferral clears and Disc 2 starts at 4
    slots_dir = tmp_path / "cache" / "active-tv-slots"
    slots_dir.mkdir(parents=True)
    (slots_dir / f"pid-{os.getpid()}.json").write_text(
        json.dumps({"pid": os.getpid(), "title": "True Detective", "season": 1, "episode_start": 1, "episode_count": 3}),
        encoding="utf-8",
    )
    assert (
        ripper._check_same_season_earlier_disc_pending(
            title="True Detective",
            season=1,
            disc_num=2,
            explicit_episode_range=False,
            snap=snap,
            launched_tv_plans=[],
        )
        is None
    )
    assert (
        ripper._resolve_tv_disc_episode_start(
            title="True Detective",
            season=1,
            disc_num=2,
            explicit_ep_start=None,
            explicit_episode_range=False,
            snap=snap,
            launched_tv_plans=[],
        )
        == 4
    )


# --- Bug #2: Naruto Shippuden never misrouted to Naruto ---

def test_bug2_naruto_shippuden_never_routes_to_naruto(tmp_path: Path):
    store = _make_audit_store(tmp_path)
    nas = tmp_path / "nas"
    (nas / "TV Shows" / "Naruto").mkdir(parents=True)
    (nas / "TV Shows" / "Naruto Shippuden").mkdir(parents=True)

    for label in [
        "NARUTO_SHIPPUDEN_DISC1",
        "NARUTO_SHIPPUDEN_SET1_D1",
        "NARUTO_SHIPPUDEN_187_192",
        "Naruto Shippuden 459 - 465",
    ]:
        prelim = normalize_volume_metadata(label, nas_root=nas)
        m = store.match_disc_to_catalog(label, media_type_hint=prelim["media_type"])
        assert m.canonical_title != "Naruto", f"{label} misrouted to Naruto!"
        meta = normalize_volume_metadata(label, nas_root=nas, catalog_match=m)
        assert meta["media_type"] == "tv-season", label
        assert meta["title"] == "Naruto Shippuden", label
        assert meta["target_root"] == str(nas / "TV Shows" / "Naruto Shippuden"), label


# --- Bug #3: completed_volumes stores published episodes & does not falsely block TV re-rips ---

def test_bug3_true_detective_disc1_rerip_not_blocked_by_s01e04_e06(tmp_path: Path):
    nas = tmp_path / "nas"
    s01 = nas / "TV Shows" / "True Detective" / "Season 01"
    s01.mkdir(parents=True)
    for ep in (4, 5, 6):
        (s01 / f"True Detective - S01E{ep:02d}.mkv").write_bytes(b"disc2-ep")

    meta_d1 = {
        "title": "True Detective",
        "media_type": "tv-season",
        "raw_volume": "TRUE_DETECTIVE_DISC1",
        "season": 1,
        "disc_num": 1,
        "episode_start": None,
        "episode_end": None,
    }
    # Legacy completed_volumes entry (no episodes list): S01E04-E06 does NOT contain ep 1 -> must NOT block Disc 1!
    legacy_comp = {"true detective disc1": {"target_root": str(nas / "TV Shows" / "True Detective"), "title": "True Detective"}}
    assert check_nas_duplicate(meta_d1, nas_root=nas, completed_volumes=legacy_comp) is None

    # Recorded episodes entry: requires set(recorded_eps).issubset(actual_eps)
    rec_comp = {"true detective disc1": {"target_root": str(nas / "TV Shows" / "True Detective"), "title": "True Detective", "episodes": [1, 2, 3]}}
    assert check_nas_duplicate(meta_d1, nas_root=nas, completed_volumes=rec_comp) is None

    # Once E01-E03 are actually on NAS, duplicate guard DOES match
    for ep in (1, 2, 3):
        (s01 / f"True Detective - S01E{ep:02d}.mkv").write_bytes(b"disc1-ep")
    dup = check_nas_duplicate(meta_d1, nas_root=nas, completed_volumes=rec_comp)
    assert dup is not None and dup["matched"] is True


def test_bug3_reconcile_outcomes_persists_published_tv_episodes(tmp_path: Path):
    cache = tmp_path / "cache"
    cache.mkdir()
    st = cache / "state-td-d1.json"
    ex = cache / "state-td-d1.json.exit"
    ep1 = tmp_path / "True Detective - S01E01.mkv"
    ep2 = tmp_path / "True Detective - S01E02.mkv"
    ep3 = tmp_path / "True Detective - S01E03.mkv"
    for p in (ep1, ep2, ep3):
        p.write_bytes(b"video")
    st.write_text(
        json.dumps({"completed": [{"files": [str(ep1), str(ep2), str(ep3)]}]}),
        encoding="utf-8",
    )
    ex.write_text(json.dumps({"exit_code": 0, "reason": "ok"}), encoding="utf-8")

    ripper = AutoRipper(
        monitor=_StubMonitor(cache),
        catalog_store=_make_audit_store(tmp_path),
        volumes_dir=tmp_path / "Volumes",
        nas_root=tmp_path / "nas",
        cache_dir=cache,
        logs_dir=tmp_path / "logs",
        state_path=tmp_path / "state.json",
        global_lock_path=tmp_path / "global.lock",
        locks_dir=tmp_path / "locks",
    )
    state = ripper.load_state()
    state["launched_jobs"].append(
        {
            "pid": 99999999,
            "volume_name": "TRUE_DETECTIVE_DISC1",
            "title": "True Detective",
            "media_type": "tv-season",
            "target_root": str(tmp_path / "nas" / "TV Shows" / "True Detective"),
            "state_file": str(st),
            "outcome": "running",
        }
    )
    ripper.reconcile_outcomes(state, persist=True)
    rec = state["completed_volumes"]["true detective disc1"]
    assert rec["episodes"] == [1, 2, 3]
    assert rec["season"] == 1


# --- Bug #5: All 5 movie vs TV & sequel traps ---

def test_bug5_all_five_catalog_and_parser_traps(tmp_path: Path):
    store = _make_audit_store(tmp_path)
    nas = tmp_path / "nas"

    # 1. WATCHMEN_DISC1 / WATCHMEN_D2 -> TV Shows Watchmen; WATCHMEN_UHD -> Movie Watchmen (2009)
    for lbl in ("WATCHMEN_DISC1", "WATCHMEN_D2"):
        prelim = normalize_volume_metadata(lbl, nas_root=nas)
        m = store.match_disc_to_catalog(lbl, media_type_hint=prelim["media_type"])
        assert m.matched and m.tab == "TV Shows" and m.canonical_title == "Watchmen", lbl
    m_uhd = store.match_disc_to_catalog("WATCHMEN_UHD", media_type_hint="movie")
    assert m_uhd.matched and m_uhd.tab == "Movies" and m_uhd.canonical_title == "Watchmen (2009)"

    # 2. GUARDIANS_OF_THE_GALAXY_VOL_2_UHD -> Vol. 2 (2017), NOT 2014
    prelim_g2 = normalize_volume_metadata("GUARDIANS_OF_THE_GALAXY_VOL_2_UHD", nas_root=nas)
    m_g2 = store.match_disc_to_catalog("GUARDIANS_OF_THE_GALAXY_VOL_2_UHD", media_type_hint=prelim_g2["media_type"])
    assert m_g2.matched and m_g2.tab == "Movies" and m_g2.canonical_title == "Guardians of the Galaxy Vol. 2 (2017)"

    # 3. JACKASS_2_5 / JACKASS_3_5 -> Movies, NOT TV E02-E05 / E03-E05
    for lbl, exp in [("JACKASS_2_5", "Jackass 2.5 (2007)"), ("JACKASS_3_5", "Jackass 3.5 (2011)")]:
        g = parse_volume_guess(lbl)
        assert g["media_type"] == "movie" and g["episode_start"] is None and g["episode_end"] is None, lbl
        m = store.match_disc_to_catalog(lbl, media_type_hint=g["media_type"])
        assert m.matched and m.tab == "Movies" and m.canonical_title == exp, lbl

    # 4. MOBILE_SUIT_GUNDAM_F91_DISC1 -> Movie F91, NOT TV UC Library
    m_f91 = store.match_disc_to_catalog("MOBILE_SUIT_GUNDAM_F91_DISC1", media_type_hint="movie")
    assert m_f91.matched and m_f91.tab == "Movies" and m_f91.canonical_title == "Mobile Suit Gundam F91 (1991)"

    # 5. Tracker parentheticals + studio abbreviations
    checks = [
        ("DBZ_S1D1", "Dragon Ball Z", "TV Shows"),
        ("FMA_DISC1", "Fullmetal Alchemist: Brotherhood", "TV Shows"),
        ("FMAB_DISC1", "Fullmetal Alchemist: Brotherhood", "TV Shows"),
        ("FMA_BROTHERHOOD_D1", "Fullmetal Alchemist: Brotherhood", "TV Shows"),
        ("PEANUTS_HOLIDAY_SPECIALS", "Peanuts Holiday Specials (4-Pack)", "TV Shows"),
        ("TRUE_DETECTIVE_VOL1", "True Detective (Season 1)", "TV Shows"),
        ("THE_OFFICE_S1D1", "The Office (US)", "TV Shows"),
    ]
    for lbl, exp_canon, exp_tab in checks:
        prelim = normalize_volume_metadata(lbl, nas_root=nas)
        m = store.match_disc_to_catalog(lbl, media_type_hint=prelim["media_type"])
        assert m.matched and m.canonical_title == exp_canon and m.tab == exp_tab, f"{lbl}: got {m}"


# --- Bug #6: Clean NAS TV folder names + existing NAS folder reuse ---

def test_bug6_tv_folder_sanitization_and_existing_folder_reuse(tmp_path: Path):
    store = _make_audit_store(tmp_path)
    nas = tmp_path / "nas"
    tv = nas / "TV Shows"
    for existing in [
        "Demon Slayer",
        "Mobile Suit Gundam",
        "The Office",
        "Attack on Titan",
        "AttackOnTitan",
        "Naruto",
        "Naruto Shippuden",
        "Fullmetal Alchemist",
    ]:
        (tv / existing).mkdir(parents=True)

    # Reuse Demon Slayer for "Demon Slayer: Kimetsu no Yaiba"
    m_ds = store.match_disc_to_catalog("DEMON_SLAYER_S1D1", media_type_hint="tv-season")
    meta_ds = normalize_volume_metadata("DEMON_SLAYER_S1D1", nas_root=nas, catalog_match=m_ds)
    assert meta_ds["target_root"] == str(tv / "Demon Slayer")

    # Reuse Mobile Suit Gundam for "Mobile Suit Gundam (UC Library)"
    m_msg = store.match_disc_to_catalog("MOBILE_SUIT_GUNDAM_DISC1", media_type_hint="tv-season")
    meta_msg = normalize_volume_metadata("MOBILE_SUIT_GUNDAM_DISC1", nas_root=nas, catalog_match=m_msg)
    assert meta_msg["target_root"] == str(tv / "Mobile Suit Gundam")

    # Reuse The Office for "The Office (US)"
    m_off = store.match_disc_to_catalog("THE_OFFICE_S1D1", media_type_hint="tv-season")
    meta_off = normalize_volume_metadata("THE_OFFICE_S1D1", nas_root=nas, catalog_match=m_off)
    assert meta_off["target_root"] == str(tv / "The Office")

    # Prefer spaced "Attack on Titan" over legacy "AttackOnTitan"
    m_aot = store.match_disc_to_catalog("ATTACK_ON_TITAN_S1D1", media_type_hint="tv-season")
    meta_aot = normalize_volume_metadata("ATTACK_ON_TITAN_S1D1", nas_root=nas, catalog_match=m_aot)
    assert meta_aot["target_root"] == str(tv / "Attack on Titan")

    # NEVER collapse Fullmetal Alchemist: Brotherhood into Fullmetal Alchemist, and sanitize ":" cleanly
    m_fmab = store.match_disc_to_catalog("FMAB_DISC1", media_type_hint="tv-season")
    meta_fmab = normalize_volume_metadata("FMAB_DISC1", nas_root=nas, catalog_match=m_fmab)
    assert meta_fmab["target_root"] == str(tv / "Fullmetal Alchemist - Brotherhood")
    assert ":" not in Path(meta_fmab["target_root"]).name

    # Strip "(4-Pack)" cleanly when creating a new folder
    m_p = store.match_disc_to_catalog("PEANUTS_HOLIDAY_SPECIALS")
    meta_p = normalize_volume_metadata("PEANUTS_HOLIDAY_SPECIALS", nas_root=nas, catalog_match=m_p)
    assert meta_p["target_root"] == str(tv / "Peanuts Holiday Specials")


# --- Bug #8: Escalating transient failure backoff (60s -> 120s -> 180s cap) ---

def test_bug8_transient_backoff_escalates_and_resets_without_poisoning_bad_discs(tmp_path: Path):
    now_box = [10000.0]
    cache = tmp_path / "cache"
    cache.mkdir()
    ripper = AutoRipper(
        monitor=_StubMonitor(cache),
        catalog_store=_make_audit_store(tmp_path),
        volumes_dir=tmp_path / "Volumes",
        nas_root=tmp_path / "nas",
        cache_dir=cache,
        logs_dir=tmp_path / "logs",
        state_path=tmp_path / "state.json",
        global_lock_path=tmp_path / "global.lock",
        locks_dir=tmp_path / "locks",
        now_fn=lambda: now_box[0],
    )
    state = ripper.load_state()

    def _add_transient_failure(idx: int, reason: str) -> None:
        st = cache / f"state-tr-{idx}.json"
        ex = cache / f"state-tr-{idx}.json.exit"
        st.write_text(json.dumps({"completed": []}), encoding="utf-8")
        ex.write_text(json.dumps({"exit_code": 4, "reason": reason}), encoding="utf-8")
        os.utime(ex, (now_box[0], now_box[0]))
        state["launched_jobs"].append(
            {
                "pid": 99999900 + idx,
                "volume_name": "WARRIOR",
                "title": "Warrior (2011)",
                "media_type": "movie",
                "target_root": str(tmp_path / "nas" / "Movies"),
                "state_file": str(st),
                "outcome": "running",
            }
        )
        ripper.reconcile_outcomes(state, persist=False)

    # 1st transient failure -> 60s backoff, bad_discs remains empty
    _add_transient_failure(1, "DRIVE_SLOT_BUSY")
    assert state["bad_discs"] == {}
    tb = state["transient_backoffs"]["warrior"]
    assert tb["consecutive_failures"] == 1
    assert tb["delay_seconds"] == 60.0
    assert tb["backoff_until_ts"] == 10060.0

    # 2nd transient failure -> 120s backoff
    now_box[0] = 10065.0
    _add_transient_failure(2, "DRIVE_SLOT_BUSY")
    tb = state["transient_backoffs"]["warrior"]
    assert tb["consecutive_failures"] == 2
    assert tb["delay_seconds"] == 120.0
    assert tb["backoff_until_ts"] == 10185.0

    # 3rd & 4th transient failures -> 180s cap
    now_box[0] = 10190.0
    _add_transient_failure(3, "DRIVE_SLOT_BUSY")
    assert state["transient_backoffs"]["warrior"]["delay_seconds"] == 180.0
    now_box[0] = 10375.0
    _add_transient_failure(4, "DRIVE_SLOT_BUSY")
    assert state["transient_backoffs"]["warrior"]["delay_seconds"] == 180.0

    # Success resets transient backoff completely
    st_ok = cache / "state-ok.json"
    ex_ok = cache / "state-ok.json.exit"
    mv = tmp_path / "Warrior (2011).mkv"
    mv.write_bytes(b"ok")
    st_ok.write_text(json.dumps({"completed": [{"files": [str(mv)]}]}), encoding="utf-8")
    ex_ok.write_text(json.dumps({"exit_code": 0, "reason": "ok"}), encoding="utf-8")
    state["launched_jobs"].append(
        {
            "pid": 99999950,
            "volume_name": "WARRIOR",
            "title": "Warrior (2011)",
            "media_type": "movie",
            "target_root": str(tmp_path / "nas" / "Movies"),
            "state_file": str(st_ok),
            "outcome": "running",
        }
    )
    ripper.reconcile_outcomes(state, persist=False)
    assert "warrior" not in state["transient_backoffs"]


def test_book_season_parsing_and_avatar_tv_vs_movie(tmp_path):
    """Avatar_Book_1_Disc_1 parses as TV Season 1 (Avatar: The Last Airbender) without breaking Avatar (2009) or The Jungle Book."""
    import json
    import catalog_matcher
    import drive_monitor
    import auto_ripper

    g1 = drive_monitor.parse_volume_guess("Avatar_Book_1_Disc_1")
    assert g1["media_type"] == "tv-season"
    assert g1["season"] == 1
    assert g1["disc_num"] == 1

    g2 = drive_monitor.parse_volume_guess("Avatar_Book_2_Disc_3")
    assert g2["media_type"] == "tv-season"
    assert g2["season"] == 2
    assert g2["disc_num"] == 3

    g_jb = drive_monitor.parse_volume_guess("THE_JUNGLE_BOOK_UHD")
    assert g_jb["media_type"] == "movie"
    assert g_jb["season"] is None

    cat_path = tmp_path / "catalog.json"
    cat_path.write_text(json.dumps({
        "movies": [
            {"title": "Avatar", "canonical_title": "Avatar (2009)", "year": "2009", "tab": "Movies", "row": 1, "owned": "Yes"},
            {"title": "Avatar: The Way of Water", "canonical_title": "Avatar: The Way of Water (2022)", "year": "2022", "tab": "Movies", "row": 2, "owned": "Yes"},
        ],
        "tv_shows": [
            {"title": "Avatar: The Last Airbender", "canonical_title": "Avatar: The Last Airbender", "year": "2005", "tab": "TV Shows", "row": 3, "owned": "Yes"},
        ],
    }), encoding="utf-8")
    store = catalog_matcher.CatalogStore(catalog_path=cat_path, aliases_path=tmp_path / "aliases.json", ledger_path=tmp_path / "ledger.json")
    cm_tv = store.match_disc_to_catalog("Avatar_Book_1_Disc_1", media_type_hint=g1["media_type"])
    assert cm_tv.matched and cm_tv.tab == "TV Shows" and cm_tv.canonical_title == "Avatar: The Last Airbender"
    meta_tv = auto_ripper.normalize_volume_metadata("Avatar_Book_1_Disc_1", nas_root=tmp_path, catalog_match=cm_tv)
    assert meta_tv["media_type"] == "tv-season" and meta_tv["season"] == 1 and meta_tv["disc_num"] == 1
    assert meta_tv["target_root"].endswith("TV Shows/Avatar - The Last Airbender")

    cm_mov = store.match_disc_to_catalog("AVATAR_UHD", media_type_hint="movie")
    assert cm_mov.matched and cm_mov.tab == "Movies" and cm_mov.canonical_title == "Avatar (2009)"


def test_auto_eject_unrecoverable_vs_keep_retryable(tmp_path):
    """Un-restartable failures auto-eject confirmed optical drives; retryable issues and active rips keep the disc in."""
    import auto_ripper

    ejected_cmds = []
    fake_now = [10000.0]

    def fake_run_cmd(cmd, timeout=10.0):
        if cmd[:2] == ["diskutil", "info"]:
            dev = cmd[2]
            if dev == "/dev/disk5":
                return 0, "Device Node: /dev/disk5\nOptical Media Type: BD-ROM\nOptical Drive Type: BD-RE BU40N\n", ""
            if dev == "/dev/disk9":
                return 0, "Device Node: /dev/disk9\nSolid State: Yes\nProtocol: USB\n", ""
            return 1, "", "not found"
        if cmd[:2] == ["diskutil", "eject"]:
            ejected_cmds.append(cmd[2])
            return 0, f"Disk {cmd[2]} ejected", ""
        return 0, "", ""

    ripper = auto_ripper.AutoRipper(
        volumes_dir=tmp_path / "Volumes",
        nas_root=tmp_path / "nas",
        cache_dir=tmp_path / "cache",
        logs_dir=tmp_path / "logs",
        state_path=tmp_path / "state.json",
        global_lock_path=tmp_path / "global.lock",
        locks_dir=tmp_path / "locks",
        run_cmd=fake_run_cmd,
        now_fn=lambda: fake_now[0],
        sleep_fn=lambda _: None,
    )
    state = {"auto_ejected_discs": {}}

    ok = ripper._eject_unrecoverable_optical_disc(
        disk_id="disk5",
        device_node="/dev/disk5",
        reason="bad_disc:read_crc_error",
        state=state,
        dedup_key="bad:scratched:disk5",
        active_disk_ids=set(),
        dry_run=False,
    )
    assert ok is True
    assert ejected_cmds == ["/dev/disk5"]

    ok_dup = ripper._eject_unrecoverable_optical_disc(
        disk_id="disk5",
        device_node="/dev/disk5",
        reason="bad_disc:read_crc_error",
        state=state,
        dedup_key="bad:scratched:disk5",
        active_disk_ids=set(),
        dry_run=False,
    )
    assert ok_dup is False
    assert ejected_cmds == ["/dev/disk5"]

    ok_active = ripper._eject_unrecoverable_optical_disc(
        disk_id="disk5",
        device_node="/dev/disk5",
        reason="mount_unreadable:io",
        state=state,
        dedup_key="unreadable:disk5",
        active_disk_ids={"disk5"},
        dry_run=False,
    )
    assert ok_active is False

    ok_nonopt = ripper._eject_unrecoverable_optical_disc(
        disk_id="disk9",
        device_node="/dev/disk9",
        reason="bad_disc:err",
        state=state,
        dedup_key="bad:usb:disk9",
        active_disk_ids=set(),
        dry_run=False,
    )
    assert ok_nonopt is False
    assert ejected_cmds == ["/dev/disk5"]
