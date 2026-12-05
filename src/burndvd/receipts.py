"""Durable JSONL physical-disc receipt ledger & duplicate-disc publication guard."""

from __future__ import annotations

import fcntl
import json
import os
import time
from pathlib import Path

from burndvd.config import DISC_RECEIPT_DEFAULT
from burndvd.models import QueueItem


def _recorded_files_deleted_on_mounted_storage(files: object) -> bool:
    """Return True only when every recorded file is gone AND its storage directory is mounted.

    Fails closed (returns False, preserving duplicate-rip protection) when:
      - `files` is empty or non-list
      - at least one recorded file still exists on disk
      - no recorded file's parent library directory exists (e.g. unmounted NAS or synthetic paths)
    """
    if not isinstance(files, list):
        return False
    paths = [Path(str(f)) for f in files if isinstance(f, str) and f.strip()]
    if not paths:
        return False
    any_parent_mounted = False
    for fp in paths:
        try:
            if fp.exists():
                return False
            parent = fp.parent
            if len(parent.parts) > 1 and parent.is_dir():
                any_parent_mounted = True
            elif (
                parent.name.lower().startswith("season ")
                and len(parent.parent.parts) > 1
                and parent.parent.is_dir()
            ):
                any_parent_mounted = True
        except OSError:
            return False
    return any_parent_mounted


def _surviving_or_recorded_files(files: object) -> list[str]:
    if not isinstance(files, list):
        return []
    recorded = [str(f).strip() for f in files if isinstance(f, str) and f.strip()]
    if not recorded:
        return []
    surviving: list[str] = []
    for raw in recorded:
        try:
            if Path(raw).exists():
                surviving.append(raw)
        except OSError:
            surviving.append(raw)
    return surviving if surviving else recorded


def disc_receipt_surviving_files(path: Path, fingerprint: str) -> tuple[bool, list[str]]:
    """Return `(is_seen, surviving_or_recorded_files)` for a live `published` receipt.

    If all files recorded by a published receipt were deleted while their destination
    storage directory is mounted, that stale receipt no longer blocks an intentional
    re-rip. When a live receipt blocks re-rip, returns `(True, files)` where `files`
    lists the surviving file path(s) on disk (or all recorded paths if storage is
    unmounted). Raises `RuntimeError` if the ledger is unreadable or malformed.
    """
    if not path.exists():
        return False, []
    try:
        with path.open(encoding="utf-8") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_SH)
            try:
                for line_number, line in enumerate(stream, start=1):
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise RuntimeError(
                            f"corrupt disc receipt ledger {path}: line {line_number}"
                        ) from exc
                    if (
                        isinstance(row, dict)
                        and row.get("fingerprint") == fingerprint
                        and row.get("status") == "published"
                    ):
                        if _recorded_files_deleted_on_mounted_storage(row.get("files")):
                            continue
                        return True, _surviving_or_recorded_files(row.get("files"))
            finally:
                try:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
    except OSError as exc:
        raise RuntimeError(f"cannot read disc receipt ledger: {path}") from exc
    return False, []


def disc_receipt_seen(path: Path, fingerprint: str) -> bool:
    """Return True if `fingerprint` already has a live `published` receipt in `path`."""
    seen, _ = disc_receipt_surviving_files(path, fingerprint)
    return seen


def append_disc_receipt(
    path: Path,
    item: QueueItem,
    disc_n: int,
    fingerprint: str,
    files: list[str],
) -> None:
    """Append and fsync a locked JSONL publication receipt for a verified disc."""
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "version": 1,
        "status": "published",
        "fingerprint": fingerprint,
        "title": item.title,
        "season": item.season,
        "disc": int(disc_n),
        "expected_physical_disc": item.expected_physical_disc,
        "episode_start": item.episode_start,
        "expected_disc_episodes": item.expected_disc_episodes,
        "expected_title_ids": list(item.expected_title_ids),
        "expected_episodes": item.expected_episodes,
        "files": list(files),
        "ts": time.time(),
    }
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "a", encoding="utf-8") as stream:
            fd = -1
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                stream.write(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


__all__ = [
    "DISC_RECEIPT_DEFAULT",
    "disc_receipt_seen",
    "disc_receipt_surviving_files",
    "append_disc_receipt",
]
