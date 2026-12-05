"""Regression tests: owned catalog tie-breaking, (Season N) cleanup, and NAS episode-count cross-check."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from auto_ripper import check_nas_duplicate, normalize_volume_metadata
from catalog_matcher import CatalogStore


def _store(tmp_path: Path) -> CatalogStore:
    cat = tmp_path / "catalog.json"
    cat.write_text(
        json.dumps(
            {
                "fetched_at": "2026-12-04T00:00:00Z",
                "fetched_ts": 9999999999.0,
                "movies": [],
                "tv_shows": [
                    {"title": "True Detective (Season 1)", "canonical_title": "True Detective (Season 1)", "year": "2014", "tab": "TV Shows", "row": 109, "owned": "Yes", "notes": ""},
                    {"title": "True Detective: Night Country", "canonical_title": "True Detective: Night Country", "year": "2024", "tab": "TV Shows", "row": 164, "owned": "", "notes": ""},
                ],
            }
        ),
        encoding="utf-8",
    )
    return CatalogStore(catalog_path=cat, aliases_path=tmp_path / "aliases.json", ledger_path=tmp_path / "ledger.jsonl")


def test_owned_tie_break_prefers_owned_tv_show_and_strips_season_suffix(tmp_path: Path):
    store = _store(tmp_path)
    for vol, exp_disc in [("TRUE_DETECTIVE_DISC1", 1), ("TRUE_DETECTIVE_DISC2", 2)]:
        res = store.match_disc_to_catalog(vol)
        assert res.matched is True
        assert res.canonical_title == "True Detective (Season 1)"
        assert res.media_type == "tv-season"

        meta = normalize_volume_metadata(vol, nas_root=tmp_path, catalog_match=res)
        assert meta["media_type"] == "tv-season"
        assert meta["title"] == "True Detective"
        assert meta["season"] == 1
        assert meta["disc_num"] == exp_disc
        assert meta["target_root"] == str(tmp_path / "TV Shows" / "True Detective")


def test_disc2_never_blocked_by_single_movie_stub_and_completed_volumes_crosschecks_episodes(tmp_path: Path):
    # 1. Single misfiled Movie file must NEVER block Disc 2+
    movies = tmp_path / "Movies"
    movies.mkdir()
    (movies / "True Detective.mkv").write_bytes(b"single-ep-stub")
    meta_d2_movie = {"title": "True Detective", "media_type": "movie", "raw_volume": "TRUE_DETECTIVE_DISC2", "disc_num": 2}
    assert check_nas_duplicate(meta_d2_movie, nas_root=tmp_path) is None

    # 2. Stale Movies completed_volumes record must NOT block TV re-rip
    meta_d1_tv = {"title": "True Detective", "media_type": "tv-season", "raw_volume": "TRUE_DETECTIVE_DISC1", "season": 1, "disc_num": 1, "episode_start": 1, "episode_end": 3}
    stale_comp = {"true detective disc1": {"target_root": str(movies), "title": "True Detective"}}
    assert check_nas_duplicate(meta_d1_tv, nas_root=tmp_path, completed_volumes=stale_comp) is None

    # 3. TV completed_volumes with only 1 of 3 episodes on NAS must NOT block re-rip
    s01 = tmp_path / "TV Shows" / "True Detective" / "Season 01"
    s01.mkdir(parents=True)
    (s01 / "True Detective - S01E01.mkv").write_bytes(b"ep1")
    tv_comp = {"true detective disc1": {"target_root": str(tmp_path / "TV Shows" / "True Detective"), "title": "True Detective"}}
    assert check_nas_duplicate(meta_d1_tv, nas_root=tmp_path, completed_volumes=tv_comp) is None

    # 4. Once all 3 expected episodes (S01E01-E03) exist on NAS, duplicate guard DOES block
    (s01 / "True Detective - S01E02.mkv").write_bytes(b"ep2")
    (s01 / "True Detective - S01E03.mkv").write_bytes(b"ep3")
    dup = check_nas_duplicate(meta_d1_tv, nas_root=tmp_path, completed_volumes=tv_comp)
    assert dup is not None and dup["matched"] is True
