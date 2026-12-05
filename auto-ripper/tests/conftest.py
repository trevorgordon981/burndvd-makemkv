"""Isolate pytest runs from live ~/.cache/burndvd/drive-identity-map.json."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_burndvd_cache_and_identity_map(tmp_path, monkeypatch):
    cache_dir = tmp_path / "burndvd-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BURNDVD_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("BURNDVD_IDENTITY_MAP", str(cache_dir / "drive-identity-map.json"))
