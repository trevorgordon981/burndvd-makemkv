"""Isolate pytest runs from live ~/.cache/burndvd/ and ~/.local/state/burndvd/."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_burndvd_cache_and_identity_map(tmp_path, monkeypatch):
    cache_dir = tmp_path / "burndvd-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    slots_dir = cache_dir / "active-tv-slots"
    receipts_path = cache_dir / "disc-receipts.jsonl"
    monkeypatch.setenv("BURNDVD_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("BURNDVD_ACTIVE_TV_SLOTS_DIR", str(slots_dir))
    monkeypatch.setenv("BURNDVD_IDENTITY_MAP", str(cache_dir / "drive-identity-map.json"))
    monkeypatch.setenv("BURNDVD_RECEIPTS_PATH", str(receipts_path))
    monkeypatch.setenv("BURNDVD_STAGING_DIR", str(cache_dir / "staging"))
    monkeypatch.setenv("BURNDVD_LOCK_DIR", str(cache_dir / "locks"))

    # Also patch already-imported module-level defaults so tests never touch live paths.
    try:
        from burndvd import config, receipts
        monkeypatch.setattr(config, "DISC_RECEIPT_DEFAULT", receipts_path, raising=False)
        monkeypatch.setattr(receipts, "DISC_RECEIPT_DEFAULT", receipts_path, raising=False)
    except Exception:
        pass
    try:
        from burndvd.cli import ripqueue
        monkeypatch.setattr(ripqueue, "DISC_RECEIPT_DEFAULT", receipts_path, raising=False)
    except Exception:
        pass
