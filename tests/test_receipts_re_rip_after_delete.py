"""Regression tests for stale published-disc receipt unblocking after file deletion."""

from __future__ import annotations

from pathlib import Path

from burndvd.models import QueueItem
from burndvd.receipts import append_disc_receipt, disc_receipt_seen


def _item(title: str = "Andor", item_type: str = "movie") -> QueueItem:
    return QueueItem(
        title=title,
        type=item_type,
        discs=1,
        target_root="/tmp",
        format="BD",
        season=1 if item_type == "tv-season" else 0,
    )


def test_disc_receipt_seen_blocks_when_file_exists_and_allows_rerip_when_deleted(tmp_path: Path):
    ledger = tmp_path / "disc-receipts.jsonl"
    movies_dir = tmp_path / "Movies"
    movies_dir.mkdir()
    misfiled = movies_dir / "Andor Complete First Season.mkv"
    misfiled.write_bytes(b"fake-mkv")

    append_disc_receipt(ledger, _item("Andor Complete First Season"), 1, "24e3329bb79d35c1", [str(misfiled)])
    assert disc_receipt_seen(ledger, "24e3329bb79d35c1") is True

    # User deletes the misfiled movie while destination directory remains mounted -> allow clean re-rip
    misfiled.unlink()
    assert disc_receipt_seen(ledger, "24e3329bb79d35c1") is False


def test_disc_receipt_seen_fails_closed_when_storage_unmounted(tmp_path: Path):
    ledger = tmp_path / "disc-receipts.jsonl"
    unmounted = tmp_path / "unmounted-nas" / "Movies" / "Andor.mkv"
    append_disc_receipt(ledger, _item("Andor"), 1, "deadbeef12345678", [str(unmounted)])
    # Parent directory does not exist (simulating unmounted NAS) -> must fail closed and refuse re-rip
    assert disc_receipt_seen(ledger, "deadbeef12345678") is True


def test_disc_receipt_seen_allows_rerip_when_tv_season_folder_deleted(tmp_path: Path):
    ledger = tmp_path / "disc-receipts.jsonl"
    show_dir = tmp_path / "TV Shows" / "Andor"
    season_dir = show_dir / "Season 01"
    season_dir.mkdir(parents=True)
    ep1 = season_dir / "Andor - S01E01.mkv"
    ep1.write_bytes(b"ep1")

    append_disc_receipt(ledger, _item("Andor", "tv-season"), 1, "feedface87654321", [str(ep1)])
    assert disc_receipt_seen(ledger, "feedface87654321") is True

    ep1.unlink()
    season_dir.rmdir()
    assert disc_receipt_seen(ledger, "feedface87654321") is False
