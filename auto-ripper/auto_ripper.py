#!/usr/bin/env python3
"""Zero-Touch Optical Disc Auto-Ripper Daemon for burndvd.

Triggered by launchd WatchPaths on /Volumes (plus periodic fallback scan),
this daemon safely detects newly mounted physical optical video discs
(4K UHD / Blu-ray / DVD), debounces mount settling, guards against concurrent
launches with global + per-disc flock lockfiles, correlates disc volume labels
against an optional Google Sheets tracker (`Movie & TV Tracker`) via a cached
0600 catalog + alias table, skips duplicates already on NAS or actively
ripping, enforces a persistent 0600 bad-disc cooldown so defective discs never
infinite-loop, launches detached burndvd rips via DriveMonitor.start_rip(),
and logs completed rips to a 0600 ledger with non-destructive tracker sync.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from catalog_matcher import (  # noqa: E402
    DEFAULT_ALIASES_PATH,
    DEFAULT_CATALOG_PATH,
    DEFAULT_LEDGER_PATH,
    DEFAULT_MATCH_THRESHOLD,
    CatalogMatchResult,
    CatalogStore,
)
from drive_monitor import (  # noqa: E402
    DEFAULT_CACHE_DIR,
    DEFAULT_LOGS_DIR,
    DEFAULT_NAS_MEDIA_ROOT,
    DriveMonitor,
    RipperError,
    _default_run_cmd,
    _normalize_label,
    _slugify,
    extract_disc_number,
    parse_diskutil_info,
    parse_volume_guess,
    utc_now_iso,
)

HOME = Path(os.path.expanduser("~"))
DEFAULT_VOLUMES_DIR = Path("/Volumes")
DEFAULT_NAS_ROOT = DEFAULT_NAS_MEDIA_ROOT
DEFAULT_DATA_DIR = SCRIPT_DIR / "data"
DEFAULT_STATE_PATH = DEFAULT_DATA_DIR / "auto_ripper_state.json"
DEFAULT_GLOBAL_LOCK_PATH = DEFAULT_DATA_DIR / "auto_ripper.lock"
DEFAULT_LOCKS_DIR = DEFAULT_DATA_DIR / "locks"
DEFAULT_DEBOUNCE_SECONDS = 2.0
LEGACY_DEBOUNCE_SECONDS = 9.0
DEFAULT_MOUNT_SETTLE_POLL_SECONDS = 0.5
DEFAULT_MOUNT_SETTLE_MAX_SECONDS = 15.0
DEFAULT_COOLDOWN_HOURS = 24.0
UHD_MIN_DISC_BYTES = 51_000_000_000  # >50.05 GB BD-50 max -> physical BD-66/BD-100 4K UHD
STATE_VERSION = 2

NETWORK_FS_TYPES = {
    "smbfs",
    "afpfs",
    "nfs",
    "autofs",
    "cifs",
    "webdav",
    "ftp",
    "fusefs",
    "osxfuse",
    "macfuse",
}
NON_OPTICAL_LOCAL_FS_TYPES = {"apfs", "hfs", "msdos", "exfat", "ntfs", "devfs"}
OPTICAL_NON_VIDEO_ROOT_NAMES = {"CERTIFICATE", "AACS", "ANY!", "MAKEMKV", ".DS_STORE"}
MOUNT_LINE_RE = re.compile(r"^(.+?)\s+on\s+(/.*)\s+\(([^()]+)\)\s*$")

OPTICAL_STRUCTURE_DIRS = {"BDMV", "VIDEO_TS", "HVDVD_TS"}
OPTICAL_MEDIA_TOKENS = (
    "BD-ROM",
    "BD-R",
    "BD-RE",
    "DVD-ROM",
    "DVD-R",
    "DVD+R",
    "DVD-RW",
    "DVD+RW",
    "DVD-RAM",
    "HD DVD",
)
OPTICAL_FS_TOKENS = {"udf", "universal disk format", "cd9660", "iso 9660"}
VIDEO_EXTENSIONS = {".mkv", ".mp4", ".m4v", ".mov", ".ts", ".avi"}
IGNORED_NAS_DIRS = {"_partial", "_review", ".Spotlight-V100", ".Trashes", "@eaDir", "#recycle"}

VOLUME_SUFFIX_RE = re.compile(
    r"(?:[\s._-]+(?:UHD|4K|2160P|1080P|BD|BLURAY|BLU[\s-]?RAY|DVD|WW|NA|US|UK|EU|AU|JP|"
    r"UPK\d+|DISC[\s._-]?\d+|D\d+|BONUS|EXTRAS|REMUX|HDR\d*|DV|F\d+))+$",
    re.IGNORECASE,
)
YEAR_PAREN_RE = re.compile(r"\s*[\(\[](19\d{2}|20\d{2})[\)\]]\s*")
EPISODE_TAG_RE = re.compile(r"\bS(\d{1,2})E(\d{1,4})(?:\s*[-–]\s*E?(\d{1,4}))?\b", re.IGNORECASE)
NOTES_VOLUME_RE = re.compile(r"\(([^()]+)\)\s*$")


@dataclass
class OpticalVolumeInfo:
    mount_path: str
    volume_name: str
    is_optical: bool
    reason: str
    disk_id: Optional[str] = None
    device_node: Optional[str] = None
    fs_type: Optional[str] = None
    optical_media_type: Optional[str] = None
    optical_drive_type: Optional[str] = None
    protocol: Optional[str] = None
    virtual: Optional[bool] = None
    read_only: Optional[bool] = None
    structure_markers: list[str] = field(default_factory=list)
    disk_size_bytes: Optional[int] = None
    needs_settle: bool = False


@dataclass
class ScanDecision:
    target: str
    action: str  # launched | would_launch | skipped | error
    reason: str
    drive_num: Optional[int] = None
    disk_id: Optional[str] = None
    device: Optional[str] = None
    volume_name: Optional[str] = None
    normalized_title: Optional[str] = None
    media_type: Optional[str] = None
    disc_format: Optional[str] = None
    target_root: Optional[str] = None
    existing_path: Optional[str] = None
    pid: Optional[int] = None
    log_file: Optional[str] = None
    tracker_match: Optional[dict[str, Any]] = None
    extra: dict[str, Any] = field(default_factory=dict)


def _atomic_write_json_0600(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON with strict 0600 file permissions and 0700 parent dir."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    data = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _parse_diskutil_kv(text: str) -> dict[str, str]:
    kv: dict[str, str] = {}
    for line in (text or "").splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        key = k.strip().lower()
        val = v.strip()
        if key:
            kv[key] = val
    return kv


def parse_mount_table(text: str) -> dict[str, dict[str, Any]]:
    """Parse macOS `/sbin/mount` output into {mount_point: {device, fs_type, options}}."""
    mounts: dict[str, dict[str, Any]] = {}
    for line in (text or "").splitlines():
        m = MOUNT_LINE_RE.match(line.strip())
        if not m:
            continue
        device = m.group(1).strip()
        mount_point = m.group(2).strip()
        opts = [tok.strip().lower() for tok in m.group(3).split(",") if tok.strip()]
        fs_type = opts[0] if opts else ""
        mounts[mount_point] = {
            "device": device,
            "mount_point": mount_point,
            "fs_type": fs_type,
            "options": opts,
        }
    return mounts


def get_mount_table(
    *,
    run_cmd: Callable[[list[str], float], tuple[int, str, str]] = _default_run_cmd,
) -> dict[str, dict[str, Any]]:
    """Query active mount table via `/sbin/mount` (~4-5 ms, zero optical bus I/O)."""
    try:
        rc, out, _ = run_cmd(["/sbin/mount"], 3.0)
    except Exception:  # noqa: BLE001
        return {}
    if rc != 0 or not out:
        return {}
    return parse_mount_table(out)


def inspect_volume_optical(
    mount_path: Path,
    *,
    run_cmd: Callable[[list[str], float], tuple[int, str, str]] = _default_run_cmd,
    mount_table: Optional[dict[str, dict[str, Any]]] = None,
) -> OpticalVolumeInfo:
    """Strictly verify whether a /Volumes/<entry> mount is a physical optical video disc."""
    vol_name = mount_path.name
    mount_str = str(mount_path)

    if vol_name.startswith(".") or "timemachine" in vol_name.lower():
        return OpticalVolumeInfo(mount_str, vol_name, False, "ignored_system_or_timemachine")

    if mount_path.is_symlink():
        return OpticalVolumeInfo(mount_str, vol_name, False, "ignored_symlink")

    if not mount_path.is_dir():
        return OpticalVolumeInfo(mount_str, vol_name, False, "not_a_directory")

    mount_entry = mount_table.get(mount_str) if mount_table else None
    mount_fs = (mount_entry.get("fs_type") or "").strip().lower() if mount_entry else ""
    if mount_fs in NETWORK_FS_TYPES:
        return OpticalVolumeInfo(
            mount_str,
            vol_name,
            False,
            f"network_share:{mount_fs}",
            fs_type=mount_fs,
            needs_settle=False,
        )
    if mount_fs in NON_OPTICAL_LOCAL_FS_TYPES:
        return OpticalVolumeInfo(
            mount_str,
            vol_name,
            False,
            f"rejected_non_optical_fs:{mount_fs}",
            fs_type=mount_fs,
            needs_settle=False,
        )

    try:
        rc, out, _ = run_cmd(["diskutil", "info", mount_str], 5.0)
    except Exception as exc:  # noqa: BLE001
        return OpticalVolumeInfo(mount_str, vol_name, False, f"diskutil_error:{exc}", needs_settle=True)

    if rc != 0 or not out.strip():
        return OpticalVolumeInfo(
            mount_str,
            vol_name,
            False,
            "non_block_or_network_share",
            needs_settle=True,
        )

    kv = _parse_diskutil_kv(out)
    parsed = parse_diskutil_info(out)
    protocol = kv.get("protocol") or ""
    virtual_raw = kv.get("virtual", "").lower()
    is_virtual = virtual_raw == "yes"
    opt_media = kv.get("optical media type") or ""
    opt_drive = kv.get("optical drive type") or ""
    fs_bundle = (kv.get("type (bundle)") or kv.get("file system personality") or "").strip().lower()
    read_only = kv.get("volume read-only", "").lower().startswith("yes") or kv.get("media read-only", "").lower().startswith("yes")
    disk_id = parsed.get("disk_id") or kv.get("device identifier")
    device_node = kv.get("device node") or (f"/dev/{disk_id}" if disk_id else None)

    size_bytes: Optional[int] = None
    size_m = re.search(r"\((\d+)\s+Bytes\)", kv.get("disk size", ""))
    if size_m:
        size_bytes = int(size_m.group(1))

    if is_virtual or protocol.lower() == "disk image":
        return OpticalVolumeInfo(
            mount_str,
            vol_name,
            False,
            "rejected_disk_image_or_virtual",
            disk_id=disk_id,
            device_node=device_node,
            fs_type=fs_bundle or None,
            protocol=protocol or None,
            virtual=is_virtual,
            read_only=read_only,
            disk_size_bytes=size_bytes,
            needs_settle=False,
        )

    opt_media_upper = opt_media.upper()
    opt_drive_upper = opt_drive.upper()
    has_optical_hw = any(tok in opt_media_upper for tok in OPTICAL_MEDIA_TOKENS) or (
        bool(opt_drive_upper) and any(tok in opt_drive_upper for tok in ("BD-ROM", "DVD-ROM", "CD-ROM"))
    )
    if not has_optical_hw:
        return OpticalVolumeInfo(
            mount_str,
            vol_name,
            False,
            "rejected_non_optical_hardware",
            disk_id=disk_id,
            device_node=device_node,
            fs_type=fs_bundle or None,
            optical_media_type=opt_media or None,
            optical_drive_type=opt_drive or None,
            protocol=protocol or None,
            virtual=is_virtual,
            read_only=read_only,
            disk_size_bytes=size_bytes,
            needs_settle=False,
        )

    entries: list[Path] = []
    markers: list[str] = []
    try:
        entries = list(mount_path.iterdir())
        for entry in entries:
            if entry.is_dir() and entry.name.upper() in OPTICAL_STRUCTURE_DIRS:
                markers.append(entry.name.upper())
    except OSError as exc:
        return OpticalVolumeInfo(
            mount_str,
            vol_name,
            False,
            f"mount_unreadable:{exc}",
            disk_id=disk_id,
            device_node=device_node,
            fs_type=fs_bundle or None,
            optical_media_type=opt_media or None,
            optical_drive_type=opt_drive or None,
            protocol=protocol or None,
            virtual=is_virtual,
            read_only=read_only,
            disk_size_bytes=size_bytes,
            needs_settle=True,
        )

    if not markers:
        has_non_meta_entries = any(
            e.name.upper() not in OPTICAL_NON_VIDEO_ROOT_NAMES for e in entries
        )
        return OpticalVolumeInfo(
            mount_str,
            vol_name,
            False,
            "rejected_optical_no_video_structure",
            disk_id=disk_id,
            device_node=device_node,
            fs_type=fs_bundle or None,
            optical_media_type=opt_media or None,
            optical_drive_type=opt_drive or None,
            protocol=protocol or None,
            virtual=is_virtual,
            read_only=read_only,
            disk_size_bytes=size_bytes,
            needs_settle=not has_non_meta_entries,
        )

    is_optical_fs = fs_bundle in OPTICAL_FS_TOKENS or any(tok in fs_bundle for tok in ("udf", "iso", "cd9660"))
    if not is_optical_fs and not read_only:
        return OpticalVolumeInfo(
            mount_str,
            vol_name,
            False,
            "rejected_non_optical_filesystem",
            disk_id=disk_id,
            device_node=device_node,
            fs_type=fs_bundle or None,
            optical_media_type=opt_media or None,
            optical_drive_type=opt_drive or None,
            protocol=protocol or None,
            virtual=is_virtual,
            read_only=read_only,
            structure_markers=sorted(markers),
            disk_size_bytes=size_bytes,
            needs_settle=False,
        )

    return OpticalVolumeInfo(
        mount_str,
        vol_name,
        True,
        "optical_video_disc",
        disk_id=disk_id,
        device_node=device_node,
        fs_type=fs_bundle or None,
        optical_media_type=opt_media or None,
        optical_drive_type=opt_drive or None,
        protocol=protocol or None,
        virtual=is_virtual,
        read_only=read_only,
        structure_markers=sorted(markers),
        disk_size_bytes=size_bytes,
        needs_settle=size_bytes is None or size_bytes <= 0,
    )


def strip_volume_suffixes(volume_name: str) -> str:
    raw = (volume_name or "").strip()
    if not raw:
        return ""
    cleaned = VOLUME_SUFFIX_RE.sub("", raw).strip(" _-.")
    cleaned = re.sub(r"([A-Za-z])(\d)$", r"\1 \2", cleaned)
    cleaned = re.sub(r"([A-Za-z])(19\d{2}|20\d{2})$", r"\1 (\2)", cleaned)
    cleaned = re.sub(r"\bPART(II|III|IV)\b", r"PART \1", cleaned, flags=re.IGNORECASE)
    return cleaned or raw


def normalize_volume_metadata(
    volume_name: str,
    *,
    optical_media_type: Optional[str] = None,
    structure_markers: Optional[list[str]] = None,
    disk_size_bytes: Optional[int] = None,
    nas_root: Path = DEFAULT_NAS_ROOT,
    catalog_match: Optional[CatalogMatchResult] = None,
) -> dict[str, Any]:
    """Normalize an optical volume label into title, media_type, format, and NAS target_root."""
    raw = (volume_name or "").strip()
    disc_num = extract_disc_number(raw)
    raw_guess = parse_volume_guess(raw)
    prepped = strip_volume_suffixes(raw)
    guess = parse_volume_guess(prepped)
    # Prefer TV season/disc metadata parsed from raw label if suffix stripping removed it (e.g. S2D2, _D2)
    if raw_guess.get("media_type") == "tv-season" and guess.get("media_type") != "tv-season":
        guess = raw_guess
    if disc_num is None:
        disc_num = raw_guess.get("disc_num") or guess.get("disc_num")
    media_type = guess.get("media_type") or "movie"
    title = (guess.get("title") or "").strip() or prepped
    season = guess.get("season") if guess.get("season") is not None else raw_guess.get("season")

    # If tracker catalog matched with high confidence, prefer canonical Title (Year)
    if catalog_match is not None and catalog_match.matched and catalog_match.canonical_title:
        title = catalog_match.canonical_title
        if catalog_match.media_type in {"movie", "tv-season"}:
            media_type = catalog_match.media_type
    elif (
        catalog_match is not None
        and not catalog_match.matched
        and disc_num is not None
        and getattr(catalog_match, "candidates", None)
    ):
        top_cands = [c for c in catalog_match.candidates if isinstance(c, dict) and float(c.get("score") or 0) >= 0.80]
        if top_cands and all(c.get("tab") == "TV Shows" for c in top_cands):
            media_type = "tv-season"

    if media_type == "tv-season":
        m_cat_season = re.search(r"\s*\(\s*season\s+(\d{1,2})\s*\)\s*$", title, re.IGNORECASE)
        if m_cat_season:
            if season is None:
                season = int(m_cat_season.group(1))
            title = title[:m_cat_season.start()].strip()

    if media_type == "tv-season" and season is None:
        season = 1

    raw_upper = raw.upper()
    hw_upper = (optical_media_type or "").upper()
    markers_upper = {m.upper() for m in (structure_markers or [])}
    is_dvd = ("DVD" in hw_upper) or ("VIDEO_TS" in markers_upper)
    tracker_notes = ""
    if catalog_match is not None and catalog_match.matched:
        entry = getattr(catalog_match, "entry", None)
        if isinstance(entry, dict):
            tracker_notes = str(entry.get("notes") or "")
        elif entry is not None:
            tracker_notes = str(getattr(entry, "notes", "") or "")
    has_label_4k = bool(re.search(r"(?:^|[_\s.-])(UHD|4K|2160P)(?:$|[_\s.-])", raw_upper))
    has_size_4k = (not is_dvd) and (disk_size_bytes is not None) and (disk_size_bytes >= UHD_MIN_DISC_BYTES)
    has_tracker_4k = (not is_dvd) and bool(re.search(r"\b(4K|UHD|2160P)\b", tracker_notes, re.IGNORECASE))
    if has_label_4k or has_size_4k or has_tracker_4k:
        disc_format = "4K"
    elif is_dvd:
        disc_format = "DVD"
    elif "BD" in hw_upper or "BDMV" in markers_upper:
        disc_format = "BD"
    else:
        disc_format = "BD"

    if media_type == "tv-season":
        subdir = "TV Shows 4K" if disc_format == "4K" else "TV Shows"
        target_root = str(nas_root / subdir / title)
    else:
        subdir = "Movies 4K" if disc_format == "4K" else "Movies"
        target_root = str(nas_root / subdir)

    explicit_ep_range = bool(
        guess.get("episode_start") is not None and guess.get("episode_end") is not None
    )
    return {
        "raw_volume": raw,
        "title": title,
        "media_type": media_type,
        "season": season,
        "disc_num": disc_num,
        "episode_start": guess.get("episode_start"),
        "episode_end": guess.get("episode_end"),
        "explicit_episode_range": explicit_ep_range,
        "confidence": guess.get("confidence") or "medium",
        "disc_format": disc_format,
        "target_root": target_root,
    }


def title_match_keys(text: str) -> set[str]:
    """Produce normalized comparison keys for NAS duplicate matching."""
    if not text:
        return set()
    s = text.strip()
    lower = s.lower()
    for ext in VIDEO_EXTENSIONS:
        if lower.endswith(ext):
            s = s[: -len(ext)]
            break
    s = YEAR_PAREN_RE.sub(" ", s)
    s = VOLUME_SUFFIX_RE.sub("", s)
    s = s.replace("&", " and ")
    s = re.sub(r"[._-]+", " ", s)
    s = re.sub(r"[^a-zA-Z0-9\s]", "", s).strip().lower()
    s = re.sub(r"\s+", " ", s)
    if not s:
        return set()

    variants = {s}
    roman_map = {
        "part ii": "part 2",
        "part iii": "part 3",
        "part iv": "part 4",
        "part 2": "part ii",
        "part 3": "part iii",
        "part 4": "part iv",
        "part two": "part 2",
        "part three": "part 3",
    }
    for src, dst in roman_map.items():
        if src in s:
            variants.add(s.replace(src, dst))

    for v in list(variants):
        if v.startswith("the ") and len(v) > 6:
            variants.add(v[4:].strip())

    keys = {re.sub(r"\s+", "", v) for v in variants if v.strip()}
    return {k for k in keys if k}


def _dir_has_video_file(path: Path) -> Optional[Path]:
    try:
        for entry in path.iterdir():
            if entry.name.startswith(".") or entry.name in IGNORED_NAS_DIRS:
                continue
            if entry.is_file() and entry.suffix.lower() in VIDEO_EXTENSIONS:
                try:
                    if entry.stat().st_size > 0:
                        return entry
                except OSError:
                    continue
            elif entry.is_dir():
                try:
                    for sub in entry.iterdir():
                        if sub.is_file() and sub.suffix.lower() in VIDEO_EXTENSIONS and sub.stat().st_size > 0:
                            return sub
                except OSError:
                    continue
    except OSError:
        return None
    return None


def _collect_tv_episodes(show_dir: Path, season: Optional[int]) -> set[tuple[int, int]]:
    episodes: set[tuple[int, int]] = set()
    search_dirs: list[Path] = [show_dir]
    try:
        for entry in show_dir.iterdir():
            if entry.is_dir() and not entry.name.startswith(".") and entry.name not in IGNORED_NAS_DIRS:
                search_dirs.append(entry)
    except OSError:
        return episodes

    for d in search_dirs:
        try:
            for item in d.iterdir():
                if not item.is_file() or item.suffix.lower() not in VIDEO_EXTENSIONS:
                    continue
                try:
                    if item.stat().st_size <= 0:
                        continue
                except OSError:
                    continue
                m = EPISODE_TAG_RE.search(item.name)
                if not m:
                    continue
                s_num = int(m.group(1))
                e_start = int(m.group(2))
                e_end = int(m.group(3)) if m.group(3) else e_start
                if season is not None and s_num != season:
                    continue
                for ep in range(e_start, min(e_end, e_start + 30) + 1):
                    episodes.add((s_num, ep))
        except OSError:
            continue
    return episodes


def check_nas_duplicate(
    meta: dict[str, Any],
    *,
    nas_root: Path = DEFAULT_NAS_ROOT,
    completed_volumes: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """Check if the disc title already exists on NAS (Movies 4K, Movies, TV Shows, TV Shows 4K)."""
    title = (meta.get("title") or "").strip()
    media_type = (meta.get("media_type") or "movie").strip().lower()
    raw_vol = (meta.get("raw_volume") or "").strip()
    target_keys = title_match_keys(title)
    if not target_keys:
        return None

    if media_type == "movie":
        disc_num_val = meta.get("disc_num")
        if disc_num_val is not None and int(disc_num_val) >= 2:
            return None
        for lib_name in ("Movies 4K", "Movies"):
            lib_dir = nas_root / lib_name
            if not lib_dir.is_dir():
                continue
            try:
                for entry in lib_dir.iterdir():
                    if entry.name.startswith(".") or entry.name in IGNORED_NAS_DIRS:
                        continue
                    if entry.is_file():
                        if entry.suffix.lower() not in VIDEO_EXTENSIONS:
                            continue
                        try:
                            if entry.stat().st_size <= 0:
                                continue
                        except OSError:
                            continue
                        if target_keys & title_match_keys(entry.name):
                            return {
                                "matched": True,
                                "library": lib_name,
                                "existing_path": str(entry),
                                "reason": f"already_on_nas:{lib_name}/{entry.name}",
                            }
                    elif entry.is_dir():
                        if target_keys & title_match_keys(entry.name):
                            vid = _dir_has_video_file(entry)
                            if vid is not None:
                                return {
                                    "matched": True,
                                    "library": lib_name,
                                    "existing_path": str(vid),
                                    "reason": f"already_on_nas:{lib_name}/{entry.name}",
                                }
            except OSError:
                continue
        return None

    season = meta.get("season")
    ep_start = meta.get("episode_start")
    ep_end = meta.get("episode_end")

    vol_key = _normalize_label(raw_vol)
    if vol_key and completed_volumes and vol_key in completed_volumes:
        rec = completed_volumes[vol_key]
        rec_root = str(rec.get("target_root") or "")
        rec_root_l = rec_root.lower().rstrip("/")
        rec_was_movie = rec_root_l.endswith("/movies") or rec_root_l.endswith("/movies 4k")
        nas_tv_verified = False
        if not rec_was_movie:
            actual_eps: set[tuple[int, int]] = set()
            if season is not None:
                for lib_name in ("TV Shows 4K", "TV Shows"):
                    lib_dir = nas_root / lib_name
                    if not lib_dir.is_dir():
                        continue
                    try:
                        for entry in lib_dir.iterdir():
                            if entry.is_dir() and not entry.name.startswith(".") and (target_keys & title_match_keys(entry.name)):
                                actual_eps |= _collect_tv_episodes(entry, int(season))
                    except OSError:
                        continue
            if season is not None and ep_start is not None and ep_end is not None and ep_end >= ep_start:
                wanted_rec = {(int(season), ep) for ep in range(int(ep_start), int(ep_end) + 1)}
                nas_tv_verified = wanted_rec.issubset(actual_eps)
            else:
                min_eps = int(meta.get("expected_disc_episodes") or rec.get("expected_disc_episodes") or 2)
                nas_tv_verified = len(actual_eps) >= max(1, min_eps)
        if nas_tv_verified:
            return {
                "matched": True,
                "library": "completed_history",
                "existing_path": rec_root,
                "reason": f"volume_already_ripped:{raw_vol}",
            }

    if season is not None and ep_start is not None and ep_end is not None and ep_end >= ep_start:
        wanted = {(int(season), ep) for ep in range(int(ep_start), int(ep_end) + 1)}
        for lib_name in ("TV Shows 4K", "TV Shows"):
            lib_dir = nas_root / lib_name
            if not lib_dir.is_dir():
                continue
            try:
                for entry in lib_dir.iterdir():
                    if not entry.is_dir() or entry.name.startswith(".") or entry.name in IGNORED_NAS_DIRS:
                        continue
                    if target_keys & title_match_keys(entry.name):
                        existing_eps = _collect_tv_episodes(entry, int(season))
                        if wanted.issubset(existing_eps):
                            return {
                                "matched": True,
                                "library": lib_name,
                                "existing_path": str(entry),
                                "reason": (
                                    f"already_on_nas:{lib_name}/{entry.name} "
                                    f"(S{int(season):02d}E{int(ep_start):02d}-E{int(ep_end):02d})"
                                ),
                            }
            except OSError:
                continue
    return None


def _default_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "enabled": True,
        "debounce_seconds": DEFAULT_DEBOUNCE_SECONDS,
        "cooldown_hours": DEFAULT_COOLDOWN_HOURS,
        "bad_discs": {},
        "cleared_cooldowns": {},
        "completed_volumes": {},
        "unmatched_volumes": {},
        "launched_jobs": [],
        "last_scan_iso": None,
        "history": [],
    }


def _pid_alive(pid: Optional[int]) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _extract_volume_from_state_doc(doc: dict[str, Any], state_path: Path) -> Optional[str]:
    queue = doc.get("queue") or []
    if queue and isinstance(queue[0], dict):
        notes = str(queue[0].get("notes") or "")
        m = NOTES_VOLUME_RE.search(notes)
        if m:
            return m.group(1).strip()
    m = re.match(r"^state-(.+?)-\d{8}T\d{6}-[0-9a-f]+\.json$", state_path.name)
    if m:
        return m.group(1)
    return None


class AutoRipper:
    """Zero-touch optical disc auto-ripper coordinator with tracker reference matching."""

    def __init__(
        self,
        *,
        volumes_dir: Path = DEFAULT_VOLUMES_DIR,
        nas_root: Path = DEFAULT_NAS_ROOT,
        cache_dir: Path = DEFAULT_CACHE_DIR,
        logs_dir: Path = DEFAULT_LOGS_DIR,
        state_path: Path = DEFAULT_STATE_PATH,
        global_lock_path: Optional[Path] = None,
        locks_dir: Optional[Path] = None,
        monitor: Optional[DriveMonitor] = None,
        catalog_store: Optional[CatalogStore] = None,
        run_cmd: Callable[[list[str], float], tuple[int, str, str]] = _default_run_cmd,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], float] = time.time,
        auto_sync_sheet_on_complete: bool = True,
        settle_poll_seconds: float = DEFAULT_MOUNT_SETTLE_POLL_SECONDS,
        settle_max_seconds: float = DEFAULT_MOUNT_SETTLE_MAX_SECONDS,
    ) -> None:
        self.volumes_dir = Path(volumes_dir)
        self.nas_root = Path(nas_root)
        self.cache_dir = Path(cache_dir)
        self.logs_dir = Path(logs_dir)
        self.state_path = Path(state_path)
        self.global_lock_path = Path(global_lock_path) if global_lock_path is not None else (self.state_path.parent / DEFAULT_GLOBAL_LOCK_PATH.name)
        self.locks_dir = Path(locks_dir) if locks_dir is not None else (self.state_path.parent / DEFAULT_LOCKS_DIR.name)
        self.run_cmd = run_cmd
        self.sleep_fn = sleep_fn
        self.now_fn = now_fn
        self.auto_sync_sheet_on_complete = auto_sync_sheet_on_complete
        self.settle_poll_seconds = max(0.05, float(settle_poll_seconds))
        self.settle_max_seconds = max(0.0, float(settle_max_seconds))
        self.monitor = monitor if monitor is not None else DriveMonitor(
            nas_root=self.nas_root,
            cache_dir=self.cache_dir,
            logs_dir=self.logs_dir,
            cmd_runner=self.run_cmd,
        )
        self.catalog = catalog_store if catalog_store is not None else CatalogStore(
            catalog_path=self.state_path.parent / DEFAULT_CATALOG_PATH.name,
            aliases_path=self.state_path.parent / DEFAULT_ALIASES_PATH.name,
            ledger_path=self.state_path.parent / DEFAULT_LEDGER_PATH.name,
            now_fn=self.now_fn,
        )

    @contextlib.contextmanager
    def _flock(self, lock_path: Path, *, blocking: bool = False) -> Iterator[bool]:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(lock_path.parent, 0o700)
        except OSError:
            pass
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        acquired = False
        try:
            flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                fcntl.flock(fd, flags)
                acquired = True
            except BlockingIOError:
                acquired = False
            yield acquired
        finally:
            if acquired:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(fd)

    def load_state(self) -> dict[str, Any]:
        state = _default_state()
        if self.state_path.is_file():
            try:
                loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    state.update(loaded)
            except (OSError, json.JSONDecodeError):
                pass
        if int(state.get("version") or 1) < STATE_VERSION:
            if float(state.get("debounce_seconds") or 0.0) == LEGACY_DEBOUNCE_SECONDS:
                state["debounce_seconds"] = DEFAULT_DEBOUNCE_SECONDS
            state["version"] = STATE_VERSION
        state.setdefault("bad_discs", {})
        state.setdefault("cleared_cooldowns", {})
        state.setdefault("completed_volumes", {})
        state.setdefault("unmatched_volumes", {})
        state.setdefault("launched_jobs", [])
        state.setdefault("history", [])
        return state

    def save_state(self, state: dict[str, Any]) -> None:
        state["history"] = (state.get("history") or [])[-50:]
        state["launched_jobs"] = (state.get("launched_jobs") or [])[-50:]
        _atomic_write_json_0600(self.state_path, state)

    def set_enabled(self, enabled: bool) -> dict[str, Any]:
        with self._flock(self.global_lock_path, blocking=True):
            state = self.load_state()
            state["enabled"] = bool(enabled)
            self.save_state(state)
            return state

    def clear_cooldown(self, volume_name: str) -> dict[str, Any]:
        key = _normalize_label(volume_name)
        with self._flock(self.global_lock_path, blocking=True):
            state = self.load_state()
            removed = state.get("bad_discs", {}).pop(key, None)
            state.setdefault("cleared_cooldowns", {})[key] = self.now_fn()
            self.save_state(state)
            return {"ok": True, "key": key, "removed": removed is not None}

    def reconcile_outcomes(self, state: dict[str, Any], *, persist: bool = True) -> None:
        """Inspect finished auto-ripper jobs and recent external burndvd state files."""
        now = self.now_fn()
        cooldown_s = float(state.get("cooldown_hours", DEFAULT_COOLDOWN_HOURS)) * 3600.0
        bad_discs: dict[str, Any] = state.setdefault("bad_discs", {})
        cleared: dict[str, float] = state.setdefault("cleared_cooldowns", {})
        completed_vols: dict[str, Any] = state.setdefault("completed_volumes", {})
        newly_completed_matched = False

        for key in list(bad_discs.keys()):
            rec = bad_discs.get(key) or {}
            if float(rec.get("cooldown_until_ts") or 0) <= now:
                bad_discs.pop(key, None)

        for job in state.get("launched_jobs") or []:
            if job.get("outcome") not in (None, "running"):
                continue
            pid = job.get("pid")
            st_file = Path(job["state_file"]) if job.get("state_file") else None
            exit_file = Path(f"{st_file}.exit") if st_file else None
            if _pid_alive(pid) and not (exit_file and exit_file.is_file()):
                continue
            if not st_file or not st_file.is_file():
                continue

            outcome, reason, finished_ts, st_doc = self._classify_burndvd_state(st_file, exit_file)
            if outcome is None:
                continue
            job["outcome"] = outcome
            job["outcome_reason"] = reason
            job["finished_at_ts"] = finished_ts

            vol_name = job.get("volume_name") or ""
            vol_key = _normalize_label(vol_name)
            if outcome == "completed" and vol_key:
                completed_vols[vol_key] = {
                    "volume_name": vol_name,
                    "title": job.get("title"),
                    "target_root": job.get("target_root"),
                    "completed_at_ts": finished_ts,
                }
                bad_discs.pop(vol_key, None)
                if persist:
                    output_path = ""
                    size_gb: Optional[float] = None
                    comp_list = st_doc.get("completed") or []
                    if comp_list and isinstance(comp_list[0], dict):
                        files = comp_list[0].get("files") or []
                        if files:
                            output_path = str(files[0])
                            try:
                                size_gb = Path(output_path).stat().st_size / (1024.0 ** 3)
                            except OSError:
                                size_gb = None
                    completed_iso = dt.datetime.fromtimestamp(finished_ts, tz=dt.timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    )
                    self.catalog.record_completed_rip(
                        entry_id=st_file.name,
                        volume_name=vol_name,
                        matched_title=str(job.get("tracker_title") or job.get("title") or vol_name),
                        canonical_title=str(job.get("title") or vol_name),
                        year=str(job.get("tracker_year") or ""),
                        media_type=str(job.get("media_type") or "movie"),
                        tracker_tab=job.get("tracker_tab"),
                        tracker_row=job.get("tracker_row"),
                        match_confidence=float(job.get("match_confidence") or 0.0),
                        disc_format=str(job.get("disc_format") or "BD"),
                        output_path=output_path,
                        size_gb=size_gb,
                        completed_at_iso=completed_iso,
                    )
                    if job.get("tracker_tab") and job.get("tracker_row"):
                        newly_completed_matched = True
            elif outcome == "failed" and vol_key:
                self._record_bad_disc(
                    bad_discs,
                    cleared,
                    vol_key=vol_key,
                    volume_name=vol_name,
                    reason=reason,
                    failed_ts=finished_ts,
                    cooldown_s=cooldown_s,
                    state_file=str(st_file),
                )

        if self.cache_dir.is_dir():
            for st_file in sorted(self.cache_dir.glob("state-*.json")):
                exit_file = Path(f"{st_file}.exit")
                if not exit_file.is_file():
                    continue
                try:
                    mtime = exit_file.stat().st_mtime
                except OSError:
                    continue
                if (now - mtime) > cooldown_s:
                    continue
                outcome, reason, finished_ts, doc = self._classify_burndvd_state(st_file, exit_file)
                if outcome != "failed":
                    continue
                vol_name = _extract_volume_from_state_doc(doc, st_file)
                if not vol_name:
                    continue
                vol_key = _normalize_label(vol_name)
                if vol_key:
                    self._record_bad_disc(
                        bad_discs,
                        cleared,
                        vol_key=vol_key,
                        volume_name=vol_name,
                        reason=reason,
                        failed_ts=finished_ts,
                        cooldown_s=cooldown_s,
                        state_file=str(st_file),
                    )

        if persist:
            self.save_state(state)
            if newly_completed_matched and self.auto_sync_sheet_on_complete:
                try:
                    self.catalog.sync_sheet(dry_run=False)
                except Exception:  # noqa: BLE001
                    pass

    def _classify_burndvd_state(
        self, state_file: Path, exit_file: Optional[Path]
    ) -> tuple[Optional[str], str, float, dict[str, Any]]:
        try:
            doc = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None, "unreadable_state", self.now_fn(), {}

        exit_doc: dict[str, Any] = {}
        finished_ts = self.now_fn()
        if exit_file and exit_file.is_file():
            try:
                finished_ts = exit_file.stat().st_mtime
                exit_doc = json.loads(exit_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass
        else:
            return None, "still_running", finished_ts, doc

        completed = doc.get("completed") or []
        failed_finalize = doc.get("failed_finalize") or []
        retry_counts = doc.get("failure_retry_counts") or {}
        exit_code = exit_doc.get("exit_code", 0)
        exit_reason = str(exit_doc.get("reason") or "")

        if completed and not failed_finalize and exit_code == 0:
            return "completed", "completed", finished_ts, doc
        if failed_finalize:
            return "failed", "failed_finalize", finished_ts, doc
        if exit_code != 0:
            return "failed", f"exit_code_{exit_code}:{exit_reason}", finished_ts, doc
        if not completed and retry_counts:
            return "failed", "rip_failed_with_retries", finished_ts, doc
        if not completed:
            return "failed", f"exited_without_completion:{exit_reason or 'unknown'}", finished_ts, doc
        return "completed", "completed", finished_ts, doc

    def _record_bad_disc(
        self,
        bad_discs: dict[str, Any],
        cleared: dict[str, float],
        *,
        vol_key: str,
        volume_name: str,
        reason: str,
        failed_ts: float,
        cooldown_s: float,
        state_file: str,
    ) -> None:
        now = self.now_fn()
        if float(cleared.get(vol_key) or 0) >= failed_ts:
            return
        until_ts = failed_ts + cooldown_s
        if until_ts <= now:
            return
        prev = bad_discs.get(vol_key) or {}
        prev_sources = set(prev.get("state_files") or [])
        fail_count = int(prev.get("fail_count") or 0)
        if state_file not in prev_sources:
            fail_count += 1
            prev_sources.add(state_file)
        best_until = max(float(prev.get("cooldown_until_ts") or 0), until_ts)
        bad_discs[vol_key] = {
            "volume_name": volume_name,
            "reason": reason,
            "failed_at_ts": max(float(prev.get("failed_at_ts") or 0), failed_ts),
            "cooldown_until_ts": best_until,
            "cooldown_until_iso": dt.datetime.fromtimestamp(best_until, tz=dt.timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "fail_count": fail_count,
            "state_files": sorted(prev_sources)[-10:],
        }

    def _find_active_rip_conflict(
        self,
        *,
        drive: Optional[dict[str, Any]],
        volume_name: str,
        normalized_title: str,
        media_type: str,
        snap: dict[str, Any],
    ) -> Optional[str]:
        vol_norm = _normalize_label(volume_name)
        title_keys = title_match_keys(normalized_title)
        drive_dev = (drive.get("device") or "").strip() if drive else ""
        drive_disk = (drive.get("disk_id") or "").strip() if drive else ""

        if drive is not None:
            active = drive.get("active_rip")
            if active is not None:
                prog = active.get("progress") or {}
                stage = prog.get("stage") or active.get("stage")
                if not drive.get("optical_free", False):
                    return f"drive_actively_ripping:pid={active.get('pid')} stage={stage}"
                prev_vol = _normalize_label(active.get("expected_volume") or "")
                if prev_vol and vol_norm and prev_vol == vol_norm:
                    return f"same_disc_finalizing:pid={active.get('pid')}"

        all_active: list[dict[str, Any]] = list(snap.get("active_rips") or [])
        for d in snap.get("drives") or []:
            ar = d.get("active_rip")
            if ar and ar not in all_active:
                all_active.append(ar)

        for rip in all_active:
            rip_pid = rip.get("pid")
            prog = rip.get("progress") or {}
            qmeta = rip.get("queue_meta") or {}
            rip_vol = _normalize_label(rip.get("expected_volume") or "")
            rip_label = _normalize_label(prog.get("disc_label") or rip.get("disc_label") or "")
            rip_dev = str(rip.get("makemkv_device") or rip.get("effective_device") or rip.get("device") or "").strip()
            rip_disk = str(rip.get("disk_id") or "").strip()
            is_released = bool(rip.get("drive_released") or rip.get("optical_free"))

            if drive_dev and rip_dev and rip_dev == drive_dev and not is_released:
                return f"active_rip_on_device:{rip_dev} pid={rip_pid}"
            if drive_disk and rip_disk and rip_disk == drive_disk and not is_released:
                return f"active_rip_on_disk:{rip_disk} pid={rip_pid}"
            if vol_norm and (rip_vol == vol_norm or rip_label == vol_norm):
                return f"active_rip_same_volume:{volume_name} pid={rip_pid}"
            if media_type == "movie" and title_keys:
                rip_title = str(qmeta.get("title") or rip.get("queue_title") or prog.get("disc_label") or rip.get("disc_label") or "")
                if rip_title and (title_keys & title_match_keys(rip_title)):
                    return f"active_rip_same_title:{rip_title} pid={rip_pid}"

        if drive_dev:
            try:
                if drive_dev in self.monitor._locked_disc_slots():
                    return f"disc_slot_flock_busy:{drive_dev}"
            except Exception:  # noqa: BLE001
                pass

        return None

    def _read_active_tv_slot_reservations(
        self, *, title: str, season: int
    ) -> list[dict[str, Any]]:
        """Read live burndvd TV slot reservations matching (title, season)."""
        target_keys = title_match_keys(title)
        if not target_keys or season <= 0:
            return []
        slots_dir = getattr(self.monitor, "cache_dir", None)
        if not slots_dir:
            return []
        sdir = Path(slots_dir) / "active-tv-slots"
        if not sdir.is_dir():
            return []
        found: list[dict[str, Any]] = []
        try:
            for entry in sdir.glob("pid-*.json"):
                try:
                    doc = json.loads(entry.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(doc, dict):
                    continue
                pid = doc.get("pid")
                if not _pid_alive(pid):
                    continue
                try:
                    r_season = int(doc.get("season") or 0)
                    r_start = int(doc.get("episode_start") or 0)
                    r_count = int(doc.get("episode_count") or 0)
                except (TypeError, ValueError):
                    continue
                if r_season != int(season) or r_start <= 0 or r_count <= 0:
                    continue
                r_title = str(doc.get("title") or "")
                if not (target_keys & title_match_keys(r_title)):
                    continue
                found.append(
                    {
                        "pid": int(pid),
                        "episode_start": r_start,
                        "episode_count": r_count,
                        "episode_end": r_start + r_count - 1,
                    }
                )
        except OSError:
            pass
        return found

    def _collect_existing_season_episodes(self, *, title: str, season: int) -> set[int]:
        """Collect published episode numbers on NAS for (title, season)."""
        target_keys = title_match_keys(title)
        if not target_keys or season <= 0:
            return set()
        eps: set[int] = set()
        for lib_name in ("TV Shows 4K", "TV Shows"):
            lib_dir = self.nas_root / lib_name
            if not lib_dir.is_dir():
                continue
            try:
                for entry in lib_dir.iterdir():
                    if not entry.is_dir() or entry.name.startswith(".") or entry.name in IGNORED_NAS_DIRS:
                        continue
                    if target_keys & title_match_keys(entry.name):
                        for s_num, ep_num in _collect_tv_episodes(entry, int(season)):
                            if s_num == int(season):
                                eps.add(ep_num)
            except OSError:
                continue
        return eps

    def _resolve_tv_disc_episode_start(
        self,
        *,
        title: str,
        season: int,
        disc_num: Optional[int],
        explicit_ep_start: Optional[int],
        explicit_episode_range: bool,
        snap: dict[str, Any],
        launched_tv_plans: list[dict[str, Any]],
        preview: Optional[dict[str, Any]] = None,
        default_per_disc: int = 6,
    ) -> int:
        """Compute a non-overlapping TV episode_start across NAS, active rips, and dual-drive launches."""
        if explicit_episode_range and explicit_ep_start and int(explicit_ep_start) >= 1:
            return int(explicit_ep_start)

        target_keys = title_match_keys(title)
        existing_eps = self._collect_existing_season_episodes(title=title, season=int(season))
        reservations = self._read_active_tv_slot_reservations(title=title, season=int(season))

        active_for_season: list[dict[str, Any]] = []
        all_active: list[dict[str, Any]] = list(snap.get("active_rips") or [])
        for d in snap.get("drives") or []:
            ar = d.get("active_rip")
            if ar and ar not in all_active:
                all_active.append(ar)
        for rip in all_active:
            qmeta = rip.get("queue_meta") or {}
            prog = rip.get("progress") or {}
            r_title = str(qmeta.get("title") or rip.get("queue_title") or "")
            if not r_title or not (target_keys & title_match_keys(r_title)):
                continue
            try:
                r_season = int(qmeta.get("season") or 0)
            except (TypeError, ValueError):
                r_season = 0
            if r_season != int(season):
                continue
            r_vol = str(rip.get("expected_volume") or prog.get("disc_label") or rip.get("disc_label") or "")
            r_disc = extract_disc_number(r_vol)
            try:
                r_ep_start = int(qmeta.get("episode_start") or 0)
            except (TypeError, ValueError):
                r_ep_start = 0
            active_for_season.append(
                {
                    "pid": rip.get("pid"),
                    "disc_num": r_disc,
                    "episode_start": r_ep_start,
                }
            )

        launched_for_season = [
            p
            for p in launched_tv_plans
            if p.get("season") == int(season) and (target_keys & (p.get("title_keys") or set()))
        ]

        res_ends = [int(r["episode_end"]) for r in reservations if int(r.get("episode_end", 0)) > 0]
        res_counts = [int(r["episode_count"]) for r in reservations if int(r.get("episode_count", 0)) > 0]
        launched_ends = [
            int(p["estimated_end"]) for p in launched_for_season if int(p.get("estimated_end", 0)) > 0
        ]

        max_existing = max(existing_eps, default=0)
        max_res_end = max(res_ends, default=0)
        max_launched_end = max(launched_ends, default=0)
        known_floor = max(max_existing, max_res_end, max_launched_end)

        est_per_disc = res_counts[0] if res_counts else max(1, int(default_per_disc))
        if not res_counts and max_existing > 0 and disc_num == 2 and not active_for_season and not launched_for_season:
            est_per_disc = max_existing

        if disc_num is None or int(disc_num) <= 1:
            if disc_num == 1 and 1 not in existing_eps and not any(
                int(r.get("episode_start", 0)) <= 1 <= int(r.get("episode_end", 0)) for r in reservations
            ) and not any(int(p.get("episode_start", 0)) == 1 for p in launched_for_season):
                return 1
            prev_ep = int(preview["episode_start"]) if preview and preview.get("episode_start") else None
            if prev_ep and prev_ep >= 1:
                if not any(
                    int(r.get("episode_start", 0)) <= prev_ep <= int(r.get("episode_end", 0))
                    for r in reservations
                ) and not any(
                    int(p.get("episode_start", 0)) <= prev_ep <= int(p.get("estimated_end", 0))
                    for p in launched_for_season
                ):
                    return prev_ep
            return known_floor + 1 if known_floor > 0 else (int(explicit_ep_start) if explicit_ep_start else 1)

        dn = int(disc_num)
        earlier_active = any(
            (a.get("disc_num") is not None and int(a["disc_num"]) < dn)
            or (a.get("disc_num") is None and 0 < int(a.get("episode_start") or 0))
            for a in active_for_season
        ) or any(
            (p.get("disc_num") is not None and int(p["disc_num"]) < dn)
            for p in launched_for_season
        )

        # Case 1: Earlier disc(s) already on NAS and no earlier disc is currently ripping/launching
        if max_existing > 0 and not earlier_active and not res_ends and not launched_ends:
            return max_existing + 1

        # Case 2: Earlier disc(s) reserved or launched in-flight (or nothing on NAS yet)
        est_start = (dn - 1) * est_per_disc + 1
        if known_floor > 0:
            if dn == 2:
                return known_floor + 1
            return max(known_floor + 1, est_start)
        return est_start

    def _match_volume_to_drive(
        self, opt: OpticalVolumeInfo, drives: list[dict[str, Any]]
    ) -> Optional[dict[str, Any]]:
        vol_norm = _normalize_label(opt.volume_name)
        for d in drives:
            if opt.disk_id and d.get("disk_id") and d["disk_id"] == opt.disk_id:
                return d
        for d in drives:
            if vol_norm and _normalize_label(d.get("volume_name") or "") == vol_norm:
                return d
        return None

    def scan_once(
        self,
        *,
        dry_run: bool = False,
        debounce_seconds: Optional[float] = None,
    ) -> dict[str, Any]:
        """Run a single flock-serialized scan of /Volumes + optical drives."""
        with self._flock(self.global_lock_path, blocking=False) as got_global:
            if not got_global:
                return {
                    "ok": True,
                    "dry_run": dry_run,
                    "skipped_reason": "global_lock_busy",
                    "as_of": utc_now_iso(),
                    "decisions": [],
                }

            state = self.load_state()
            self.reconcile_outcomes(state, persist=not dry_run)
            enabled = bool(state.get("enabled", True))
            effective_debounce = (
                0.0
                if dry_run
                else float(
                    debounce_seconds
                    if debounce_seconds is not None
                    else state.get("debounce_seconds", DEFAULT_DEBOUNCE_SECONDS)
                )
            )

            decisions: list[ScanDecision] = []
            optical_candidates: list[OpticalVolumeInfo] = []
            unsettled_entries: dict[Path, OpticalVolumeInfo] = {}
            known_paths: set[Path] = set()

            mount_table = get_mount_table(run_cmd=self.run_cmd)

            if self.volumes_dir.is_dir():
                for entry in sorted(self.volumes_dir.iterdir(), key=lambda p: p.name.lower()):
                    known_paths.add(entry)
                    info = inspect_volume_optical(entry, run_cmd=self.run_cmd, mount_table=mount_table)
                    if info.needs_settle and enabled and not dry_run and self.settle_max_seconds > 0:
                        unsettled_entries[entry] = info
                    elif info.is_optical:
                        optical_candidates.append(info)
                    else:
                        decisions.append(
                            ScanDecision(
                                target=info.mount_path,
                                action="skipped",
                                reason=info.reason,
                                disk_id=info.disk_id,
                                volume_name=info.volume_name,
                            )
                        )

            # Rapid settling poll for WatchPaths half-mounted volumes (never polls known SMB/network/APFS/HFS mounts)
            if unsettled_entries and enabled and not dry_run and self.settle_max_seconds > 0:
                sim_elapsed = 0.0
                loop_start = time.monotonic()
                while unsettled_entries and max(sim_elapsed, time.monotonic() - loop_start) < self.settle_max_seconds:
                    remaining = max(0.05, self.settle_max_seconds - sim_elapsed)
                    step = min(self.settle_poll_seconds, remaining)
                    self.sleep_fn(step)
                    sim_elapsed += step
                    mount_table = get_mount_table(run_cmd=self.run_cmd)

                    # Pick up any newly appearing volume (e.g., second drive mounted mid-settle)
                    if self.volumes_dir.is_dir():
                        try:
                            for entry in sorted(self.volumes_dir.iterdir(), key=lambda p: p.name.lower()):
                                if entry not in known_paths:
                                    known_paths.add(entry)
                                    new_info = inspect_volume_optical(entry, run_cmd=self.run_cmd, mount_table=mount_table)
                                    if new_info.needs_settle:
                                        unsettled_entries[entry] = new_info
                                    elif new_info.is_optical:
                                        optical_candidates.append(new_info)
                                    else:
                                        decisions.append(
                                            ScanDecision(
                                                target=new_info.mount_path,
                                                action="skipped",
                                                reason=new_info.reason,
                                                disk_id=new_info.disk_id,
                                                volume_name=new_info.volume_name,
                                            )
                                        )
                        except OSError:
                            pass

                    for entry in list(unsettled_entries.keys()):
                        prev = unsettled_entries[entry]
                        if not entry.exists():
                            decisions.append(
                                ScanDecision(
                                    target=prev.mount_path,
                                    action="skipped",
                                    reason="disappeared_during_settle",
                                    disk_id=prev.disk_id,
                                    volume_name=prev.volume_name,
                                )
                            )
                            unsettled_entries.pop(entry, None)
                            continue

                        recheck = inspect_volume_optical(entry, run_cmd=self.run_cmd, mount_table=mount_table)
                        if recheck.is_optical and not recheck.needs_settle:
                            optical_candidates.append(recheck)
                            unsettled_entries.pop(entry, None)
                        elif not recheck.is_optical and not recheck.needs_settle:
                            decisions.append(
                                ScanDecision(
                                    target=recheck.mount_path,
                                    action="skipped",
                                    reason=recheck.reason,
                                    disk_id=recheck.disk_id,
                                    volume_name=recheck.volume_name,
                                )
                            )
                            unsettled_entries.pop(entry, None)
                        else:
                            unsettled_entries[entry] = recheck

                for entry, last_info in unsettled_entries.items():
                    if last_info.is_optical:
                        optical_candidates.append(last_info)
                    else:
                        decisions.append(
                            ScanDecision(
                                target=last_info.mount_path,
                                action="skipped",
                                reason=last_info.reason,
                                disk_id=last_info.disk_id,
                                volume_name=last_info.volume_name,
                            )
                        )

            # Smart minimum stability confirmation once optical mounts are readable
            if optical_candidates and effective_debounce > 0 and enabled and not dry_run:
                self.sleep_fn(effective_debounce)
                mount_table = get_mount_table(run_cmd=self.run_cmd)
                settled: list[OpticalVolumeInfo] = []
                for opt in optical_candidates:
                    recheck = inspect_volume_optical(
                        Path(opt.mount_path), run_cmd=self.run_cmd, mount_table=mount_table
                    )
                    if recheck.is_optical:
                        settled.append(recheck)
                    else:
                        decisions.append(
                            ScanDecision(
                                target=opt.mount_path,
                                action="skipped",
                                reason=f"disappeared_during_debounce:{recheck.reason}",
                                volume_name=opt.volume_name,
                            )
                        )
                optical_candidates = settled

            # Fast idle short-circuit: never touch drutil / system_profiler / optical bus when no optical disc is mounted
            snap: dict[str, Any] = {"drives": [], "active_rips": []}
            drives: list[dict[str, Any]] = []
            active_rips_count = 0

            if optical_candidates:
                snap = self.monitor.get_drives_snapshot(force_usb_refresh=True)
                drives = snap.get("drives") or []
                active_rips_count = len(snap.get("active_rips") or [])

                matched_drive_nums_from_mounts: set[int] = set()
                for opt in optical_candidates:
                    drv = self._match_volume_to_drive(opt, drives)
                    if drv is not None:
                        matched_drive_nums_from_mounts.add(int(drv["drive_num"]))

                for drv in drives:
                    dnum = int(drv["drive_num"])
                    active_rip = drv.get("active_rip")
                    if active_rip is not None and dnum not in matched_drive_nums_from_mounts:
                        prog = active_rip.get("progress") or {}
                        qmeta = active_rip.get("queue_meta") or {}
                        exp_vol = active_rip.get("expected_volume") or drv.get("volume_name") or ""
                        q_title = qmeta.get("title") or active_rip.get("queue_title") or prog.get("disc_label") or active_rip.get("disc_label") or exp_vol
                        stage = prog.get("stage") or active_rip.get("stage") or "ripping"
                        pct = prog.get("percent") if prog.get("percent") is not None else active_rip.get("percent")
                        pct_bit = f" pct={pct:.1f}%" if isinstance(pct, (int, float)) else ""
                        decisions.append(
                            ScanDecision(
                                target=f"drive:{dnum}",
                                action="skipped",
                                reason=f"active_rip:pid={active_rip.get('pid')} stage={stage}{pct_bit}",
                                drive_num=dnum,
                                disk_id=drv.get("disk_id") or active_rip.get("disk_id"),
                                device=drv.get("device") or active_rip.get("device"),
                                volume_name=exp_vol or None,
                                normalized_title=q_title or None,
                                pid=active_rip.get("pid"),
                                log_file=active_rip.get("log_path") or active_rip.get("log_file"),
                            )
                        )
            else:
                running_jobs = [
                    j
                    for j in (state.get("launched_jobs") or [])
                    if j.get("outcome") in (None, "running")
                    and _pid_alive(j.get("pid"))
                    and not (j.get("state_file") and Path(f"{j['state_file']}.exit").is_file())
                ]
                active_rips_count = len(running_jobs)
                for job in running_jobs:
                    dnum = job.get("drive_num")
                    decisions.append(
                        ScanDecision(
                            target=f"drive:{dnum}" if dnum is not None else (job.get("device") or "active_rip"),
                            action="skipped",
                            reason=f"active_rip:pid={job.get('pid')} stage=running",
                            drive_num=int(dnum) if dnum is not None else None,
                            disk_id=job.get("disk_id"),
                            device=job.get("device"),
                            volume_name=job.get("volume_name"),
                            normalized_title=job.get("title"),
                            pid=job.get("pid"),
                            log_file=job.get("log_file"),
                        )
                    )

            # Auto-refresh catalog cache before ripping if stale (>6h), offline-safe
            if optical_candidates and not dry_run:
                self.catalog.load_catalog(auto_refresh=True)

            launched_titles_this_pass: set[str] = set()
            launched_devices_this_pass: set[str] = set()
            launched_drives_this_pass: set[int] = set()
            launched_tv_plans_this_pass: list[dict[str, Any]] = []
            now = self.now_fn()

            # Process lower disc numbers first (e.g. S2D1 before S2D2) when multiple
            # discs of the same season are inserted simultaneously across drives.
            optical_candidates.sort(
                key=lambda o: (
                    extract_disc_number(o.volume_name) or 999,
                    (o.volume_name or "").lower(),
                )
            )

            for opt in optical_candidates:
                prelim = normalize_volume_metadata(
                    opt.volume_name,
                    optical_media_type=opt.optical_media_type,
                    structure_markers=opt.structure_markers,
                    disk_size_bytes=opt.disk_size_bytes,
                    nas_root=self.nas_root,
                )
                cat_match = self.catalog.match_disc_to_catalog(
                    opt.volume_name,
                    media_type_hint=prelim["media_type"],
                    threshold=DEFAULT_MATCH_THRESHOLD,
                    auto_refresh=False,
                    persist_learned=not dry_run,
                )
                meta = normalize_volume_metadata(
                    opt.volume_name,
                    optical_media_type=opt.optical_media_type,
                    structure_markers=opt.structure_markers,
                    disk_size_bytes=opt.disk_size_bytes,
                    nas_root=self.nas_root,
                    catalog_match=cat_match,
                )
                tracker_info = {
                    "matched": cat_match.matched,
                    "confidence": cat_match.confidence,
                    "source": cat_match.source,
                    "reason": cat_match.reason,
                    "canonical_title": cat_match.canonical_title,
                    "tab": cat_match.tab,
                    "row": cat_match.row,
                }
                if not cat_match.matched and not dry_run:
                    state.setdefault("unmatched_volumes", {})[_normalize_label(opt.volume_name)] = {
                        "volume_name": opt.volume_name,
                        "fallback_title": meta["title"],
                        "reason": cat_match.reason,
                        "seen_at_iso": utc_now_iso(),
                        "top_candidates": cat_match.candidates[:3],
                    }

                drv = self._match_volume_to_drive(opt, drives)
                dnum = int(drv["drive_num"]) if drv is not None else None
                dev = (drv.get("device") or "").strip() if drv is not None else None
                vol_key = _normalize_label(opt.volume_name)
                title_keys = title_match_keys(meta["title"])

                conflict = self._find_active_rip_conflict(
                    drive=drv,
                    volume_name=opt.volume_name,
                    normalized_title=meta["title"],
                    media_type=meta["media_type"],
                    snap=snap,
                )
                if conflict:
                    decisions.append(
                        ScanDecision(
                            target=opt.mount_path,
                            action="skipped",
                            reason=conflict,
                            drive_num=dnum,
                            disk_id=opt.disk_id,
                            device=dev,
                            volume_name=opt.volume_name,
                            normalized_title=meta["title"],
                            media_type=meta["media_type"],
                            disc_format=meta["disc_format"],
                            target_root=meta["target_root"],
                            tracker_match=tracker_info,
                        )
                    )
                    continue

                bad_rec = (state.get("bad_discs") or {}).get(vol_key)
                if bad_rec and float(bad_rec.get("cooldown_until_ts") or 0) > now:
                    decisions.append(
                        ScanDecision(
                            target=opt.mount_path,
                            action="skipped",
                            reason=f"bad_disc_cooldown_until:{bad_rec.get('cooldown_until_iso')} ({bad_rec.get('reason')})",
                            drive_num=dnum,
                            disk_id=opt.disk_id,
                            device=dev,
                            volume_name=opt.volume_name,
                            normalized_title=meta["title"],
                            media_type=meta["media_type"],
                            disc_format=meta["disc_format"],
                            target_root=meta["target_root"],
                            tracker_match=tracker_info,
                        )
                    )
                    continue

                dup = check_nas_duplicate(
                    meta,
                    nas_root=self.nas_root,
                    completed_volumes=state.get("completed_volumes"),
                )
                if dup:
                    decisions.append(
                        ScanDecision(
                            target=opt.mount_path,
                            action="skipped",
                            reason=dup["reason"],
                            drive_num=dnum,
                            disk_id=opt.disk_id,
                            device=dev,
                            volume_name=opt.volume_name,
                            normalized_title=meta["title"],
                            media_type=meta["media_type"],
                            disc_format=meta["disc_format"],
                            target_root=meta["target_root"],
                            existing_path=dup.get("existing_path"),
                            tracker_match=tracker_info,
                        )
                    )
                    continue

                if snap.get("drutil_bus_busy"):
                    decisions.append(
                        ScanDecision(
                            target=opt.mount_path,
                            action="skipped",
                            reason="drutil_bus_busy",
                            drive_num=dnum,
                            disk_id=opt.disk_id,
                            device=dev,
                            volume_name=opt.volume_name,
                            normalized_title=meta["title"],
                            media_type=meta["media_type"],
                            disc_format=meta["disc_format"],
                            target_root=meta["target_root"],
                            tracker_match=tracker_info,
                        )
                    )
                    continue

                if drv is None or dnum is None or not dev:
                    decisions.append(
                        ScanDecision(
                            target=opt.mount_path,
                            action="skipped",
                            reason="drive_not_resolved_in_snapshot",
                            disk_id=opt.disk_id,
                            volume_name=opt.volume_name,
                            normalized_title=meta["title"],
                            media_type=meta["media_type"],
                            disc_format=meta["disc_format"],
                            target_root=meta["target_root"],
                            tracker_match=tracker_info,
                        )
                    )
                    continue

                if dnum in launched_drives_this_pass or dev in launched_devices_this_pass:
                    decisions.append(
                        ScanDecision(
                            target=opt.mount_path,
                            action="skipped",
                            reason=f"drive_already_launched_this_pass:drive={dnum} device={dev}",
                            drive_num=dnum,
                            disk_id=opt.disk_id,
                            device=dev,
                            volume_name=opt.volume_name,
                            normalized_title=meta["title"],
                            media_type=meta["media_type"],
                            disc_format=meta["disc_format"],
                            target_root=meta["target_root"],
                            tracker_match=tracker_info,
                        )
                    )
                    continue

                if meta["media_type"] == "movie" and (title_keys & launched_titles_this_pass):
                    decisions.append(
                        ScanDecision(
                            target=opt.mount_path,
                            action="skipped",
                            reason="duplicate_movie_title_in_other_drive",
                            drive_num=dnum,
                            disk_id=opt.disk_id,
                            device=dev,
                            volume_name=opt.volume_name,
                            normalized_title=meta["title"],
                            media_type=meta["media_type"],
                            disc_format=meta["disc_format"],
                            target_root=meta["target_root"],
                            tracker_match=tracker_info,
                        )
                    )
                    continue

                if not enabled:
                    decisions.append(
                        ScanDecision(
                            target=opt.mount_path,
                            action="skipped",
                            reason="auto_ripper_disabled",
                            drive_num=dnum,
                            disk_id=opt.disk_id,
                            device=dev,
                            volume_name=opt.volume_name,
                            normalized_title=meta["title"],
                            media_type=meta["media_type"],
                            disc_format=meta["disc_format"],
                            target_root=meta["target_root"],
                            tracker_match=tracker_info,
                        )
                    )
                    continue

                if dry_run:
                    decisions.append(
                        ScanDecision(
                            target=opt.mount_path,
                            action="would_launch",
                            reason="eligible_optical_disc" if cat_match.matched else "eligible_optical_disc_unmatched_tracker",
                            drive_num=dnum,
                            disk_id=opt.disk_id,
                            device=dev,
                            volume_name=opt.volume_name,
                            normalized_title=meta["title"],
                            media_type=meta["media_type"],
                            disc_format=meta["disc_format"],
                            target_root=meta["target_root"],
                            tracker_match=tracker_info,
                        )
                    )
                    launched_drives_this_pass.add(dnum)
                    launched_devices_this_pass.add(dev)
                    launched_titles_this_pass.update(title_keys)
                    continue

                disc_lock_name = f"disc-{_slugify(opt.disk_id or opt.volume_name)}.lock"
                with self._flock(self.locks_dir / disc_lock_name, blocking=False) as got_disc:
                    if not got_disc:
                        decisions.append(
                            ScanDecision(
                                target=opt.mount_path,
                                action="skipped",
                                reason=f"per_disc_lock_busy:{disc_lock_name}",
                                drive_num=dnum,
                                disk_id=opt.disk_id,
                                device=dev,
                                volume_name=opt.volume_name,
                                normalized_title=meta["title"],
                                media_type=meta["media_type"],
                                disc_format=meta["disc_format"],
                                target_root=meta["target_root"],
                                tracker_match=tracker_info,
                            )
                        )
                        continue

                    try:
                        season_arg = meta.get("season")
                        ep_start_arg = meta.get("episode_start")
                        target_root_arg = meta["target_root"]
                        title_arg = meta["title"]
                        media_type_arg = meta["media_type"]
                        disc_format_arg = meta["disc_format"]

                        disc_num_arg = meta.get("disc_num")
                        if media_type_arg == "tv-season":
                            preview_info: Optional[dict[str, Any]] = None
                            try:
                                preview_info = self.monitor.preview_start(drive_num=dnum)
                                if not season_arg and preview_info.get("season"):
                                    season_arg = preview_info.get("season")
                                if preview_info.get("media_type") == "tv-season" and preview_info.get("target_root"):
                                    if not cat_match.matched:
                                        target_root_arg = preview_info["target_root"]
                            except RipperError:
                                preview_info = None
                            season_arg = int(season_arg or 1)
                            ep_start_arg = self._resolve_tv_disc_episode_start(
                                title=title_arg,
                                season=season_arg,
                                disc_num=disc_num_arg,
                                explicit_ep_start=meta.get("episode_start"),
                                explicit_episode_range=bool(meta.get("explicit_episode_range")),
                                snap=snap,
                                launched_tv_plans=launched_tv_plans_this_pass,
                                preview=preview_info,
                            )

                        res = self.monitor.start_rip(
                            drive_num=dnum,
                            title=title_arg,
                            media_type=media_type_arg,
                            season=season_arg,
                            episode_start=ep_start_arg,
                            expected_volume=opt.volume_name,
                            target_root=target_root_arg,
                            disc_format=disc_format_arg,
                        )
                        launched_drives_this_pass.add(dnum)
                        launched_devices_this_pass.add(dev)
                        launched_titles_this_pass.update(title_keys)
                        if media_type_arg == "tv-season":
                            launched_ep_start = int(ep_start_arg or 1)
                            launched_tv_plans_this_pass.append(
                                {
                                    "title_keys": set(title_keys),
                                    "season": int(season_arg or 1),
                                    "disc_num": disc_num_arg,
                                    "episode_start": launched_ep_start,
                                    "estimated_end": launched_ep_start + 5,
                                }
                            )

                        state.setdefault("launched_jobs", []).append(
                            {
                                "launched_at_iso": utc_now_iso(),
                                "launched_at_ts": self.now_fn(),
                                "pid": res.get("pid"),
                                "drive_num": dnum,
                                "disk_id": opt.disk_id,
                                "device": res.get("device") or dev,
                                "volume_name": opt.volume_name,
                                "title": res.get("title") or title_arg,
                                "media_type": media_type_arg,
                                "disc_format": disc_format_arg,
                                "target_root": res.get("target_root") or target_root_arg,
                                "log_file": res.get("log_file"),
                                "state_file": res.get("state_file"),
                                "queue_file": res.get("queue_file"),
                                "tracker_matched": cat_match.matched,
                                "tracker_title": cat_match.title,
                                "tracker_year": cat_match.year,
                                "tracker_tab": cat_match.tab,
                                "tracker_row": cat_match.row,
                                "match_confidence": cat_match.confidence,
                                "outcome": "running",
                            }
                        )
                        decisions.append(
                            ScanDecision(
                                target=opt.mount_path,
                                action="launched",
                                reason="rip_started" if cat_match.matched else "rip_started_unmatched_tracker",
                                drive_num=dnum,
                                disk_id=opt.disk_id,
                                device=res.get("device") or dev,
                                volume_name=opt.volume_name,
                                normalized_title=res.get("title") or title_arg,
                                media_type=media_type_arg,
                                disc_format=disc_format_arg,
                                target_root=res.get("target_root") or target_root_arg,
                                pid=res.get("pid"),
                                log_file=res.get("log_file"),
                                tracker_match=tracker_info,
                            )
                        )
                    except RipperError as exc:
                        decisions.append(
                            ScanDecision(
                                target=opt.mount_path,
                                action="error",
                                reason=f"start_rip_failed:{exc}",
                                drive_num=dnum,
                                disk_id=opt.disk_id,
                                device=dev,
                                volume_name=opt.volume_name,
                                normalized_title=meta["title"],
                                media_type=meta["media_type"],
                                disc_format=meta["disc_format"],
                                target_root=meta["target_root"],
                                tracker_match=tracker_info,
                            )
                        )

            as_of = utc_now_iso()
            if not dry_run:
                state["last_scan_iso"] = as_of
                notable = [asdict(d) for d in decisions if d.action in {"launched", "error"} or d.drive_num is not None]
                if notable:
                    state.setdefault("history", []).append({"at": as_of, "decisions": notable})
                self.save_state(state)

            return {
                "ok": True,
                "enabled": enabled,
                "dry_run": dry_run,
                "as_of": as_of,
                "optical_candidates_count": len(optical_candidates),
                "active_rips_count": active_rips_count,
                "bad_discs_count": len(state.get("bad_discs") or {}),
                "decisions": [asdict(d) for d in decisions],
            }

    def status(self) -> dict[str, Any]:
        state = self.load_state()
        self.reconcile_outcomes(state, persist=False)
        snap = self.monitor.get_drives_snapshot()
        cat = self.catalog.load_catalog(auto_refresh=False)
        aliases = self.catalog.load_aliases()
        ledger = self.catalog.load_ledger()
        return {
            "ok": True,
            "as_of": utc_now_iso(),
            "enabled": bool(state.get("enabled", True)),
            "debounce_seconds": state.get("debounce_seconds", DEFAULT_DEBOUNCE_SECONDS),
            "cooldown_hours": state.get("cooldown_hours", DEFAULT_COOLDOWN_HOURS),
            "state_path": str(self.state_path),
            "last_scan_iso": state.get("last_scan_iso"),
            "drives_count": snap.get("drives_count", 0),
            "active_rips_count": snap.get("active_rips_count", 0),
            "catalog": {
                "synced_at_iso": cat.get("synced_at_iso"),
                "movies_count": cat.get("movies_count", len(cat.get("movies") or [])),
                "tv_shows_count": cat.get("tv_shows_count", len(cat.get("tv_shows") or [])),
                "user_aliases_count": len(aliases.get("user_aliases") or {}),
                "learned_aliases_count": len(aliases.get("learned_aliases") or {}),
                "ledger_entries_count": len(ledger.get("entries") or []),
            },
            "active_rips": [
                {
                    "pid": r.get("pid"),
                    "device": r.get("effective_device") or r.get("device"),
                    "volume": r.get("expected_volume"),
                    "title": (r.get("queue_meta") or {}).get("title") or r.get("queue_title") or (r.get("progress") or {}).get("disc_label") or r.get("disc_label"),
                    "stage": (r.get("progress") or {}).get("stage") or r.get("stage"),
                    "percent": (r.get("progress") or {}).get("percent") if (r.get("progress") or {}).get("percent") is not None else r.get("percent"),
                    "log_name": r.get("log_name"),
                }
                for r in (snap.get("active_rips") or [])
            ],
            "bad_discs": state.get("bad_discs") or {},
            "unmatched_volumes": state.get("unmatched_volumes") or {},
            "recent_launched_jobs": (state.get("launched_jobs") or [])[-10:],
        }


def _print_human_scan(result: dict[str, Any]) -> None:
    mode = "DRY-RUN" if result.get("dry_run") else "SCAN"
    print(
        f"[auto-ripper {mode}] {result.get('as_of')} | enabled={result.get('enabled')} "
        f"| optical_mounts={result.get('optical_candidates_count', 0)} "
        f"| active_rips={result.get('active_rips_count', 0)} "
        f"| bad_discs_cooldown={result.get('bad_discs_count', 0)}"
    )
    if result.get("skipped_reason"):
        print(f"  skipped: {result['skipped_reason']}")
        return
    for d in result.get("decisions") or []:
        action = d["action"].upper()
        target = d["target"]
        reason = d["reason"]
        extra_bits = []
        if d.get("drive_num") is not None:
            extra_bits.append(f"drive={d['drive_num']}")
        if d.get("device"):
            extra_bits.append(f"dev={d['device']}")
        if d.get("normalized_title"):
            extra_bits.append(f"title={d['normalized_title']!r}")
        if d.get("disc_format"):
            extra_bits.append(f"fmt={d['disc_format']}")
        if d.get("pid"):
            extra_bits.append(f"pid={d['pid']}")
        tm = d.get("tracker_match") or {}
        if tm.get("matched"):
            extra_bits.append(f"tracker={tm.get('tab')}#{tm.get('row')}({tm.get('confidence'):.2f})")
        elif tm:
            extra_bits.append(f"tracker=UNMATCHED({tm.get('reason')})")
        suffix = f" ({', '.join(extra_bits)})" if extra_bits else ""
        print(f"  [{action}] {target}: {reason}{suffix}")


def _print_human_status(st: dict[str, Any]) -> None:
    cat = st.get("catalog") or {}
    print(
        f"[auto-ripper STATUS] {st.get('as_of')} | enabled={st.get('enabled')} "
        f"| debounce={st.get('debounce_seconds')}s | cooldown={st.get('cooldown_hours')}h "
        f"| drives={st.get('drives_count')} | active_rips={st.get('active_rips_count')}"
    )
    print(
        f"  catalog: synced={cat.get('synced_at_iso') or 'never'} "
        f"| movies={cat.get('movies_count', 0)} | tv_shows={cat.get('tv_shows_count', 0)} "
        f"| aliases={cat.get('user_aliases_count', 0)}u/{cat.get('learned_aliases_count', 0)}l "
        f"| ledger={cat.get('ledger_entries_count', 0)}"
    )
    print(f"  state_file: {st.get('state_path')} | last_scan: {st.get('last_scan_iso') or 'never'}")
    for r in st.get("active_rips") or []:
        print(
            f"  [ACTIVE RIP] pid={r.get('pid')} dev={r.get('device')} "
            f"vol={r.get('volume')} title={r.get('title')!r} stage={r.get('stage')} pct={r.get('percent')}"
        )
    bad = st.get("bad_discs") or {}
    if bad:
        print(f"  [BAD-DISC COOLDOWN] ({len(bad)} disc(s)):")
        for _, rec in sorted(bad.items()):
            print(
                f"    - {rec.get('volume_name')}: {rec.get('reason')} "
                f"(until {rec.get('cooldown_until_iso')}, fails={rec.get('fail_count')})"
            )
    unmatched = st.get("unmatched_volumes") or {}
    if unmatched:
        print(f"  [UNMATCHED VOLUMES] ({len(unmatched)} — bind via `auto-ripper alias <VOL> \"Title (Year)\"`):")
        for _, rec in sorted(unmatched.items()):
            print(f"    - {rec.get('volume_name')} -> fallback {rec.get('fallback_title')!r} ({rec.get('reason')})")


def build_arg_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON output")
    common.add_argument("--volumes-dir", type=Path, default=argparse.SUPPRESS)
    common.add_argument("--nas-root", type=Path, default=argparse.SUPPRESS)
    common.add_argument("--state", type=Path, default=argparse.SUPPRESS)

    p = argparse.ArgumentParser(
        prog="auto-ripper",
        description="Zero-touch optical disc auto-ripper daemon with optional Google Sheets reference matching.",
        parents=[common],
    )
    p.add_argument("--dry-run", action="store_true", help="Shorthand for `dry-run` subcommand")

    sub = p.add_subparsers(dest="command")
    sub.add_parser("status", parents=[common], help="Show auto-ripper status, catalog cache, active rips, and cooldowns")

    p_scan = sub.add_parser("scan", parents=[common], help="Scan /Volumes + drives and launch eligible unripped optical discs")
    p_scan.add_argument("--dry-run", action="store_true", help="Simulate without launching or mutating state")
    p_scan.add_argument("--debounce", type=float, default=None, help="Override mount debounce seconds")

    p_dry = sub.add_parser("dry-run", parents=[common], help="Alias for `scan --dry-run`")
    p_dry.add_argument("--debounce", type=float, default=0.0)

    sub.add_parser("enable", parents=[common], help="Enable automatic disc ripping")
    sub.add_parser("disable", parents=[common], help="Disable automatic disc ripping (WatchPaths becomes a no-op)")

    p_clear = sub.add_parser("clear-cooldown", parents=[common], help="Clear bad-disc cooldown for a volume label")
    p_clear.add_argument("volume", help="Volume label to clear from cooldown")

    sub.add_parser("sync-catalog", parents=[common], help="Sync Movies & TV Shows from Google Sheets tracker into 0600 cache")

    p_match = sub.add_parser("match", parents=[common], help="Match a disc volume label against the tracker catalog")
    p_match.add_argument("volume_label", help="Raw optical volume label (e.g. THE_SILENCE_OF_THE_LAMBS_UHD)")

    p_alias = sub.add_parser("alias", parents=[common], help="Bind a disc volume label to a canonical 'Title (Year)'")
    p_alias.add_argument("volume_label", help="Raw optical volume label")
    p_alias.add_argument("canonical_title", help="Canonical title, e.g. 'The Silence of the Lambs (1991)'")

    p_sync_sheet = sub.add_parser("sync-sheet", parents=[common], help="Non-destructively sync completed rips to Google Sheets tracker")
    p_sync_sheet.add_argument("--dry-run", action="store_true", help="Preview row updates without writing to Google Sheets")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    cmd = args.command
    if cmd is None:
        if getattr(args, "dry_run", False):
            cmd = "dry-run"
        else:
            parser.print_help(sys.stderr)
            return 2

    as_json = bool(getattr(args, "json", False))
    volumes_dir = getattr(args, "volumes_dir", DEFAULT_VOLUMES_DIR)
    nas_root = getattr(args, "nas_root", DEFAULT_NAS_ROOT)
    state_path = getattr(args, "state", DEFAULT_STATE_PATH)

    ripper = AutoRipper(
        volumes_dir=volumes_dir,
        nas_root=nas_root,
        state_path=state_path,
    )

    if cmd == "status":
        res = ripper.status()
        if as_json:
            print(json.dumps(res, indent=2, default=str))
        else:
            _print_human_status(res)
        return 0

    if cmd == "enable":
        st = ripper.set_enabled(True)
        out = {"ok": True, "enabled": st["enabled"], "state_path": str(ripper.state_path)}
        print(json.dumps(out, indent=2) if as_json else f"auto-ripper enabled ({ripper.state_path})")
        return 0

    if cmd == "disable":
        st = ripper.set_enabled(False)
        out = {"ok": True, "enabled": st["enabled"], "state_path": str(ripper.state_path)}
        print(json.dumps(out, indent=2) if as_json else f"auto-ripper disabled ({ripper.state_path})")
        return 0

    if cmd == "clear-cooldown":
        out = ripper.clear_cooldown(args.volume)
        print(json.dumps(out, indent=2) if as_json else f"cleared cooldown for {args.volume}: removed={out['removed']}")
        return 0

    if cmd == "sync-catalog":
        payload = ripper.catalog.sync_catalog()
        summary = {
            "ok": True,
            "spreadsheet_id": payload["spreadsheet_id"],
            "synced_at_iso": payload["synced_at_iso"],
            "movies_count": payload["movies_count"],
            "tv_shows_count": payload["tv_shows_count"],
            "catalog_path": str(ripper.catalog.catalog_path),
        }
        if as_json:
            print(json.dumps(summary, indent=2))
        else:
            print(
                f"catalog synced: {summary['movies_count']} movies, {summary['tv_shows_count']} TV shows "
                f"-> {summary['catalog_path']} ({summary['synced_at_iso']})"
            )
        return 0

    if cmd == "match":
        m = ripper.catalog.match_disc_to_catalog(args.volume_label, auto_refresh=False, persist_learned=False)
        out = asdict(m)
        if as_json:
            print(json.dumps(out, indent=2))
        else:
            if m.matched:
                print(
                    f"[MATCH] {m.volume_name} -> {m.canonical_title!r} "
                    f"(tab={m.tab}, row={m.row}, conf={m.confidence:.2f}, source={m.source})"
                )
            else:
                print(f"[UNMATCHED] {m.volume_name} ({m.reason}, best_conf={m.confidence:.2f})")
                for cand in m.candidates[:3]:
                    print(f"  candidate: {cand['canonical_title']!r} (tab={cand['tab']}#{cand['row']}, score={cand['score']:.2f})")
        return 0

    if cmd == "alias":
        rec = ripper.catalog.set_user_alias(args.volume_label, args.canonical_title)
        out = {"ok": True, "alias": rec, "aliases_path": str(ripper.catalog.aliases_path)}
        if as_json:
            print(json.dumps(out, indent=2))
        else:
            print(
                f"alias saved: {rec['volume_label']} -> {rec['canonical_title']!r} "
                f"(tab={rec.get('tab')}, row={rec.get('row')}) in {ripper.catalog.aliases_path}"
            )
        return 0

    if cmd == "sync-sheet":
        out = ripper.catalog.sync_sheet(dry_run=bool(args.dry_run))
        if as_json:
            print(json.dumps(out, indent=2))
        else:
            mode = "DRY-RUN" if out["dry_run"] else "LIVE"
            print(f"[sync-sheet {mode}] updated={out['updated_count']} actions={len(out['actions'])}")
            for a in out["actions"]:
                print(f"  [{a['action'].upper()}] {a.get('volume_name')} ({a.get('tab')}#{a.get('row')}): {a.get('reason') or a.get('patch', {}).get('reason')}")
        return 0

    if cmd in {"scan", "dry-run"}:
        is_dry = cmd == "dry-run" or bool(getattr(args, "dry_run", False))
        debounce = getattr(args, "debounce", None)
        res = ripper.scan_once(dry_run=is_dry, debounce_seconds=debounce)
        if as_json:
            print(json.dumps(res, indent=2, default=str))
        else:
            _print_human_scan(res)
        return 0

    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
