"""Unit tests for catalog_matcher normalization: studio prefixes, disc-side/edition suffixes,
CamelCase splitting, and built-in aliases (Guardians 3, Naruto Shippuden)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from catalog_matcher import CatalogStore, _expand_volume_queries


def _make_store(tmp_path: Path) -> CatalogStore:
    catalog_path = tmp_path / "catalog_cache.json"
    aliases_path = tmp_path / "disc_aliases.json"
    ledger_path = tmp_path / "rip_ledger.json"
    catalog = {
        "fetched_at": "2026-12-04T00:00:00Z",
        "fetched_ts": 9999999999.0,
        "movies": [
            {"title": "Idiocracy", "canonical_title": "Idiocracy (2006)", "year": "2006", "tab": "Movies", "row": 344, "owned": "Yes", "notes": ""},
            {"title": "Mad Max: Fury Road", "canonical_title": "Mad Max: Fury Road (2015)", "year": "2015", "tab": "Movies", "row": 518, "owned": "Yes", "notes": ""},
            {"title": "Guardians of the Galaxy", "canonical_title": "Guardians of the Galaxy (2014)", "year": "2014", "tab": "Movies", "row": 493, "owned": "Yes", "notes": ""},
            {"title": "Guardians of the Galaxy Vol. 2", "canonical_title": "Guardians of the Galaxy Vol. 2 (2017)", "year": "2017", "tab": "Movies", "row": 553, "owned": "", "notes": ""},
            {"title": "Guardians of the Galaxy Vol. 3", "canonical_title": "Guardians of the Galaxy Vol. 3 (2023)", "year": "2023", "tab": "Movies", "row": 665, "owned": "Yes", "notes": ""},
            {"title": "Aladdin", "canonical_title": "Aladdin (1992)", "year": "1992", "tab": "Movies", "row": 101, "owned": "Yes", "notes": ""},
            {"title": "Toy Story", "canonical_title": "Toy Story (1995)", "year": "1995", "tab": "Movies", "row": 102, "owned": "Yes", "notes": ""},
            {"title": "Superbad", "canonical_title": "Superbad (2007)", "year": "2007", "tab": "Movies", "row": 103, "owned": "Yes", "notes": ""},
            {"title": "Memento", "canonical_title": "Memento (2000)", "year": "2000", "tab": "Movies", "row": 104, "owned": "Yes", "notes": ""},
        ],
        "tv_shows": [
            {"title": "Naruto", "canonical_title": "Naruto", "year": "2002", "years": "2002-2017", "tab": "TV Shows", "row": 45, "owned": "Yes", "notes": ""},
            {"title": "Naruto Shippuden", "canonical_title": "Naruto Shippuden", "year": "2007", "years": "2007-2017", "tab": "TV Shows", "row": 46, "owned": "Yes", "notes": ""},
            {"title": "Andor", "canonical_title": "Andor", "year": "2022", "years": "2022-", "tab": "TV Shows", "row": 153, "owned": "Yes", "notes": ""},
            {"title": "Attack on Titan", "canonical_title": "Attack on Titan", "year": "2013", "years": "2013-2023", "tab": "TV Shows", "row": 93, "owned": "Yes", "notes": ""},
        ],
    }
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
    return CatalogStore(
        catalog_path=catalog_path,
        aliases_path=aliases_path,
        ledger_path=ledger_path,
        ttl_seconds=9999999.0,
    )


def test_strip_studio_prefixes(tmp_path: Path):
    store = _make_store(tmp_path)
    r1 = store.match_disc_to_catalog("WALT_DISNEY_ALADDIN")
    assert r1.matched and r1.canonical_title == "Aladdin (1992)"

    r2 = store.match_disc_to_catalog("PIXAR_TOY_STORY_UHD")
    assert r2.matched and r2.canonical_title == "Toy Story (1995)"

    r3 = store.match_disc_to_catalog("MARVEL_STUDIOS_GUARDIANS_OF_THE_GALAXY")
    assert r3.matched and r3.canonical_title == "Guardians of the Galaxy (2014)"


def test_strip_disc_side_and_edition_suffixes(tmp_path: Path):
    store = _make_store(tmp_path)
    r1 = store.match_disc_to_catalog("IDIOCRACY_SIDEA")
    assert r1.matched and r1.canonical_title == "Idiocracy (2006)"

    r2 = store.match_disc_to_catalog("MEMENTO_SIDEB")
    assert r2.matched and r2.canonical_title == "Memento (2000)"

    r3 = store.match_disc_to_catalog("MAD_MAX_FURY_ROAD_BLACK_CHROME")
    assert r3.matched and r3.canonical_title == "Mad Max: Fury Road (2015)"

    r4 = store.match_disc_to_catalog("SUPERBAD_UNRATED")
    assert r4.matched and r4.canonical_title == "Superbad (2007)"


def test_split_camel_case(tmp_path: Path):
    queries, _, is_generic = _expand_volume_queries("AttackOnTitan")
    assert not is_generic
    assert "attack on titan" in queries

    store = _make_store(tmp_path)
    r1 = store.match_disc_to_catalog("AttackOnTitan")
    assert r1.matched and r1.canonical_title == "Attack on Titan"

    r2 = store.match_disc_to_catalog("AttackOnTitan_S1_D1", media_type_hint="tv-season")
    assert r2.matched and r2.canonical_title == "Attack on Titan"


def test_builtin_aliases_guardians3_and_naruto_shippuden(tmp_path: Path):
    store = _make_store(tmp_path)
    r1 = store.match_disc_to_catalog("MARVEL_STUDIOS_GUARDIANS_3")
    assert r1.matched
    assert r1.canonical_title == "Guardians of the Galaxy Vol. 3 (2023)"

    r2 = store.match_disc_to_catalog("NARUTO_SHIPPUDEN_S1_D1", media_type_hint="tv-season")
    assert r2.matched
    assert r2.canonical_title == "Naruto Shippuden"

    r3 = store.match_disc_to_catalog("Naruto Shippuden")
    assert r3.matched
    assert r3.canonical_title == "Naruto Shippuden"


def test_andor_complete_first_season_parses_as_tv_and_matches_catalog(tmp_path: Path):
    from drive_monitor import parse_volume_guess

    for vol, exp_disc in [
        ("ANDOR_COMPLETE_FIRST_SEASON_D1", 1),
        ("ANDOR_COMPLETE_FIRST_SEASON_D2", 2),
        ("ANDOR_COMPLETE_FIRST_SEASON_D3", 3),
    ]:
        g = parse_volume_guess(vol)
        assert g["media_type"] == "tv-season"
        assert g["title"] == "Andor"
        assert g["season"] == 1
        assert g["disc_num"] == exp_disc

    g2 = parse_volume_guess("SEVERANCE_THE_COMPLETE_SECOND_SEASON_DISC_2")
    assert g2["media_type"] == "tv-season"
    assert g2["title"] == "Severance"
    assert g2["season"] == 2
    assert g2["disc_num"] == 2

    store = _make_store(tmp_path)
    res = store.match_disc_to_catalog("ANDOR_COMPLETE_FIRST_SEASON_D2")
    assert res.matched is True
    assert res.canonical_title == "Andor"
    assert res.tab == "TV Shows"
