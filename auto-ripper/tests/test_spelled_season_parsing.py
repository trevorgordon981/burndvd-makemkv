"""Regression tests for spelled-out season ordinals/cardinals (e.g. ANDOR_COMPLETE_FIRST_SEASON_D1)."""

from __future__ import annotations

import json
from pathlib import Path

from catalog_matcher import CatalogStore, _expand_volume_queries
from drive_monitor import parse_volume_guess


def test_spelled_out_season_parses_as_tv_and_matches_catalog(tmp_path: Path):
    for vol, exp_disc in [
        ("ANDOR_COMPLETE_FIRST_SEASON_D1", 1),
        ("ANDOR_COMPLETE_FIRST_SEASON_D2", 2),
        ("ANDOR_COMPLETE_FIRST_SEASON_D3", 3),
    ]:
        guess = parse_volume_guess(vol)
        assert guess["media_type"] == "tv-season"
        assert guess["title"] == "Andor"
        assert guess["season"] == 1
        assert guess["disc_num"] == exp_disc

    g2 = parse_volume_guess("SEVERANCE_THE_COMPLETE_SECOND_SEASON_DISC_2")
    assert g2["media_type"] == "tv-season"
    assert g2["title"] == "Severance"
    assert g2["season"] == 2
    assert g2["disc_num"] == 2

    queries, _, is_generic = _expand_volume_queries("ANDOR_COMPLETE_FIRST_SEASON_D2")
    assert not is_generic
    assert "andor" in queries

    cache = tmp_path / "catalog.json"
    cache.write_text(
        json.dumps(
            {
                "fetched_at": "2026-12-04T00:00:00Z",
                "fetched_ts": 9999999999.0,
                "movies": [],
                "tv_shows": [
                    {
                        "title": "Andor",
                        "canonical_title": "Andor",
                        "year": "2022",
                        "years": "2022-",
                        "tab": "TV Shows",
                        "row": 153,
                        "owned": "Yes",
                        "notes": "",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    store = CatalogStore(catalog_path=cache, aliases_path=tmp_path / "aliases.json", ledger_path=tmp_path / "ledger.jsonl")
    res = store.match_disc_to_catalog("ANDOR_COMPLETE_FIRST_SEASON_D2")
    assert res.matched is True
    assert res.canonical_title == "Andor"
    assert res.tab == "TV Shows"
