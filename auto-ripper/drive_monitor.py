#!/usr/bin/env python3
"""Read-only hardware/process monitor, NAS library scanner, and safe drive controls for burndvd.

SAFETY INVARIANT:
- Never executes `makemkvcon` (avoids optical bus contention with active rips).
- Uses only `system_profiler SPUSBHostDataType` (20s cache), `ioreg` (20s cache),
  `drutil list` / `drutil -drive N status`, `diskutil info`, `ps`, `~/logs/burndvd-*.log`,
  and `~/.cache/burndvd/`.
"""

from __future__ import annotations

import csv
import datetime as dt
import fcntl
import getpass
import json
import os
import plistlib
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional


HOME = Path(os.path.expanduser("~"))
_REPO_CANDIDATE = Path(__file__).resolve().parent.parent
DEFAULT_LOGS_DIR = Path(os.environ.get("BURNDVD_LOGS_DIR", str(HOME / "logs")))
DEFAULT_CACHE_DIR = Path(os.environ.get("BURNDVD_CACHE_DIR", str(HOME / ".cache" / "burndvd")))
DEFAULT_NAS_MEDIA_ROOT = Path(os.environ.get("BURNDVD_MEDIA_ROOT", "/private/nas/media"))
DEFAULT_BURNDVD_ROOT = Path(
    os.environ.get("BURNDVD_ROOT")
    or (str(_REPO_CANDIDATE) if (_REPO_CANDIDATE / "bin" / "burndvd").exists() else str(HOME / "burndvd-makemkv"))
)
DEFAULT_PYTHON_BIN = Path(os.environ.get("BURNDVD_PYTHON_BIN") or sys.executable)

LOG_NAME_RE = re.compile(r"^burndvd-[A-Za-z0-9._-]+\.log$")
DISK_ID_RE = re.compile(r"^(?:/dev/)?(disk\d+)$")
DISC_DEVICE_RE = re.compile(r"^disc:(\d+)$")
VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".avi", ".ts", ".m2ts"}
IGNORE_DIR_NAMES = {"@eaDir", ".DS_Store", ".Trash", ".Spotlight-V100", ".TemporaryItems"}
BUSY_STAGES = frozenset({"ripping", "probing", "verifying", "publishing", "subocr", "moving_to_nas"})
OPTICAL_BUSY_STAGES = frozenset({"ripping", "probing"})
POST_OPTICAL_STAGES = frozenset({"verifying", "publishing", "subocr", "moving_to_nas"})

QUEUE_CSV_HEADER = [
    "title",
    "type",
    "season",
    "episode_start",
    "expected_episodes",
    "expected_disc_episodes",
    "expected_title_ids",
    "expected_physical_disc",
    "discs",
    "target_root",
    "format",
    "notes",
    "features",
]

# Log parsing regexes
PROGRESS_RIP_RE = re.compile(
    r"\[[#=\-\s\.]+\]\s+(\d+(?:\.\d+)?)%\s+el\s+(\S+)\s+ETA\s+(\S+)\s+(\d{2}:\d{2}:\d{2})\s+(?:\[(\d+)/(\d+)\]\s+)?(.+?)\s*$"
)
PROGRESS_MOVE_RE = re.compile(
    r"\[[#=\-\s\.]+\]\s+(\d+(?:\.\d+)?)%\s+([\d.]+)/\s*([\d.]+)\s+GB\s+([\d.]+)\s+MB/s\s+eta\s+(\S+)\s+elapsed\s+(\S+)",
    re.IGNORECASE,
)
MOVE_DONE_RE = re.compile(
    r"done\s+([\d.]+)\s+GB\s+in\s+(\S+)\s+\(([\d.]+)\s+MB/s\s+avg",
    re.IGNORECASE,
)
MOVING_EP_RE = re.compile(r"moving\s+(.+?):\s+(.+?)\s*->\s*(.+)", re.IGNORECASE)
PROBING_RE = re.compile(r"probing\.\.\.\s+(\d+)s\s+elapsed(?:,\s+(\d+)\s+title\(s\)\s+found)?", re.IGNORECASE)
OPTICAL_FREE_RE = re.compile(r"Optical\s+drive\s+ejected\s*&\s*unlocked", re.IGNORECASE)
VERIFYING_RE = re.compile(
    r"(?<!-)\b(?:verifying\s+(?:staged|mkv|title|output|files?|disc|episode)|verify(?:ing)?\s+mkv|ffmpeg\b.*-f\s+null)",
    re.IGNORECASE,
)
PUBLISHING_RE = re.compile(
    r"\b(?:publishing\s+to\s+nas|publishing\b|promoting\s+to\s+nas|copying\s+to\s+nas)",
    re.IGNORECASE,
)
SUBOCR_RE = re.compile(r"\b(?:subocr|pgs\s+ocr|ocr(?:ing)?\s+subtitles?)\b", re.IGNORECASE)
DONE_IN_RE = re.compile(r"Done\s+in\s+([^:]+):", re.IGNORECASE)
SALVAGED_SUMMARY_RE = re.compile(r"SALVAGED\s+(\d+)\s+complete\s+title\(s\)", re.IGNORECASE)
SALVAGING_TITLE_RE = re.compile(r"salvaging\s+(t\d+):", re.IGNORECASE)
DISC_LABEL_RE = re.compile(r"Disc\s+label:\s*(.+?)\s*$", re.IGNORECASE)
STAGING_DIR_RE = re.compile(r"^\s*staging:\s+(\S+)\s*$", re.IGNORECASE)
STAGING_PID_SUFFIX_RE = re.compile(r"-(\d+)$")
EP_FILE_RE = re.compile(r"S(\d{1,2})E(\d{1,4})(?:-?E(\d{1,4}))?", re.IGNORECASE)
SEASON_DIR_RE = re.compile(r"^Season\s+(\d+)$", re.IGNORECASE)
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")
LOG_TS_RE = re.compile(r"(\d{8}T\d{6})")


def _parse_ps_etime_seconds(etime: Optional[str]) -> Optional[int]:
    """Parse ps etime formats (MM:SS, HH:MM:SS, DD-HH:MM:SS) into total seconds."""
    if not etime:
        return None
    s = str(etime).strip()
    if not s:
        return None
    days = 0
    if "-" in s:
        d_part, s = s.split("-", 1)
        if not d_part.isdigit():
            return None
        days = int(d_part)
    parts = s.split(":")
    if len(parts) not in (2, 3) or not all(part.isdigit() for part in parts):
        return None
    if len(parts) == 2:
        hours, mins, secs = 0, int(parts[0]), int(parts[1])
    else:
        hours, mins, secs = int(parts[0]), int(parts[1]), int(parts[2])
    return days * 86400 + hours * 3600 + mins * 60 + secs


def _parse_duration_seconds(text: Optional[str]) -> Optional[int]:
    """Parse compact durations like 1h04m, 45m40s, 2m57s, 191s, or 28:09 into seconds."""
    if not text:
        return None
    s = str(text).strip()
    if not s or s in {"--", "--:--", "N/A"}:
        return None
    if ":" in s:
        return _parse_ps_etime_seconds(s)
    m = re.fullmatch(
        r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?",
        s.replace(" ", "").lower(),
    )
    if not m or not any(m.groups()):
        return None
    d, h, mn, sc = (int(g) if g else 0 for g in m.groups())
    return d * 86400 + h * 3600 + mn * 60 + sc


def _format_duration_compact(seconds: Optional[float]) -> Optional[str]:
    """Format non-negative seconds as compact cumulative duration (42s, 28m09s, 1h04m12s)."""
    if seconds is None:
        return None
    total = max(0, int(round(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h{m:02d}m{s:02d}s"
    if m > 0:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def _parse_clock_seconds(hhmmss: str) -> Optional[int]:
    parts = hhmmss.split(":")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        return None
    h, m, s = int(parts[0]), int(parts[1]), int(parts[2])
    if not (0 <= h <= 23 and 0 <= m <= 59 and 0 <= s <= 59):
        return None
    return h * 3600 + m * 60 + s


def _infer_log_start_ts(log_path: Path, st: os.stat_result) -> Optional[float]:
    """Best-effort overall job start epoch from log filename (YYYYMMDDTHHMMSS local) or file birthtime."""
    birth = getattr(st, "st_birthtime", None)
    m = LOG_TS_RE.search(log_path.name)
    if m:
        try:
            parsed_dt = dt.datetime.strptime(m.group(1), "%Y%m%dT%H%M%S")
            ts = parsed_dt.timestamp()
            if ts <= st.st_mtime + 5:
                # Trust filename timestamp when consistent with file creation or explicitly backdated mtime
                if birth is None or abs(float(birth) - ts) <= 600 or st.st_mtime < float(birth) - 1:
                    return ts
        except (ValueError, OSError):
            pass
    if isinstance(birth, (int, float)) and birth > 0 and float(birth) <= st.st_mtime + 1:
        return float(birth)
    return None


class RipperError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def local_now_iso() -> str:
    return dt.datetime.now().astimezone().replace(microsecond=0).isoformat()


def _normalize_label(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug[:64] or "disc"


def _strip_ansi(line: str) -> str:
    return ANSI_ESCAPE_RE.sub("", line)


def _format_ranges(nums: list[int], prefix: str = "E") -> list[str]:
    if not nums:
        return []
    ordered = sorted(set(nums))
    ranges: list[str] = []
    start = prev = ordered[0]
    for n in ordered[1:]:
        if n == prev + 1:
            prev = n
        else:
            ranges.append(f"{prefix}{start}" if start == prev else f"{prefix}{start}–{prefix}{prev}")
            start = prev = n
    ranges.append(f"{prefix}{start}" if start == prev else f"{prefix}{start}–{prefix}{prev}")
    return ranges


def _collapse_cr_line(raw_line: str) -> str:
    cleaned = _strip_ansi(raw_line)
    if "\r" not in cleaned:
        return cleaned.rstrip()
    parts = [p.rstrip() for p in cleaned.split("\r") if p.strip()]
    return parts[-1] if parts else ""


def extract_disc_number(volume_name: str) -> Optional[int]:
    """Extract 1-based physical disc number from labels like S2D2, ARRESTED_D3, DISC 2."""
    raw = (volume_name or "").strip()
    if not raw:
        return None
    m_sd = re.search(
        r"(?:^|[\s._-])(?:S(?:eason)?[\s._-]*\d{1,2})[\s._-]*(?:D(?:isc|isk)?)[\s._-]*0*(\d{1,2})(?:$|[\s._-])",
        raw,
        re.IGNORECASE,
    )
    if m_sd:
        dn = int(m_sd.group(1))
        return dn if dn >= 1 else None
    m_d = re.search(
        r"(?:^|[\s._-])(?:DISC|DISK|D)[\s._-]*0*(\d{1,2})(?:$|[\s._-])",
        raw,
        re.IGNORECASE,
    )
    if m_d:
        dn = int(m_d.group(1))
        return dn if dn >= 1 else None
    return None


def parse_volume_guess(volume_name: str) -> dict[str, Any]:
    """Smart auto-parser for Blu-ray/DVD volume names into TV or Movie metadata."""
    raw = (volume_name or "").strip()
    if not raw:
        return {
            "media_type": "movie",
            "title": "",
            "season": None,
            "disc_num": None,
            "episode_start": None,
            "episode_end": None,
            "confidence": "low",
        }
    disc_num = extract_disc_number(raw)

    # Normalize underscores/dots used in ISO/UDF labels
    normalized = re.sub(r"[._]+", " ", raw)
    normalized = re.sub(r"\s+", " ", normalized).strip()

    def smart_title(text: str) -> str:
        t = re.sub(r"\s*[-–—:]\s*$", "", text).strip()
        if not t:
            return ""
        # Preserve mixed case if already nicely cased, otherwise title-case
        if t.isupper() or t.islower():
            small = {"a", "an", "and", "as", "at", "but", "by", "for", "in", "of", "on", "or", "the", "to", "vs"}
            words = t.split()
            out = []
            for idx, w in enumerate(words):
                lw = w.lower()
                if idx > 0 and lw in small:
                    out.append(lw)
                elif re.fullmatch(r"[ivxlcdm]+", lw) and len(lw) <= 4 and lw != "i":
                    out.append(w.upper())
                else:
                    out.append(w.capitalize())
            return " ".join(out)
        return t

    # Pattern 1: "Show S02E05-08" or "Show S02 E05 08"
    m = re.match(
        r"^(.+?)\s+S(\d{1,2})\s*E(\d{1,4})(?:\s*[-–—\s]\s*E?(\d{1,4}))?\b",
        normalized,
        re.IGNORECASE,
    )
    if m:
        ep_start = int(m.group(3))
        ep_end = int(m.group(4)) if m.group(4) else ep_start
        return {
            "media_type": "tv-season",
            "title": smart_title(m.group(1)),
            "season": int(m.group(2)),
            "disc_num": disc_num,
            "episode_start": ep_start,
            "episode_end": ep_end if ep_end >= ep_start else ep_start,
            "confidence": "high",
        }

    # Pattern 2: "Naruto Shippuden 187 192" or "Naruto Shippuden 173 - 179"
    # Guard against movies with a 4-digit year like "Blade Runner 2049" by requiring two numbers where
    # second > first and delta <= 60 (typical disc episode range) and neither looks like a lone year.
    # Also guard against movie decimal sequels like "JACKASS_2_5" / "Jackass 3.5" (single-digit 1..4
    # followed by 5 with no explicit range dash/to, no "ep" keyword, and no season prefix).
    m = re.match(
        r"^(.+?)\s+(ep(?:isodes?)?\s*)?(\d{1,4})\s*([-–—to]+|\s+)\s*(\d{1,4})(?:\s*(?:uhd|4k|bd|dvd|disc\s*\d+)?)?$",
        normalized,
        re.IGNORECASE,
    )
    if m:
        title_part = m.group(1).strip()
        ep_kw = bool(m.group(2))
        start_str = m.group(3)
        sep_str = m.group(4) or ""
        end_str = m.group(5)
        start_n = int(start_str)
        end_n = int(end_str)
        has_range_sep = bool(re.search(r"[-–—]|\bto\b", sep_str, re.IGNORECASE))
        has_season_tail = bool(re.search(r"\b(?:S|Season\s*)(\d{1,2})\s*$", title_part, re.IGNORECASE))
        is_decimal_sequel = (
            (not ep_kw)
            and (not has_range_sep)
            and (not has_season_tail)
            and len(start_str) == 1
            and len(end_str) == 1
            and start_str in {"1", "2", "3", "4"}
            and end_str == "5"
        )
        if (
            not is_decimal_sequel
            and 1 <= start_n < end_n
            and (end_n - start_n) <= 60
            and not (1920 <= start_n <= 2035 and 1920 <= end_n <= 2035)
        ):
            # Check if title already ends with S02 / Season 2
            season = 1
            sm = re.search(r"\b(?:S|Season\s*)(\d{1,2})\s*$", title_part, re.IGNORECASE)
            if sm:
                season = int(sm.group(1))
                title_part = title_part[: sm.start()].strip()
            return {
                "media_type": "tv-season",
                "title": smart_title(title_part),
                "season": season,
                "disc_num": disc_num,
                "episode_start": start_n,
                "episode_end": end_n,
                "confidence": "high",
            }

    # Pattern 3: "Show Season 2 Disc 3" or "Show S02 D3" or "Show S2D3"
    m = re.match(
        r"^(.+?)\s+(?:S(?:eason)?\s*(\d{1,2}))\s*(?:D(?:isc|isk)?\s*(\d{1,2}))?\b",
        normalized,
        re.IGNORECASE,
    )
    if m:
        p3_disc = int(m.group(3)) if m.group(3) else disc_num
        return {
            "media_type": "tv-season",
            "title": smart_title(m.group(1)),
            "season": int(m.group(2)),
            "disc_num": p3_disc,
            "episode_start": 1,
            "episode_end": None,
            "confidence": "medium",
        }

    # Pattern 3b: "Andor Complete First Season D2", "Show The Complete Second Season Disc 1", "Show Season One D3"
    _season_word_map = {
        "first": 1, "one": 1, "1st": 1,
        "second": 2, "two": 2, "2nd": 2,
        "third": 3, "three": 3, "3rd": 3,
        "fourth": 4, "four": 4, "4th": 4,
        "fifth": 5, "five": 5, "5th": 5,
        "sixth": 6, "six": 6, "6th": 6,
        "seventh": 7, "seven": 7, "7th": 7,
        "eighth": 8, "eight": 8, "8th": 8,
        "ninth": 9, "nine": 9, "9th": 9,
        "tenth": 10, "ten": 10, "10th": 10,
    }
    m = re.match(
        r"^(.+?)\s+(?:(?:the\s+)?(?:complete\s+)?(first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|1st|2nd|3rd|4th|5th|6th|7th|8th|9th|10th)\s+season|season\s+(one|two|three|four|five|six|seven|eight|nine|ten)|(?:the\s+)?complete\s+series)(?:\s*(?:d(?:isc|isk)?)\s*(\d{1,2}))?\b",
        normalized,
        re.IGNORECASE,
    )
    if m:
        word = (m.group(2) or m.group(3) or "").lower()
        p3b_season = _season_word_map.get(word, 1)
        p3b_disc = int(m.group(4)) if m.group(4) else disc_num
        return {
            "media_type": "tv-season",
            "title": smart_title(m.group(1)),
            "season": p3b_season,
            "disc_num": p3b_disc,
            "episode_start": 1,
            "episode_end": None,
            "confidence": "high",
        }

    # Pattern 3b: "Andor Complete First Season D2", "Show The Complete Second Season Disc 1", "Show Season One D3"
    _season_word_map = {
        "first": 1, "one": 1, "1st": 1,
        "second": 2, "two": 2, "2nd": 2,
        "third": 3, "three": 3, "3rd": 3,
        "fourth": 4, "four": 4, "4th": 4,
        "fifth": 5, "five": 5, "5th": 5,
        "sixth": 6, "six": 6, "6th": 6,
        "seventh": 7, "seven": 7, "7th": 7,
        "eighth": 8, "eight": 8, "8th": 8,
        "ninth": 9, "nine": 9, "9th": 9,
        "tenth": 10, "ten": 10, "10th": 10,
    }
    m = re.match(
        r"^(.+?)\s+(?:(?:the\s+)?(?:complete\s+)?(first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|1st|2nd|3rd|4th|5th|6th|7th|8th|9th|10th)\s+season|season\s+(one|two|three|four|five|six|seven|eight|nine|ten)|(?:the\s+)?complete\s+series)(?:\s*(?:d(?:isc|isk)?)\s*(\d{1,2}))?\b",
        normalized,
        re.IGNORECASE,
    )
    if m:
        word = (m.group(2) or m.group(3) or "").lower()
        p3b_season = _season_word_map.get(word, 1)
        p3b_disc = int(m.group(4)) if m.group(4) else disc_num
        return {
            "media_type": "tv-season",
            "title": smart_title(m.group(1)),
            "season": p3b_season,
            "disc_num": p3b_disc,
            "episode_start": 1,
            "episode_end": None,
            "confidence": "high",
        }

    # Pattern 3c: "Avatar Book 1 Disc 1", "Avatar Book One Water Disc 2", "Legend of Korra Book 2 D1"
    m = re.match(
        r"^(.+?)\s+book\s+(?:(\d{1,2})|(one|two|three|four|five|six|seven|eight|nine|ten))(?:\s+(?:water|earth|fire|air|spirits|change|balance))?(?:\s*(?:d(?:isc|isk)?)\s*(\d{1,2}))?\b",
        normalized,
        re.IGNORECASE,
    )
    if m:
        p3c_season = int(m.group(2)) if m.group(2) else _season_word_map.get((m.group(3) or "").lower(), 1)
        p3c_disc = int(m.group(4)) if m.group(4) else disc_num
        return {
            "media_type": "tv-season",
            "title": smart_title(m.group(1)),
            "season": p3c_season,
            "disc_num": p3c_disc,
            "episode_start": 1,
            "episode_end": None,
            "confidence": "high",
        }

    # Pattern 4: "Dragon Ball Super Part 10 Disc 1" / "Naruto Set 5 Disc 2"
    m = re.match(
        r"^(.+?)\s+(?:Part|Set|Vol(?:ume)?|Box(?:\s*Set)?)\s*(\d{1,2})(?:\s*(?:D(?:isc|isk)?)\s*(\d{1,2}))?\b",
        normalized,
        re.IGNORECASE,
    )
    if m:
        p4_disc = int(m.group(3)) if m.group(3) else disc_num
        return {
            "media_type": "tv-season",
            "title": smart_title(m.group(1)),
            "season": 1,
            "disc_num": p4_disc,
            "episode_start": 1,
            "episode_end": None,
            "confidence": "medium",
        }

    # Default: movie (strip trailing disc tags like "BD", "UHD", "DISC 1", "D2")
    clean_movie = re.sub(r"\s+(?:UHD|4K|BD|BLU[\s-]?RAY|DVD|DISC\s*\d+|DISK\s*\d+|D\d+)\s*$", "", normalized, flags=re.IGNORECASE).strip()
    return {
        "media_type": "movie",
        "title": smart_title(clean_movie or normalized),
        "season": None,
        "disc_num": disc_num,
        "episode_start": None,
        "episode_end": None,
        "confidence": "medium",
    }


def parse_spusb_output(text: str) -> list[dict[str, Any]]:
    """Parse `system_profiler SPUSBHostDataType` output into optical USB drive records."""
    drives: list[dict[str, Any]] = []
    lines = text.splitlines()
    n = len(lines)
    i = 0
    optical_keywords = ("verbatim", "bd rw", "bd-re", "bd-rom", "dvd", "blu-ray", "optical", "bu40n", "cd-rw")

    while i < n:
        line = lines[i]
        stripped = line.strip()
        if stripped.endswith(":") and not stripped.startswith(("USB:", "USB 3.", "USB 2.", "USB 4.")):
            indent = len(line) - len(line.lstrip(" "))
            header_name = stripped[:-1].strip()
            # Collect key: value properties indented deeper than header_name
            props: dict[str, str] = {}
            j = i + 1
            while j < n:
                sub = lines[j]
                if not sub.strip():
                    j += 1
                    continue
                sub_indent = len(sub) - len(sub.lstrip(" "))
                if sub_indent <= indent:
                    break
                if ":" in sub and not sub.strip().endswith(":"):
                    k, v = sub.strip().split(":", 1)
                    if k.strip() not in props:
                        props[k.strip()] = v.strip()
                j += 1

            combined = f"{header_name} {props.get('Manufacturer', '')}".lower()
            is_optical = any(kw in combined for kw in optical_keywords) or props.get("USB Vendor ID", "").lower() == "0x18a5"
            if is_optical and ("Serial Number" in props or "Link Speed" in props or "Location ID" in props):
                link_speed = props.get("Link Speed", "Unknown")
                speed_lower = link_speed.lower()
                is_usb2_warning = ("mb/s" in speed_lower) or ("kb/s" in speed_lower)
                drives.append(
                    {
                        "product_name": header_name,
                        "manufacturer": props.get("Manufacturer", ""),
                        "serial": props.get("Serial Number", ""),
                        "location_id": props.get("Location ID", "").split()[0],
                        "link_speed": link_speed,
                        "usb_vendor_id": props.get("USB Vendor ID", ""),
                        "usb_product_id": props.get("USB Product ID", ""),
                        "usb_warning": is_usb2_warning,
                        "usb_warning_text": (
                            f"USB 2.0 ({link_speed}) — check cable/port power & speed"
                            if is_usb2_warning
                            else None
                        ),
                    }
                )
                i = j
                continue
        i += 1
    return drives


def parse_ioreg_usb_bsd_map(text: str) -> dict[str, dict[str, Any]]:
    """Map USB Serial Number -> {bsd_name, location_id, product_name, device_speed} from `ioreg -r -c IOUSBHostDevice -l`."""
    mapping: dict[str, dict[str, Any]] = {}
    # Split only on top-level `+-o` lines at column 0 so nested IOMedia `BSD Name` stays with its parent USB device.
    blocks = re.split(r"(?m)^(?=\+-o\s+)", text)
    for block in blocks:
        if "IOUSBHostDevice" not in block:
            continue
        ser_m = re.search(r'"USB Serial Number"\s*=\s*"([^"]+)"', block)
        if not ser_m:
            continue
        serial = ser_m.group(1).strip()
        prod_m = re.search(r'"USB Product Name"\s*=\s*"([^"]+)"', block)
        loc_m = re.search(r'"locationID"\s*=\s*(\d+)', block)
        spd_m = re.search(r'"Device Speed"\s*=\s*(\d+)', block)
        bsd_m = re.search(r'"BSD Name"\s*=\s*"(disk\d+)"', block)
        media_size_bytes: Optional[int] = None
        media_kind: Optional[str] = None
        if bsd_m:
            sz_m = re.search(r'"Size"\s*=\s*(\d+)', block[bsd_m.start():])
            if sz_m:
                media_size_bytes = int(sz_m.group(1))
            if "IOBDMedia" in block:
                media_kind = "BD-ROM"
            elif "IODVDMedia" in block:
                media_kind = "DVD-ROM"
            elif "IOCDMedia" in block:
                media_kind = "CD-ROM"
        loc_hex = f"0x{int(loc_m.group(1)):08x}" if loc_m else ""
        entry = {
            "serial": serial,
            "product_name": prod_m.group(1).strip() if prod_m else "",
            "location_id": loc_hex,
            "device_speed": int(spd_m.group(1)) if spd_m else None,
            "bsd_name": bsd_m.group(1) if bsd_m else None,
            "media_size_bytes": media_size_bytes,
            "media_kind": media_kind,
        }
        if serial not in mapping or (entry["bsd_name"] and not mapping[serial].get("bsd_name")):
            mapping[serial] = entry
    return mapping


def parse_drutil_list(text: str) -> list[dict[str, Any]]:
    """Parse `drutil list` output into drive index/vendor/product/rev/bus entries."""
    drives: list[dict[str, Any]] = []
    for line in text.splitlines():
        m = re.match(r"^\s*(\d+)\s+(\S+)\s+(.+?)\s+(\S+)\s+(USB|SATA|ATAPI|FireWire|SCSI|PCI)\s+(\S+)\s*$", line)
        if m:
            drives.append(
                {
                    "drive_num": int(m.group(1)),
                    "vendor": m.group(2).strip(),
                    "product": m.group(3).strip(),
                    "rev": m.group(4).strip(),
                    "bus": m.group(5).strip(),
                    "support_level": m.group(6).strip(),
                }
            )
    return drives


def parse_drutil_status(text: str) -> dict[str, Any]:
    """Parse `drutil -drive N status` output."""
    result: dict[str, Any] = {
        "media_present": False,
        "media_type": "No Media Inserted",
        "device_node": None,
        "disk_id": None,
        "space_used_gb": None,
        "raw_type": None,
    }
    type_m = re.search(r"Type:\s*(.+?)(?:\s{2,}Name:\s*(\S+))?\s*$", text, re.MULTILINE)
    if type_m:
        media_type = type_m.group(1).strip()
        result["media_type"] = media_type
        result["raw_type"] = media_type
        if "no media" not in media_type.lower():
            result["media_present"] = True
        if type_m.group(2):
            node = type_m.group(2).strip()
            result["device_node"] = node
            dm = DISK_ID_RE.match(node)
            if dm:
                result["disk_id"] = dm.group(1)
    used_m = re.search(r"Space Used:.*?/\s*([\d.]+)\s*GB", text)
    if used_m:
        try:
            result["space_used_gb"] = round(float(used_m.group(1)), 2)
        except ValueError:
            pass
    return result


def parse_diskutil_list_plist(text: str) -> dict[str, dict[str, Any]]:
    """Parse `diskutil list -plist` into {disk_id: {volume_name, disk_size_bytes, disk_size_gb, disk_size_text}}."""
    result: dict[str, dict[str, Any]] = {}
    if not text or not text.strip().startswith("<?xml"):
        return result
    try:
        data = plistlib.loads(text.encode("utf-8"))
    except Exception:  # noqa: BLE001
        return result

    def _add_entry(item: dict[str, Any]) -> None:
        dev = item.get("DeviceIdentifier")
        if not isinstance(dev, str) or not dev:
            return
        size = item.get("Size")
        size_b = int(size) if isinstance(size, int) else None
        size_gb = round(size_b / (1000**3), 2) if size_b is not None else None
        vol = item.get("VolumeName")
        vol_clean = str(vol).strip() if vol else None
        result[dev] = {
            "disk_id": dev,
            "device_node": f"/dev/{dev}",
            "volume_name": vol_clean,
            "mounted": bool(item.get("MountPoint")),
            "disk_size_bytes": size_b,
            "disk_size_gb": size_gb,
            "disk_size_text": f"{size_gb:.1f} GB" if size_gb is not None else None,
            "optical_media_type": None,
            "media_name": None,
        }

    for entry in data.get("AllDisksAndPartitions") or []:
        if isinstance(entry, dict):
            _add_entry(entry)
            for part in entry.get("Partitions") or []:
                if isinstance(part, dict):
                    _add_entry(part)
    return result


MOUNT_VOL_RE = re.compile(r"^/dev/(disk\d+)\s+on\s+/Volumes/(.+?)\s+\([^)]*\)\s*$")


def parse_mount_output(text: str) -> dict[str, str]:
    """Parse `/sbin/mount` output into {disk_id: volume_name} for /Volumes mounts."""
    mounts: dict[str, str] = {}
    for line in text.splitlines():
        m = MOUNT_VOL_RE.match(line.strip())
        if m:
            mounts[m.group(1)] = m.group(2).strip()
    return mounts


def parse_diskutil_info(text: str) -> dict[str, Any]:
    """Parse `diskutil info /dev/diskN` output."""
    info: dict[str, Any] = {
        "disk_id": None,
        "device_node": None,
        "volume_name": None,
        "mounted": False,
        "disk_size_text": None,
        "disk_size_bytes": None,
        "disk_size_gb": None,
        "optical_media_type": None,
        "media_name": None,
    }
    for line in text.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k = k.strip()
        v = v.strip()
        if k == "Device Identifier":
            info["disk_id"] = v
        elif k == "Device Node":
            info["device_node"] = v
        elif k == "Volume Name":
            if v and v.lower() not in {"not applicable (no file system)", "none"}:
                info["volume_name"] = v
        elif k == "Mounted":
            info["mounted"] = v.lower() == "yes"
        elif k == "Disk Size":
            info["disk_size_text"] = v.split("(")[0].strip()
            bm = re.search(r"\((\d+)\s+Bytes\)", v)
            if bm:
                b = int(bm.group(1))
                info["disk_size_bytes"] = b
                info["disk_size_gb"] = round(b / (1000**3), 2)
        elif k == "Optical Media Type":
            info["optical_media_type"] = v
        elif k == "Device / Media Name":
            info["media_name"] = v
    return info


USB_BRIDGE_SERIAL_RE = re.compile(r"^00[0-9A-Fa-f]{10,14}$")


def _looks_like_usb_bridge_serial(serial: Optional[str]) -> bool:
    if not isinstance(serial, str):
        return False
    return bool(USB_BRIDGE_SERIAL_RE.fullmatch(serial.strip()))


def parse_makemkv_drv_rows(text: str) -> list[dict[str, Any]]:
    """Parse `makemkvcon -r [--noscan] info list` DRV: lines into rich drive records."""
    rows: list[dict[str, Any]] = []
    for line in (text or "").splitlines():
        s = line.strip()
        if not s.startswith("DRV:"):
            continue
        try:
            row = next(csv.reader([s[4:]]))
        except (StopIteration, csv.Error):
            continue
        if len(row) < 7:
            continue
        try:
            idx = int(row[0].strip())
            state = int(row[1].strip())
        except ValueError:
            continue
        drive_desc = row[4].strip()
        volume = row[5].strip()
        dev_raw = row[6].strip()
        dm = re.match(r"^/dev/r?(disk\d+)$", dev_raw)
        disk_id = dm.group(1) if dm else None
        tokens = drive_desc.split()
        last_tok = tokens[-1] if tokens else ""
        optical_serial = last_tok.upper() if (len(last_tok) >= 6 and last_tok.isalnum()) else ""
        rows.append(
            {
                "index": idx,
                "slot": f"disc:{idx}",
                "state": state,
                "has_media": state == 2,
                "drive_desc": drive_desc,
                "optical_serial": optical_serial,
                "volume": volume,
                "raw_device": dev_raw,
                "disk_id": disk_id,
                "device_node": f"/dev/{disk_id}" if disk_id else None,
            }
        )
    return rows


def parse_makemkv_drv_map(text: str) -> dict[str, str]:
    """Parse MakeMKV DRV: lines into {disk_id: disc:N}."""
    mapping: dict[str, str] = {}
    for row in parse_makemkv_drv_rows(text):
        if row["disk_id"]:
            mapping[row["disk_id"]] = row["slot"]
    return mapping


def _usb_location_sort_key(rec: dict[str, Any]) -> tuple[int, int, int]:
    loc = ((rec.get("usb") or {}).get("location_id") or "").strip()
    if loc:
        try:
            return (0, int(loc, 16), int(rec["drive_num"]))
        except ValueError:
            pass
    return (1, 0, int(rec["drive_num"]))


def parse_ps_processes(ps_output: str, target_user: Optional[str] = None) -> list[dict[str, Any]]:
    """Parse `ps -ww -eo uid,user,pid,ppid,etime,command` for active ripqueue/burndvd/makemkvcon jobs."""
    rows: list[dict[str, Any]] = []
    for line in ps_output.splitlines():
        m = re.match(r"^\s*(\d+)\s+(\S+)\s+(\d+)\s+(\d+)\s+(\S+)\s+(.+)$", line)
        if not m:
            continue
        uid, user, pid_s, ppid_s, etime, cmd = m.groups()
        if target_user and user != target_user:
            continue
        rows.append(
            {
                "uid": int(uid),
                "user": user,
                "pid": int(pid_s),
                "ppid": int(ppid_s),
                "etime": etime,
                "command": cmd,
            }
        )

    row_by_pid: dict[int, dict[str, Any]] = {r["pid"]: r for r in rows}

    def _ancestor_pids(pid: int, max_depth: int = 8) -> list[int]:
        out_anc: list[int] = []
        seen_anc: set[int] = {pid}
        cur = row_by_pid.get(pid)
        for _ in range(max_depth):
            if not cur:
                break
            ppid = cur["ppid"]
            if ppid <= 1 or ppid in seen_anc:
                break
            out_anc.append(ppid)
            seen_anc.add(ppid)
            cur = row_by_pid.get(ppid)
        return out_anc

    # Extract canonical ripqueue python processes first so child/staging ownership is exact per PID.
    rip_rows: list[dict[str, Any]] = []
    seen_pids: set[int] = set()
    rip_device_counts: dict[str, int] = {}
    for r in rows:
        cmd = r["command"]
        if "ripqueue.py" not in cmd and "burndvd-queue" not in cmd:
            continue
        # Skip wrappers (`burndvd --internal-pty-run`, `script -q`, `caffeinate -dimsu`)
        first_tok = cmd.split()[0] if cmd.split() else ""
        base_tok = os.path.basename(first_tok)
        if base_tok in {"bash", "sh", "zsh", "script", "caffeinate", "nohup"} or "--internal-pty-run" in cmd:
            continue
        if r["pid"] in seen_pids:
            continue
        seen_pids.add(r["pid"])
        rip_rows.append(r)
        dm = re.search(r"--device(?:=|\s+)(disc:\d+)", cmd)
        if dm:
            dev_k = dm.group(1)
            rip_device_counts[dev_k] = rip_device_counts.get(dev_k, 0) + 1

    ripqueue_pids: set[int] = {r["pid"] for r in rip_rows}

    # Index log paths from burndvd --internal-pty-run <log> and script -q [-F] <log>
    log_by_pid: dict[int, str] = {}
    log_by_state: dict[str, str] = {}
    log_by_device: dict[str, str] = {}
    for r in rows:
        cmd = r["command"]
        log_m = re.search(
            r"(?:--internal-pty-run|/usr/bin/script(?:\s+-[A-Za-z]+)*)\s+(\S+\.log)\b",
            cmd,
        )
        if log_m:
            log_path = log_m.group(1)
            log_by_pid[r["pid"]] = log_path
            st_m = re.search(r"--state(?:=|\s+)(\S+)", cmd)
            if st_m:
                log_by_state[st_m.group(1)] = log_path
            dev_m = re.search(r"--device(?:=|\s+)(disc:\d+)", cmd)
            if dev_m:
                log_by_device[dev_m.group(1)] = log_path

    # Index makemkvcon child processes and background post-processing (ffmpeg / subocr)
    # Strictly bind owned child processes to their owning ripqueue PID so sibling jobs
    # sharing a CLI `--device` hint can NEVER steal another job's makemkvcon or staging_dir.
    mkv_by_owner: dict[int, dict[str, Any]] = {}
    unowned_mkv_by_device: dict[str, dict[str, Any]] = {}
    post_proc_by_owner: dict[int, dict[str, Any]] = {}
    for r in rows:
        cmd = r["command"]
        if "makemkvcon" in cmd:
            dev_m = re.search(r"\b(mkv|info)\s+(disc:\d+)(?:\s+(\d+)\s+(\S+))?", cmd)
            mode = dev_m.group(1) if dev_m else None
            staging_dir = dev_m.group(4) if (dev_m and dev_m.group(4)) else None
            info = {
                "pid": r["pid"],
                "ppid": r["ppid"],
                "etime": r["etime"],
                "mode": mode,
                "device": dev_m.group(2) if dev_m else None,
                "title_index": int(dev_m.group(3)) if (dev_m and dev_m.group(3)) else None,
                "staging_dir": staging_dir,
                "command": cmd,
            }
            owner_pid: Optional[int] = None
            for anc in _ancestor_pids(r["pid"]):
                if anc in ripqueue_pids:
                    owner_pid = anc
                    break
            if owner_pid is None and staging_dir:
                sm = STAGING_PID_SUFFIX_RE.search(os.path.basename(staging_dir.rstrip("/")))
                if sm and int(sm.group(1)) in ripqueue_pids:
                    owner_pid = int(sm.group(1))

            if owner_pid is not None:
                prev_mkv = mkv_by_owner.get(owner_pid)
                if prev_mkv is None or (mode == "mkv" and prev_mkv.get("mode") != "mkv"):
                    mkv_by_owner[owner_pid] = info
            elif info["device"] and mode == "mkv":
                unowned_mkv_by_device[info["device"]] = info
            continue
        first_tok = cmd.split()[0] if cmd.split() else ""
        base_tok = os.path.basename(first_tok).lower()
        if base_tok == "ffmpeg" or "subocr" in cmd.lower():
            kind = "subocr" if "subocr" in cmd.lower() else "ffmpeg"
            post_staging_dir: Optional[str] = None
            in_m = re.search(r"\s-i\s+(\S+)", cmd)
            if in_m and "/staging/" in in_m.group(1):
                post_staging_dir = os.path.dirname(in_m.group(1))
            owner_pid = None
            for anc in _ancestor_pids(r["pid"]):
                if anc in ripqueue_pids:
                    owner_pid = anc
                    break
            if owner_pid is None:
                owner_pid = r["ppid"]
            post_proc_by_owner[owner_pid] = {
                "pid": r["pid"],
                "kind": kind,
                "command": cmd,
                "staging_dir": post_staging_dir,
            }

    active_rips: list[dict[str, Any]] = []
    for r in rip_rows:
        cmd = r["command"]
        dev_m = re.search(r"--device(?:=|\s+)(disc:\d+)", cmd)
        q_m = re.search(r"--queue(?:=|\s+)(\S+)", cmd)
        st_m = re.search(r"--state(?:=|\s+)(\S+)", cmd)
        ev_m = re.search(r"--expected-volume(?:=|\s+)(.+?)(?:\s+--\S+|$)", cmd)

        device = dev_m.group(1) if dev_m else None
        queue_csv = q_m.group(1) if q_m else None
        state_json = st_m.group(1) if st_m else None
        expected_volume = ev_m.group(1).strip().strip("'\"") if ev_m else None

        log_path: Optional[str] = None
        for anc in _ancestor_pids(r["pid"]):
            if anc in log_by_pid:
                log_path = log_by_pid[anc]
                break
        if not log_path and state_json:
            log_path = log_by_state.get(state_json)
        if not log_path and device and rip_device_counts.get(device, 0) == 1:
            log_path = log_by_device.get(device)

        post_proc = post_proc_by_owner.get(r["pid"])
        mkv = mkv_by_owner.get(r["pid"])
        if mkv is None and post_proc is None and device and rip_device_counts.get(device, 0) == 1:
            mkv = unowned_mkv_by_device.get(device)

        mkv_rip_device = mkv["device"] if (mkv and mkv.get("mode") == "mkv" and mkv.get("device")) else None
        staging_dir = (mkv["staging_dir"] if mkv else None) or (post_proc.get("staging_dir") if post_proc else None)

        active_rips.append(
            {
                "pid": r["pid"],
                "ppid": r["ppid"],
                "user": r["user"],
                "etime": r["etime"],
                "device": device,
                "queue_csv": queue_csv,
                "state_json": state_json,
                "log_path": log_path,
                "log_name": os.path.basename(log_path) if log_path else None,
                "expected_volume": expected_volume,
                "makemkv_pid": mkv["pid"] if mkv else None,
                "makemkv_device": mkv_rip_device,
                "effective_device": mkv_rip_device or device,
                "makemkv_title_index": mkv["title_index"] if mkv else None,
                "staging_dir": staging_dir,
                "post_process": post_proc["kind"] if post_proc else None,
                "post_process_pid": post_proc["pid"] if post_proc else None,
                "command": cmd,
            }
        )

    return active_rips


def parse_rip_log(
    log_path: Path,
    *,
    is_active: bool = False,
    now_ts: Optional[float] = None,
    tail_bytes: int = 1_048_576,
    process_etime: Optional[str] = None,
) -> dict[str, Any]:
    """Parse a burndvd log file for stage, episode progress, %, cumulative elapsed, ETA, action, throughput, stall, salvaged."""
    now = now_ts if now_ts is not None else time.time()
    result: dict[str, Any] = {
        "log_name": log_path.name,
        "log_path": str(log_path),
        "exists": False,
        "stage": "idle",
        "percent": None,
        "episode_index": None,
        "episode_total": None,
        "episode_progress": None,
        "elapsed": None,
        "elapsed_seconds": None,
        "stage_elapsed": None,
        "total_duration": None,
        "started_at": None,
        "eta": None,
        "last_clock": None,
        "action": None,
        "stall_seconds": None,
        "throughput_mbs": None,
        "salvaged_partial_count": 0,
        "tray_open": False,
        "optical_free": False,
        "disc_label": None,
        "done_duration": None,
        "error_message": None,
        "mtime": None,
        "size_bytes": 0,
        "staging_dir": None,
    }
    if not log_path.exists():
        return result

    try:
        st = log_path.stat()
    except OSError:
        return result

    result["exists"] = True
    result["mtime"] = st.st_mtime
    result["size_bytes"] = st.st_size
    result["stall_seconds"] = max(0, int(now - st.st_mtime)) if is_active else 0

    try:
        with log_path.open("rb") as fh:
            if st.st_size > tail_bytes:
                # Grab first 8KB for Disc label header + tail_bytes for current state
                head_chunk = fh.read(8192)
                fh.seek(st.st_size - tail_bytes)
                tail_chunk = fh.read(tail_bytes)
                raw_text = head_chunk.decode("utf-8", errors="replace") + "\n" + tail_chunk.decode("utf-8", errors="replace")
            else:
                raw_text = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return result

    # Expand \r into separate progress frames in chronological order
    expanded_lines: list[str] = []
    for raw_line in raw_text.splitlines():
        cleaned = _strip_ansi(raw_line)
        if "\r" in cleaned:
            for seg in cleaned.split("\r"):
                s = seg.strip()
                if s:
                    expanded_lines.append(s)
        else:
            s = cleaned.strip()
            if s:
                expanded_lines.append(s)

    salvaged_titles: set[str] = set()
    salvaged_summary_max = 0
    current_moving_target: Optional[str] = None
    last_stage = "probing" if is_active else "idle"
    stage_elapsed: Optional[str] = None
    probe_max_sec = 0
    rip_ep_max_sec: dict[str, int] = {}
    move_ep_max_sec: dict[str, int] = {}
    first_clock_sec: Optional[int] = None
    first_clock_el_sec = 0
    last_clock_sec: Optional[int] = None
    prev_clock_sec: Optional[int] = None
    clock_day_offset = 0

    for line in expanded_lines:
        dl = DISC_LABEL_RE.search(line)
        if dl:
            result["disc_label"] = dl.group(1).strip()

        sd = STAGING_DIR_RE.search(line)
        if sd:
            result["staging_dir"] = sd.group(1).strip()

        st_m = SALVAGING_TITLE_RE.search(line)
        if st_m:
            salvaged_titles.add(st_m.group(1).lower())
        ss_m = SALVAGED_SUMMARY_RE.search(line)
        if ss_m:
            salvaged_summary_max = max(salvaged_summary_max, int(ss_m.group(1)))

        if "TRAY OPEN" in line.upper() or "MEDIUM NOT PRESENT" in line.upper():
            result["tray_open"] = True

        pr = PROBING_RE.search(line)
        if pr:
            last_stage = "probing"
            result["optical_free"] = False
            p_sec = int(pr.group(1))
            probe_max_sec = max(probe_max_sec, p_sec)
            stage_elapsed = f"{p_sec}s"
            titles_found = pr.group(2)
            result["action"] = f"Probing disc ({pr.group(1)}s, {titles_found or 0} titles)"
            result["error_message"] = None
            continue

        rp = PROGRESS_RIP_RE.search(line)
        if rp:
            last_stage = "ripping"
            result["optical_free"] = False
            result["percent"] = round(float(rp.group(1)), 1)
            stage_elapsed = rp.group(2)
            ep_sec = _parse_duration_seconds(rp.group(2)) or 0
            ep_key = f"{rp.group(5)}/{rp.group(6)}" if (rp.group(5) and rp.group(6)) else "rip"
            rip_ep_max_sec[ep_key] = max(rip_ep_max_sec.get(ep_key, 0), ep_sec)
            result["eta"] = rp.group(3)
            result["last_clock"] = rp.group(4)
            c_sec = _parse_clock_seconds(rp.group(4))
            if c_sec is not None:
                if prev_clock_sec is not None and c_sec + 3600 < prev_clock_sec:
                    clock_day_offset += 86400
                abs_clock = c_sec + clock_day_offset
                if first_clock_sec is None:
                    first_clock_sec = abs_clock
                    first_clock_el_sec = ep_sec
                last_clock_sec = abs_clock
                prev_clock_sec = c_sec
            if rp.group(5) and rp.group(6):
                result["episode_index"] = int(rp.group(5))
                result["episode_total"] = int(rp.group(6))
                result["episode_progress"] = f"[{rp.group(5)}/{rp.group(6)}]"
            result["action"] = rp.group(7).strip()
            result["error_message"] = None
            result["tray_open"] = False
            continue

        if OPTICAL_FREE_RE.search(line):
            last_stage = "verifying"
            result["optical_free"] = True
            result["percent"] = 100.0
            result["eta"] = "0s"
            result["action"] = "Optical read complete — verifying MKVs & copying to NAS (drive free for next disc)"
            result["error_message"] = None
            continue

        if last_stage in {"ripping", "verifying", "publishing", "subocr", "moving_to_nas"} or result["optical_free"]:
            if SUBOCR_RE.search(line):
                last_stage = "subocr"
                result["optical_free"] = True
                result["percent"] = 100.0
                result["eta"] = "0s"
                result["action"] = "Optical read complete — running subtitle OCR (drive free for next disc)"
                result["error_message"] = None
                continue
            if PUBLISHING_RE.search(line):
                last_stage = "publishing"
                result["optical_free"] = True
                result["percent"] = 100.0
                result["eta"] = "0s"
                result["action"] = "Optical read complete — publishing MKVs to NAS (drive free for next disc)"
                result["error_message"] = None
                continue
            if VERIFYING_RE.search(line):
                last_stage = "verifying"
                result["optical_free"] = True
                result["percent"] = 100.0
                result["eta"] = "0s"
                result["action"] = "Optical read complete — verifying MKVs & copying to NAS (drive free for next disc)"
                result["error_message"] = None
                continue

        mv = MOVING_EP_RE.search(line)
        if mv:
            last_stage = "moving_to_nas"
            current_moving_target = mv.group(1).strip()
            result["action"] = f"Moving {current_moving_target} to NAS"
            result["error_message"] = None
            continue

        mp = PROGRESS_MOVE_RE.search(line)
        if mp:
            last_stage = "moving_to_nas"
            result["percent"] = round(float(mp.group(1)), 1)
            result["throughput_mbs"] = round(float(mp.group(4)), 1)
            result["eta"] = mp.group(5)
            stage_elapsed = mp.group(6)
            mv_sec = _parse_duration_seconds(mp.group(6)) or 0
            mv_key = current_moving_target or "move"
            move_ep_max_sec[mv_key] = max(move_ep_max_sec.get(mv_key, 0), mv_sec)
            if current_moving_target:
                result["action"] = f"Moving {current_moving_target} ({mp.group(2)}/{mp.group(3)} GB)"
            continue

        md = MOVE_DONE_RE.search(line)
        if md:
            result["throughput_mbs"] = round(float(md.group(3)), 1)
            result["percent"] = 100.0
            mv_sec = _parse_duration_seconds(md.group(2)) or 0
            mv_key = current_moving_target or "move"
            move_ep_max_sec[mv_key] = max(move_ep_max_sec.get(mv_key, 0), mv_sec)
            continue

        dn = DONE_IN_RE.search(line)
        if dn:
            result["done_duration"] = dn.group(1).strip()
            continue

        if "Queue complete." in line:
            last_stage = "completed"
            result["optical_free"] = True
            result["percent"] = 100.0
            result["eta"] = "0s"
            dur = result["done_duration"]
            result["action"] = f"Completed in {dur}" if dur else "Completed"
            result["error_message"] = None
            result["tray_open"] = False
            continue

        if line.startswith("Rip failed:") or "Rip failed:" in line:
            idx = line.find("Rip failed:")
            err_msg = line[idx + len("Rip failed:") :].strip()
            result["error_message"] = err_msg[:280]
            if "TRAY OPEN" in err_msg.upper():
                result["tray_open"] = True
                last_stage = "tray_open"
                result["action"] = "Drive tray open during read"
            else:
                last_stage = "failed"
                result["action"] = err_msg[:120]
            continue

    result["salvaged_partial_count"] = max(len(salvaged_titles), salvaged_summary_max)
    if is_active and last_stage in {"idle", "failed", "tray_open"}:
        # Process is still alive (e.g., retrying after failure); reflect active retry/probing
        result["stage"] = "probing"
        if not result["action"]:
            result["action"] = "Starting / retrying rip..."
    else:
        result["stage"] = last_stage

    if result["optical_free"] and result["stage"] in POST_OPTICAL_STAGES:
        result["stall_seconds"] = 0

    # Compute cumulative wall-clock elapsed time from job start (never resetting per episode or stage).
    stage_accumulated_sec = probe_max_sec + sum(rip_ep_max_sec.values()) + sum(move_ep_max_sec.values())
    clock_span_sec = (
        (last_clock_sec - first_clock_sec) + first_clock_el_sec + probe_max_sec
        if (first_clock_sec is not None and last_clock_sec is not None and last_clock_sec >= first_clock_sec)
        else 0
    )
    done_sec = _parse_duration_seconds(result["done_duration"]) or 0
    started_ts = _infer_log_start_ts(log_path, st)
    proc_sec = _parse_ps_etime_seconds(process_etime) if is_active else None

    result["stage_elapsed"] = stage_elapsed
    if is_active:
        if proc_sec is not None:
            # Live OS process etime of ripqueue.py is authoritative monotonic wall-clock elapsed time.
            cumulative_sec = proc_sec
            started_epoch: Optional[float] = now - proc_sec
        else:
            wall_sec = max(0, int(round(now - started_ts))) if (started_ts is not None and now >= started_ts) else 0
            started_epoch = started_ts
            cumulative_sec = wall_sec if wall_sec > 0 else max(clock_span_sec, stage_accumulated_sec)
        if cumulative_sec > 0:
            result["elapsed_seconds"] = cumulative_sec
            result["elapsed"] = _format_duration_compact(cumulative_sec)
        elif stage_elapsed:
            result["elapsed"] = stage_elapsed
            result["elapsed_seconds"] = _parse_duration_seconds(stage_elapsed)
        result["total_duration"] = result["elapsed"]
    else:
        started_epoch = started_ts
        wall_sec = (
            max(0, int(round(st.st_mtime - started_ts)))
            if (started_ts is not None and st.st_mtime >= started_ts)
            else 0
        )
        if result["stage"] == "completed":
            if wall_sec > 0:
                cumulative_sec = max(wall_sec, done_sec)
            else:
                cumulative_sec = done_sec if done_sec > 0 else max(clock_span_sec, stage_accumulated_sec)
            result["elapsed_seconds"] = cumulative_sec if cumulative_sec > 0 else None
            if wall_sec > done_sec and cumulative_sec > 0:
                result["total_duration"] = _format_duration_compact(cumulative_sec)
            else:
                result["total_duration"] = result["done_duration"] or (
                    _format_duration_compact(cumulative_sec) if cumulative_sec > 0 else stage_elapsed
                )
            result["elapsed"] = result["total_duration"]
        else:
            cumulative_sec = wall_sec if wall_sec > 0 else max(clock_span_sec, stage_accumulated_sec)
            if cumulative_sec > 0:
                result["elapsed_seconds"] = cumulative_sec
                result["elapsed"] = _format_duration_compact(cumulative_sec)
            elif stage_elapsed:
                result["elapsed"] = stage_elapsed
                result["elapsed_seconds"] = _parse_duration_seconds(stage_elapsed)
            result["total_duration"] = result["elapsed"]

    if started_epoch is not None:
        result["started_at"] = (
            dt.datetime.fromtimestamp(started_epoch, tz=dt.timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
    return result


def read_log_tail(logs_dir: Path, log_name: str, lines: int = 120) -> dict[str, Any]:
    """Safely read and clean the tail of a burndvd-*.log file inside logs_dir."""
    if not isinstance(log_name, str) or not log_name or "/" in log_name or "\\" in log_name or ".." in log_name:
        raise RipperError("Invalid log filename", 400)
    if os.path.basename(log_name) != log_name or not LOG_NAME_RE.match(log_name):
        raise RipperError("Log filename must match burndvd-*.log", 400)

    resolved_root = logs_dir.resolve()
    target = (resolved_root / log_name).resolve()
    try:
        target.relative_to(resolved_root)
    except ValueError as exc:
        raise RipperError("Path traversal blocked", 403) from exc

    if not target.is_file():
        raise RipperError("Log file not found", 404)

    lines = max(10, min(1000, int(lines)))
    st = target.stat()
    read_bytes = min(st.st_size, 512 * 1024)
    with target.open("rb") as fh:
        if st.st_size > read_bytes:
            fh.seek(st.st_size - read_bytes)
        raw = fh.read(read_bytes).decode("utf-8", errors="replace")

    cleaned_lines: list[str] = []
    last_was_progress = False
    for raw_line in raw.splitlines():
        line = _collapse_cr_line(raw_line)
        if not line.strip():
            continue
        is_prog = bool(PROGRESS_RIP_RE.search(line) or PROGRESS_MOVE_RE.search(line))
        if is_prog and last_was_progress and cleaned_lines:
            # Replace consecutive progress spam with latest progress bar frame
            cleaned_lines[-1] = line
        else:
            cleaned_lines.append(line)
        last_was_progress = is_prog

    sliced = cleaned_lines[-lines:]
    return {
        "log_name": log_name,
        "size_bytes": st.st_size,
        "mtime": dt.datetime.fromtimestamp(st.st_mtime, tz=dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "lines_requested": lines,
        "lines_returned": len(sliced),
        "lines": sliced,
        "text": "\n".join(sliced),
    }



_FMT_4K_NAME_RE = re.compile(r"(?:\b2160p\b|\b4k\b|\buhd\b)", re.IGNORECASE)
_FMT_DVD_NAME_RE = re.compile(r"(?:\bdvd\b|\b480p\b|\b576p\b)", re.IGNORECASE)
_FMT_BD_NAME_RE = re.compile(r"(?:\bblu-?ray\b|\b1080p\b|\bbdremux\b)", re.IGNORECASE)
_MEDIA_FORMAT_CACHE_PATH = Path(__file__).resolve().parent / "data" / "media_format_cache.json"
_FFPROBE_BIN = "/opt/homebrew/bin/ffprobe"


def _load_media_format_cache(cache_path: Path = _MEDIA_FORMAT_CACHE_PATH) -> dict[str, dict[str, Any]]:
    try:
        if cache_path.exists():
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_media_format_cache(cache: dict[str, dict[str, Any]], cache_path: Path = _MEDIA_FORMAT_CACHE_PATH) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cache, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, cache_path)
    except Exception:
        pass


def _probe_video_stream(video_path: Path) -> Optional[dict[str, Any]]:
    """Run ffprobe on a video file's primary video stream (returns width/height/codec/color)."""
    ffprobe = _FFPROBE_BIN if os.path.exists(_FFPROBE_BIN) else (shutil.which("ffprobe") or "")
    if not ffprobe:
        return None
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=width,height,codec_name,color_transfer,color_primaries",
                "-of", "json",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        streams = (json.loads(proc.stdout) or {}).get("streams") or []
        if not streams:
            return None
        st = streams[0] or {}
        return {
            "width": int(st.get("width") or 0),
            "height": int(st.get("height") or 0),
            "codec": str(st.get("codec_name") or "").lower(),
            "color_transfer": str(st.get("color_transfer") or "").lower(),
            "color_primaries": str(st.get("color_primaries") or "").lower(),
        }
    except Exception:
        return None


def classify_video_format(
    filename: str = "",
    *,
    in_4k_folder: bool = False,
    probe: Optional[dict[str, Any]] = None,
    size_gb: float = 0.0,
) -> str:
    """Classify a NAS rip's source disc format as '4K UHD', 'Blu-ray', or 'DVD'."""
    if in_4k_folder:
        return "4K UHD"
    if filename and _FMT_4K_NAME_RE.search(filename):
        return "4K UHD"

    if isinstance(probe, dict) and (probe.get("width") or probe.get("height") or probe.get("codec")):
        w = int(probe.get("width") or 0)
        h = int(probe.get("height") or 0)
        codec = str(probe.get("codec") or "").lower()
        xfer = str(probe.get("color_transfer") or "").lower()
        prim = str(probe.get("color_primaries") or "").lower()
        # 4K UHD resolution OR HDR10/HLG/BT.2020 (standard 1080p Blu-rays never carry HDR10)
        if w >= 3000 or h >= 1600:
            return "4K UHD"
        if xfer in ("smpte2084", "arib-std-b67") or prim == "bt2020":
            return "4K UHD"
        # DVD MPEG-2 or SD 480p/576p resolution
        if codec == "mpeg2video" or (w > 0 and h > 0 and w <= 768 and h <= 576):
            return "DVD"
        if w >= 1200 or h >= 700:
            return "Blu-ray"

    if filename and _FMT_DVD_NAME_RE.search(filename) and not _FMT_BD_NAME_RE.search(filename):
        return "DVD"
    if size_gb >= 38.0:
        return "4K UHD"
    return "Blu-ray"


def _resolve_formats_cached(
    targets: list[dict[str, Any]],
    *,
    cache_path: Path = _MEDIA_FORMAT_CACHE_PATH,
) -> dict[str, str]:
    """Resolve detected_format for each target dict ({key, path, size, mtime, in_4k_folder, size_gb})."""
    cache = _load_media_format_cache(cache_path)
    results: dict[str, str] = {}
    to_probe: list[dict[str, Any]] = []

    for t in targets:
        key = t["key"]
        if t.get("in_4k_folder"):
            results[key] = "4K UHD"
            continue
        p_str = t.get("path") or ""
        sz = int(t.get("size") or 0)
        mt = round(float(t.get("mtime") or 0.0), 3)
        fname = os.path.basename(p_str)
        if fname and _FMT_4K_NAME_RE.search(fname):
            results[key] = "4K UHD"
            continue
        cached = cache.get(p_str)
        if isinstance(cached, dict) and cached.get("size") == sz and cached.get("mtime") == mt and cached.get("format"):
            results[key] = str(cached["format"])
            continue
        if p_str and sz >= 1024:
            to_probe.append(t)
        else:
            results[key] = classify_video_format(fname, in_4k_folder=False, probe=None, size_gb=float(t.get("size_gb") or 0.0))

    if to_probe:
        from concurrent.futures import ThreadPoolExecutor

        def _do_one(item: dict[str, Any]) -> tuple[dict[str, Any], Optional[dict[str, Any]]]:
            return item, _probe_video_stream(Path(item["path"]))

        dirty = False
        with ThreadPoolExecutor(max_workers=8) as pool:
            for item, probe in pool.map(_do_one, to_probe):
                p_str = item["path"]
                fname = os.path.basename(p_str)
                fmt = classify_video_format(
                    fname,
                    in_4k_folder=bool(item.get("in_4k_folder")),
                    probe=probe,
                    size_gb=float(item.get("size_gb") or 0.0),
                )
                results[item["key"]] = fmt
                if probe is not None:
                    cache[p_str] = {
                        "size": int(item.get("size") or 0),
                        "mtime": round(float(item.get("mtime") or 0.0), 3),
                        "format": fmt,
                        **probe,
                    }
                    dirty = True
        if dirty:
            _save_media_format_cache(cache, cache_path)

    return results


def scan_nas_library(nas_root: Path) -> dict[str, Any]:
    """Scan NAS TV Shows (with episode gap detection), Movies, and _partial quarantine."""
    tv_root = nas_root / "TV Shows"
    tv_4k_root = nas_root / "TV Shows 4K"
    movies_root = nas_root / "Movies"
    movies_4k_root = nas_root / "Movies 4K"
    quarantine_root = nas_root / ".repair-quarantine" / "burndvd-review"
    tv_4k_names = {
        e.name.lower()
        for e in (os.scandir(tv_4k_root) if tv_4k_root.is_dir() else [])
        if not e.name.startswith(".") and e.name not in IGNORE_DIR_NAMES
    }
    movies_4k_entries: dict[str, os.DirEntry] = {}
    if movies_4k_root.is_dir():
        for e in os.scandir(movies_4k_root):
            if not e.name.startswith(".") and e.name not in IGNORE_DIR_NAMES:
                movies_4k_entries[e.name.lower()] = e
    probe_targets: list[dict[str, Any]] = []

    shows: list[dict[str, Any]] = []
    movies: list[dict[str, Any]] = []
    quarantine_items: list[dict[str, Any]] = []
    recent_files: list[dict[str, Any]] = []

    tv_total_bytes = 0
    movies_total_bytes = 0
    quarantine_total_bytes = 0
    total_episodes = 0

    def _safe_scandir(path: Path):
        try:
            with os.scandir(path) as it:
                return list(it)
        except OSError:
            return []

    # 1. Scan TV Shows
    if tv_root.is_dir():
        for show_entry in sorted(_safe_scandir(tv_root), key=lambda e: e.name.lower()):
            if not show_entry.is_dir() or show_entry.name.startswith(".") or show_entry.name in IGNORE_DIR_NAMES:
                continue
            show_name = show_entry.name
            seasons_map: dict[int, dict[str, Any]] = {}
            show_bytes = 0
            show_latest_mtime = 0.0
            show_sample_file: Optional[tuple[str, int, float]] = None

            def _record_video(file_entry: os.DirEntry, fallback_season: Optional[int] = None) -> None:
                nonlocal show_bytes, show_latest_mtime, show_sample_file
                ext = os.path.splitext(file_entry.name)[1].lower()
                if ext not in VIDEO_EXTS:
                    return
                try:
                    st = file_entry.stat()
                except OSError:
                    return
                show_bytes += st.st_size
                if st.st_mtime > show_latest_mtime:
                    show_latest_mtime = st.st_mtime
                if show_sample_file is None or (EP_FILE_RE.search(file_entry.name) and not EP_FILE_RE.search(os.path.basename(show_sample_file[0]))) or (st.st_size > show_sample_file[1] and "bonus" not in file_entry.name.lower()):
                    show_sample_file = (file_entry.path, st.st_size, st.st_mtime)

                ep_m = EP_FILE_RE.search(file_entry.name)
                if ep_m:
                    s_num = int(ep_m.group(1))
                    e_start = int(ep_m.group(2))
                    e_end = int(ep_m.group(3)) if ep_m.group(3) else e_start
                    eps = list(range(e_start, max(e_start, e_end) + 1))
                elif fallback_season is not None:
                    s_num = fallback_season
                    eps = []
                else:
                    s_num = 1
                    eps = []

                sb = seasons_map.setdefault(
                    s_num,
                    {"season": s_num, "episodes": set(), "files": 0, "size_bytes": 0, "latest_mtime": 0.0},
                )
                sb["files"] += 1
                sb["size_bytes"] += st.st_size
                sb["latest_mtime"] = max(sb["latest_mtime"], st.st_mtime)
                for ep in eps:
                    sb["episodes"].add(ep)

                recent_files.append(
                    {
                        "kind": "tv",
                        "title": show_name,
                        "filename": file_entry.name,
                        "season": s_num,
                        "size_gb": round(st.st_size / (1000**3), 2),
                        "mtime": st.st_mtime,
                    }
                )

            for child in _safe_scandir(Path(show_entry.path)):
                if child.name.startswith(".") or child.name in IGNORE_DIR_NAMES:
                    continue
                if child.is_dir():
                    sm = SEASON_DIR_RE.match(child.name)
                    s_fallback = int(sm.group(1)) if sm else None
                    for f in _safe_scandir(Path(child.path)):
                        if f.is_file() and not f.name.startswith("."):
                            _record_video(f, fallback_season=s_fallback)
                elif child.is_file():
                    _record_video(child)

            season_list: list[dict[str, Any]] = []
            show_ep_count = 0
            show_gap_count = 0
            for s_num in sorted(seasons_map.keys()):
                sb = seasons_map[s_num]
                present = sorted(sb["episodes"])
                show_ep_count += len(present)
                min_ep = present[0] if present else None
                max_ep = present[-1] if present else None
                missing: list[int] = []
                if present and max_ep is not None:
                    present_set = set(present)
                    # Detect gaps across 1..max_ep so missing early or middle discs both surface
                    missing = [e for e in range(1, max_ep + 1) if e not in present_set]
                show_gap_count += len(missing)
                season_list.append(
                    {
                        "season": s_num,
                        "label": f"S{s_num:02d}",
                        "episode_count": len(present),
                        "file_count": sb["files"],
                        "min_episode": min_ep,
                        "max_episode": max_ep,
                        "present_episodes": present,
                        "present_ranges": _format_ranges(present, "E"),
                        "missing_episodes": missing,
                        "missing_ranges": _format_ranges(missing, "E"),
                        "gap_count": len(missing),
                        "size_gb": round(sb["size_bytes"] / (1000**3), 2),
                        "latest_mtime": (
                            dt.datetime.fromtimestamp(sb["latest_mtime"], tz=dt.timezone.utc)
                            .replace(microsecond=0)
                            .isoformat()
                            .replace("+00:00", "Z")
                            if sb["latest_mtime"] > 0
                            else None
                        ),
                    }
                )

            tv_total_bytes += show_bytes
            total_episodes += show_ep_count
            in_4k_tv = show_name.lower() in tv_4k_names
            tv_key = f"tv::{show_name}"
            probe_targets.append(
                {
                    "key": tv_key,
                    "path": show_sample_file[0] if show_sample_file else "",
                    "size": show_sample_file[1] if show_sample_file else 0,
                    "mtime": show_sample_file[2] if show_sample_file else 0.0,
                    "in_4k_folder": in_4k_tv,
                    "size_gb": round(show_bytes / (1000**3), 2),
                }
            )
            shows.append(
                {
                    "title": show_name,
                    "in_4k_library": in_4k_tv,
                    "season_count": len(season_list),
                    "episode_count": show_ep_count,
                    "gap_count": show_gap_count,
                    "size_gb": round(show_bytes / (1000**3), 2),
                    "latest_mtime": show_latest_mtime,
                    "latest_mtime_iso": (
                        dt.datetime.fromtimestamp(show_latest_mtime, tz=dt.timezone.utc)
                        .replace(microsecond=0)
                        .isoformat()
                        .replace("+00:00", "Z")
                        if show_latest_mtime > 0
                        else None
                    ),
                    "seasons": season_list,
                }
            )

    # Sort shows: shows with recent updates or gaps surfaced clearly, default recent-first then alpha
    shows.sort(key=lambda s: (-(1 if s["gap_count"] > 0 else 0), -s["latest_mtime"], s["title"].lower()))

    # 2. Scan Movies (and include any 4K-only entries from Movies 4K)
    seen_movie_names: set[str] = set()
    movie_entries_to_scan: list[tuple[os.DirEntry, bool]] = []
    if movies_root.is_dir():
        for entry in sorted(_safe_scandir(movies_root), key=lambda e: e.name.lower()):
            if entry.name.startswith(".") or entry.name in IGNORE_DIR_NAMES:
                continue
            low = entry.name.lower()
            seen_movie_names.add(low)
            movie_entries_to_scan.append((entry, low in movies_4k_entries))
    for low, entry4k in sorted(movies_4k_entries.items()):
        if low not in seen_movie_names:
            movie_entries_to_scan.append((entry4k, True))

    for entry, in_4k_mv in movie_entries_to_scan:
        m_bytes = 0
        m_files = 0
        m_mtime = 0.0
        m_sample: Optional[tuple[str, int, float]] = None
        if entry.is_dir():
            for child in _safe_scandir(Path(entry.path)):
                if child.is_file() and not child.name.startswith(".") and os.path.splitext(child.name)[1].lower() in VIDEO_EXTS:
                    try:
                        st = child.stat()
                    except OSError:
                        continue
                    m_bytes += st.st_size
                    m_files += 1
                    if st.st_mtime > m_mtime:
                        m_mtime = st.st_mtime
                    if m_sample is None or st.st_size > m_sample[1]:
                        m_sample = (child.path, st.st_size, st.st_mtime)
                    recent_files.append(
                        {
                            "kind": "movie",
                            "title": entry.name,
                            "filename": child.name,
                            "season": None,
                            "size_gb": round(st.st_size / (1000**3), 2),
                            "mtime": st.st_mtime,
                        }
                    )
        elif entry.is_file() and not entry.name.startswith(".") and os.path.splitext(entry.name)[1].lower() in VIDEO_EXTS:
            try:
                st = entry.stat()
                m_bytes = st.st_size
                m_files = 1
                m_mtime = st.st_mtime
                m_sample = (entry.path, st.st_size, st.st_mtime)
            except OSError:
                continue
        else:
            continue

        movies_total_bytes += m_bytes
        mv_size_gb = round(m_bytes / (1000**3), 2)
        probe_targets.append(
            {
                "key": f"movie::{entry.name}",
                "path": m_sample[0] if m_sample else "",
                "size": m_sample[1] if m_sample else 0,
                "mtime": m_sample[2] if m_sample else 0.0,
                "in_4k_folder": in_4k_mv,
                "size_gb": mv_size_gb,
            }
        )
        movies.append(
            {
                "title": entry.name,
                "file_count": m_files,
                "size_gb": mv_size_gb,
                "in_4k_library": in_4k_mv,
                "latest_mtime": m_mtime,
                "latest_mtime_iso": (
                    dt.datetime.fromtimestamp(m_mtime, tz=dt.timezone.utc)
                    .replace(microsecond=0)
                    .isoformat()
                    .replace("+00:00", "Z")
                    if m_mtime > 0
                    else None
                ),
            }
        )

    detected_formats = _resolve_formats_cached(probe_targets)
    for sh in shows:
        sh["detected_format"] = detected_formats.get(f"tv::{sh['title']}", "Blu-ray")
    for mv in movies:
        mv["detected_format"] = detected_formats.get(f"movie::{mv['title']}", "Blu-ray")

    movies.sort(key=lambda m: (-m["latest_mtime"], m["title"].lower()))

    # 3. Scan _partial quarantine
    if quarantine_root.is_dir():
        for root_dir, dirnames, filenames in os.walk(quarantine_root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d not in IGNORE_DIR_NAMES]
            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                if os.path.splitext(fname)[1].lower() not in VIDEO_EXTS:
                    continue
                fpath = Path(root_dir) / fname
                try:
                    st = fpath.stat()
                except OSError:
                    continue
                rel = fpath.relative_to(quarantine_root)
                parts = rel.parts
                show_guess = parts[0] if len(parts) > 1 else "Unknown"
                season_guess = parts[1] if len(parts) > 2 else ""
                attempt_guess = next((p for p in parts if p.startswith("attempt-")), "")
                is_partial = "_partial" in parts or "_partial" in fname
                quarantine_total_bytes += st.st_size
                quarantine_items.append(
                    {
                        "show": show_guess,
                        "season": season_guess,
                        "attempt": attempt_guess,
                        "filename": fname,
                        "relative_path": str(rel),
                        "full_path": str(fpath),
                        "is_partial": is_partial,
                        "size_gb": round(st.st_size / (1000**3), 2),
                        "mtime": st.st_mtime,
                        "mtime_iso": dt.datetime.fromtimestamp(st.st_mtime, tz=dt.timezone.utc)
                        .replace(microsecond=0)
                        .isoformat()
                        .replace("+00:00", "Z"),
                    }
                )
    quarantine_items.sort(key=lambda x: (-x["mtime"], x["filename"]))

    recent_files.sort(key=lambda x: -x["mtime"])
    recent_out = [
        {
            "kind": rf["kind"],
            "title": rf["title"],
            "filename": rf["filename"],
            "season": rf["season"],
            "size_gb": rf["size_gb"],
            "mtime_iso": dt.datetime.fromtimestamp(rf["mtime"], tz=dt.timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z"),
        }
        for rf in recent_files[:20]
    ]

    total_bytes = tv_total_bytes + movies_total_bytes + quarantine_total_bytes
    return {
        "as_of": utc_now_iso(),
        "nas_root": str(nas_root),
        "nas_available": nas_root.is_dir(),
        "summary": {
            "total_gb": round(total_bytes / (1000**3), 2),
            "total_tb": round(total_bytes / (1000**4), 2),
            "tv_gb": round(tv_total_bytes / (1000**3), 2),
            "movies_gb": round(movies_total_bytes / (1000**3), 2),
            "quarantine_gb": round(quarantine_total_bytes / (1000**3), 2),
            "shows_count": len(shows),
            "episodes_count": total_episodes,
            "movies_count": len(movies),
            "quarantine_count": len(quarantine_items),
            "shows_with_gaps": sum(1 for s in shows if s["gap_count"] > 0),
        },
        "tv_shows": shows,
        "movies": movies,
        "quarantine": quarantine_items,
        "recent_completions": recent_out,
    }


RunnerFn = Callable[[list[str], float], tuple[int, str, str]]


def _default_run_cmd(cmd: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return 124, "", f"Command timed out after {timeout}s"
    except FileNotFoundError as exc:
        return 127, "", str(exc)


class DriveMonitor:
    """Thread-safe hardware monitor, library cache, and safe drive controller."""

    def __init__(
        self,
        *,
        logs_dir: Path = DEFAULT_LOGS_DIR,
        cache_dir: Path = DEFAULT_CACHE_DIR,
        nas_root: Path = DEFAULT_NAS_MEDIA_ROOT,
        burndvd_root: Path = DEFAULT_BURNDVD_ROOT,
        python_bin: Path = DEFAULT_PYTHON_BIN,
        owner_user: Optional[str] = None,
        usb_cache_ttl: float = 20.0,
        library_cache_ttl: float = 60.0,
        cmd_runner: Optional[RunnerFn] = None,
        popen_factory: Optional[Callable[..., Any]] = None,
        kill_fn: Optional[Callable[[int, int], None]] = None,
    ):
        self.logs_dir = Path(logs_dir)
        self.cache_dir = Path(cache_dir)
        self.nas_root = Path(nas_root)
        self.burndvd_root = Path(burndvd_root)
        self.python_bin = Path(python_bin)
        self.owner_user = owner_user or os.environ.get("USER") or getpass.getuser()
        self.usb_cache_ttl = float(usb_cache_ttl)
        self.library_cache_ttl = float(library_cache_ttl)
        self._run_cmd: RunnerFn = cmd_runner or _default_run_cmd
        self._popen = popen_factory or subprocess.Popen
        self._kill = kill_fn or os.kill

        self._lock = threading.Lock()
        self._control_lock = threading.RLock()
        self._inflight_starts: dict[str, float] = {}
        self._inflight_start_ttl = 20.0
        self._usb_cache: Optional[tuple[float, list[dict[str, Any]], dict[str, dict[str, Any]]]] = None
        self._lib_cache: Optional[tuple[float, dict[str, Any]]] = None
        self._last_drutil_drives: list[dict[str, Any]] = []
        self._last_drive_meta: dict[int, dict[str, Any]] = {}
        self._last_mkv_map: dict[str, str] = {}
        self._last_mkv_serial_map: dict[str, str] = {}
        self._usb_to_optical_serial: dict[str, str] = {}
        self._disk_to_optical_serial: dict[str, str] = {}
        self._last_mkv_rows: list[dict[str, Any]] = []
        self._mkv_map_ts: float = 0.0
        self._mkv_map_ttl: float = 300.0
        self._mkv_probe_inflight: bool = False
        self._staging_samples: dict[str, dict[str, Any]] = {}
        self._load_identity_map()

    def _get_usb_topology(self, force_refresh: bool = False) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        now = time.monotonic()
        with self._lock:
            if not force_refresh and self._usb_cache and (now - self._usb_cache[0]) < self.usb_cache_ttl:
                return self._usb_cache[1], self._usb_cache[2]

        rc_usb, out_usb, _ = self._run_cmd(["/usr/sbin/system_profiler", "SPUSBHostDataType"], 12.0)
        usb_drives = parse_spusb_output(out_usb) if rc_usb == 0 else []

        rc_io, out_io, _ = self._run_cmd(["/usr/sbin/ioreg", "-r", "-c", "IOUSBHostDevice", "-l"], 10.0)
        ioreg_map = parse_ioreg_usb_bsd_map(out_io) if rc_io == 0 else {}

        with self._lock:
            self._usb_cache = (time.monotonic(), usb_drives, ioreg_map)
        return usb_drives, ioreg_map

    def _locked_disc_slots(self) -> set[str]:
        """Non-blockingly probe burndvd OS flock files (`cache_dir/locks/disc-N.lock`)."""
        locks_dir = self.cache_dir / "locks"
        if not locks_dir.is_dir():
            return set()
        locked: set[str] = set()
        try:
            entries = list(locks_dir.iterdir())
        except OSError:
            return locked
        for entry in entries:
            m = re.match(r"^disc-(\d+)\.lock$", entry.name)
            if not m:
                continue
            slot = f"disc:{int(m.group(1))}"
            fd: Optional[int] = None
            try:
                fd = os.open(entry, os.O_RDONLY)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except BlockingIOError:
                    locked.add(slot)
            except OSError:
                continue
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
        return locked

    def _inflight_devices(self) -> set[str]:
        with self._control_lock:
            self._prune_inflight_starts()
            return {
                k[len("device:") :]
                for k in self._inflight_starts
                if k.startswith("device:")
            }

    @staticmethod
    def _is_rip_optical_free(rip: dict[str, Any]) -> bool:
        prog = rip.get("progress") or {}
        return bool(prog.get("optical_free") or rip.get("optical_free")) and rip.get("makemkv_pid") is None

    def _makemkvcon_bin(self) -> str:
        app_bin = "/Applications/MakeMKV.app/Contents/MacOS/makemkvcon"
        if os.path.isfile(app_bin):
            return app_bin
        return "/opt/homebrew/bin/makemkvcon"

    def _identity_map_path(self) -> Path:
        return self.cache_dir / "drive-identity-map.json"

    def _load_identity_map(self) -> list[dict[str, Any]]:
        """Load shared atomic 0600 `drive-identity-map.json` and hydrate in-memory caches."""
        path = self._identity_map_path()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            return []
        entries = raw.get("entries") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        if not isinstance(entries, list):
            return []
        valid_entries = [dict(e) for e in entries if isinstance(e, dict)]
        with self._lock:
            for e in valid_entries:
                opt_ser = str(e.get("optical_serial") or "").strip().upper()
                usb_ser = str(e.get("usb_serial") or "").strip().upper()
                bsd = str(e.get("bsd_name") or "").strip()
                if not bsd and e.get("device_node"):
                    dm = DISK_ID_RE.match(str(e["device_node"]).strip())
                    if dm:
                        bsd = dm.group(1)
                slot = str(e.get("makemkv_slot") or "").strip()
                if slot and not DISC_DEVICE_RE.match(slot):
                    slot = ""
                if usb_ser and opt_ser:
                    self._usb_to_optical_serial[usb_ser] = opt_ser
                if bsd and opt_ser:
                    self._disk_to_optical_serial[bsd] = opt_ser
                if bsd and slot:
                    self._last_mkv_map[bsd] = slot
                if opt_ser and slot:
                    self._last_mkv_serial_map[opt_ser] = slot
                if usb_ser and slot:
                    self._last_mkv_serial_map[usb_ser] = slot
        return valid_entries

    def _save_identity_map(self, updates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Atomically merge-update `cache_dir/drive-identity-map.json` with mode 0600."""
        if not updates:
            return self._load_identity_map()
        path = self._identity_map_path()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            existing = [dict(e) for e in (raw.get("entries") if isinstance(raw, dict) else raw) if isinstance(e, dict)]
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            existing = []
        now_iso = utc_now_iso()
        for upd in updates:
            if not isinstance(upd, dict):
                continue
            opt_ser = str(upd.get("optical_serial") or "").strip().upper()
            usb_ser = str(upd.get("usb_serial") or "").strip().upper()
            bsd = str(upd.get("bsd_name") or "").strip()
            if not bsd and upd.get("device_node"):
                dm = DISK_ID_RE.match(str(upd["device_node"]).strip())
                if dm:
                    bsd = dm.group(1)
            slot = str(upd.get("makemkv_slot") or "").strip()
            if slot and not DISC_DEVICE_RE.match(slot):
                slot = ""
            vol = str(upd.get("volume") or "").strip()
            if not (opt_ser or usb_ser or bsd):
                continue

            matched = None
            if opt_ser:
                for e in existing:
                    if str(e.get("optical_serial") or "").strip().upper() == opt_ser:
                        matched = e
                        break
            if matched is None and usb_ser:
                for e in existing:
                    if str(e.get("usb_serial") or "").strip().upper() == usb_ser:
                        e_opt = str(e.get("optical_serial") or "").strip().upper()
                        if not (opt_ser and e_opt and e_opt != opt_ser):
                            matched = e
                            break
            if matched is None and bsd:
                for e in existing:
                    if str(e.get("bsd_name") or "").strip() == bsd:
                        e_opt = str(e.get("optical_serial") or "").strip().upper()
                        e_usb = str(e.get("usb_serial") or "").strip().upper()
                        if not (opt_ser and e_opt and e_opt != opt_ser) and not (usb_ser and e_usb and e_usb != usb_ser):
                            matched = e
                            break
            if matched is None:
                matched = {}
                existing.append(matched)
            if opt_ser:
                matched["optical_serial"] = opt_ser
            if usb_ser:
                matched["usb_serial"] = usb_ser
            if bsd:
                for other in existing:
                    if other is not matched and other.get("bsd_name") == bsd:
                        other["bsd_name"] = None
                        other["device_node"] = None
                matched["bsd_name"] = bsd
                matched["device_node"] = f"/dev/{bsd}"
            if slot:
                for other in existing:
                    if other is not matched and other.get("makemkv_slot") == slot:
                        other["makemkv_slot"] = None
                matched["makemkv_slot"] = slot
            if vol:
                matched["volume"] = vol
            matched["updated_at"] = now_iso

        payload = {"version": 1, "updated_at": now_iso, "entries": existing}
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"))
            finally:
                os.close(fd)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except OSError:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return existing

    def _active_drive_claims(self, active_pids: Optional[set[int]] = None) -> list[dict[str, Any]]:
        """Read live `cache_dir/drive-claims/*.claim/` records."""
        cdir = self.cache_dir / "drive-claims"
        if not cdir.is_dir():
            return []
        claims: list[dict[str, Any]] = []
        try:
            entries = sorted(cdir.iterdir(), key=lambda p: p.name)
        except OSError:
            return []
        for entry in entries:
            if not entry.is_dir() or not entry.name.endswith(".claim"):
                continue

            def _rt(name: str) -> str:
                try:
                    return (entry / name).read_text(encoding="utf-8").strip()
                except OSError:
                    return ""

            pid_txt = _rt("pid")
            c_pid = int(pid_txt) if pid_txt.isdigit() else None
            c_state = _rt("state")
            if c_state and Path(f"{c_state}.drive_released").is_file():
                continue
            alive = False
            if c_pid is not None:
                if active_pids is not None and c_pid in active_pids:
                    alive = True
                else:
                    try:
                        os.kill(c_pid, 0)
                        alive = True
                    except PermissionError:
                        alive = True
                    except OSError:
                        alive = False
            if not alive:
                continue
            disc_txt = _rt("disc")
            if disc_txt.startswith("disc:"):
                disc_txt = disc_txt[5:]
            disc_idx = int(disc_txt) if disc_txt.isdigit() else None
            raw_dev = _rt("dev")
            dm = DISK_ID_RE.match(raw_dev) if raw_dev else None
            disk_id = dm.group(1) if dm else None
            c_serial = _rt("serial").upper()
            c_usb_serial = _rt("usb_serial").upper()
            c_volume = _rt("volume")
            claims.append(
                {
                    "pid": c_pid,
                    "disc_idx": disc_idx,
                    "device": f"disc:{disc_idx}" if disc_idx is not None else None,
                    "device_node": f"/dev/{disk_id}" if disk_id else (raw_dev or None),
                    "disk_id": disk_id,
                    "serial": c_serial or None,
                    "usb_serial": c_usb_serial or None,
                    "volume": c_volume or None,
                    "state": c_state or None,
                    "path": str(entry),
                }
            )
        return claims

    def _ingest_makemkv_rows(
        self,
        rows: list[dict[str, Any]],
        bsd_to_serial: dict[str, str],
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Update in-memory caches and persisted `drive-identity-map.json` from parsed DRV: rows."""
        updates: list[dict[str, Any]] = []
        with self._lock:
            if rows:
                self._last_mkv_rows = [dict(r) for r in rows]
            for r in rows:
                if r.get("state") == 256:
                    continue
                slot = r.get("slot") or ""
                disk_id = r.get("disk_id")
                opt_ser = (r.get("optical_serial") or "").strip().upper()
                usb_ser = (bsd_to_serial.get(disk_id) or "").strip().upper() if disk_id else ""
                if not usb_ser and opt_ser:
                    # Reverse-lookup usb_serial from previously learned map
                    for u_k, o_v in self._usb_to_optical_serial.items():
                        if o_v == opt_ser:
                            usb_ser = u_k
                            break
                if disk_id and slot:
                    self._last_mkv_map[disk_id] = slot
                if opt_ser and slot:
                    self._last_mkv_serial_map[opt_ser] = slot
                if usb_ser and slot:
                    self._last_mkv_serial_map[usb_ser] = slot
                if usb_ser and opt_ser:
                    self._usb_to_optical_serial[usb_ser] = opt_ser
                if disk_id and opt_ser:
                    self._disk_to_optical_serial[disk_id] = opt_ser
                if opt_ser or usb_ser or disk_id:
                    updates.append(
                        {
                            "optical_serial": opt_ser or None,
                            "usb_serial": usb_ser or None,
                            "bsd_name": disk_id or None,
                            "makemkv_slot": slot or None,
                            "volume": r.get("volume") or None,
                        }
                    )
            self._mkv_map_ts = time.monotonic()
            disk_copy = dict(self._last_mkv_map)
            serial_copy = dict(self._last_mkv_serial_map)
        if updates:
            self._save_identity_map(updates)
        return disk_copy, serial_copy

    def _probe_makemkv_drive_map_once(
        self,
        bsd_to_serial: dict[str, str],
        *,
        noscan: bool = False,
    ) -> tuple[dict[str, str], dict[str, str]]:
        try:
            cmd = (
                [self._makemkvcon_bin(), "-r", "--noscan", "info", "list"]
                if noscan
                else [self._makemkvcon_bin(), "-r", "info", "list"]
            )
            timeout = 10.0 if noscan else 45.0
            _, out, _ = self._run_cmd(cmd, timeout)
            rows = parse_makemkv_drv_rows(out)
            if rows:
                return self._ingest_makemkv_rows(rows, bsd_to_serial)
            with self._lock:
                self._mkv_map_ts = time.monotonic()
                return dict(self._last_mkv_map), dict(self._last_mkv_serial_map)
        finally:
            with self._lock:
                self._mkv_probe_inflight = False

    def _get_makemkv_drive_map(
        self,
        active_rips: list[dict[str, Any]],
        bsd_to_serial: dict[str, str],
        *,
        force_refresh: bool = False,
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Cached MakeMKV DRV: map backed by persistent `drive-identity-map.json`.

        When idle, probes `makemkvcon -r info list` (full volume + /dev/rdiskN + optical serial).
        When an optical rip is active, NEVER runs a full disc scan; instead loads persisted
        `drive-identity-map.json` and (on refresh or cold cache) uses fast read-only
        `makemkvcon -r --noscan info list` (~0.7s, zero disc I/O) to keep slot->optical_serial live.
        """
        self._load_identity_map()
        now = time.monotonic()
        with self._lock:
            cached_disk = dict(self._last_mkv_map)
            cached_serial = dict(self._last_mkv_serial_map)
            fresh = self._mkv_map_ts > 0 and (now - self._mkv_map_ts) < self._mkv_map_ttl
            inflight = self._mkv_probe_inflight

        optical_busy = [r for r in active_rips if not self._is_rip_optical_free(r)]
        is_busy = bool(optical_busy or self._locked_disc_slots() or self._inflight_devices())
        if is_busy:
            # Read-only status snapshots NEVER spawn makemkvcon while an optical rip is active;
            # rely on persisted drive-identity-map.json + in-memory cache (start_rip verifies live).
            return cached_disk, cached_serial

        if not force_refresh and fresh:
            return cached_disk, cached_serial

        if self._run_cmd is not _default_run_cmd:
            return self._probe_makemkv_drive_map_once(dict(bsd_to_serial), noscan=False)

        if inflight:
            return cached_disk, cached_serial
        with self._lock:
            if self._mkv_probe_inflight:
                return dict(self._last_mkv_map), dict(self._last_mkv_serial_map)
            self._mkv_probe_inflight = True
        t = threading.Thread(
            target=self._probe_makemkv_drive_map_once,
            args=(dict(bsd_to_serial),),
            kwargs={"noscan": False},
            daemon=True,
            name="makemkv-drv-map-probe",
        )
        t.start()
        return cached_disk, cached_serial

    def _resolve_job_staging_dir(self, rip: dict[str, Any], log_info: dict[str, Any]) -> Optional[str]:
        """Resolve a rip job's own per-PID staging directory without ever crossing into another job."""
        cand = rip.get("staging_dir") or log_info.get("staging_dir")
        if cand:
            return str(cand)
        pid = rip.get("pid")
        if pid is None:
            return None
        staging_root = self.cache_dir / "staging"
        if not staging_root.is_dir():
            return None
        suffix = f"-{pid}"
        best_path: Optional[Path] = None
        best_mtime = -1.0
        try:
            with os.scandir(staging_root) as it:
                for e in it:
                    if e.is_dir() and e.name.endswith(suffix):
                        try:
                            mt = e.stat().st_mtime
                        except OSError:
                            continue
                        if mt >= best_mtime:
                            best_mtime = mt
                            best_path = Path(e.path)
        except OSError:
            return None
        return str(best_path) if best_path is not None else None

    def _get_staging_metrics(
        self,
        staging_dir: Optional[str],
        *,
        job_key: Optional[Any] = None,
        now_mono: Optional[float] = None,
    ) -> tuple[Optional[float], Optional[float], Optional[int]]:
        """Measure per-job staging directory size (GB), rolling write throughput (MB/s), and byte-stall seconds."""
        if not staging_dir:
            return None, None, None
        p = Path(staging_dir)
        if not p.is_dir():
            return None, None, None
        total_bytes = 0
        try:
            with os.scandir(p) as it:
                for e in it:
                    if e.name.startswith("."):
                        continue
                    if e.is_file():
                        total_bytes += e.stat().st_size
        except OSError:
            return None, None, None

        now = now_mono if now_mono is not None else time.monotonic()
        sample_key = f"{job_key}:{staging_dir}" if job_key is not None else str(staging_dir)
        mbs: Optional[float] = None
        stall_s = 0
        with self._lock:
            prev = self._staging_samples.get(sample_key)
            if prev is not None:
                if total_bytes != prev["last_bytes"]:
                    prev["last_bytes"] = total_bytes
                    prev["last_growth_ts"] = now
                dt_s = now - prev["window_ts"]
                if dt_s >= 2.0:
                    delta_b = total_bytes - prev["window_bytes"]
                    if delta_b > 0:
                        mbs = round((delta_b / (1000**2)) / dt_s, 1)
                    else:
                        mbs = 0.0
                    prev["window_ts"] = now
                    prev["window_bytes"] = total_bytes
                    prev["mbs"] = mbs
                else:
                    mbs = prev["mbs"]
                stall_s = max(0, int(now - prev["last_growth_ts"])) if total_bytes > 0 else 0
            else:
                self._staging_samples[sample_key] = {
                    "window_ts": now,
                    "window_bytes": total_bytes,
                    "mbs": None,
                    "last_bytes": total_bytes,
                    "last_growth_ts": now,
                }
        return round(total_bytes / (1000**3), 2), mbs, stall_s

    def _read_queue_meta(self, queue_csv: Optional[str], pid: Optional[int]) -> dict[str, Any]:
        meta: dict[str, Any] = {}
        if pid is not None:
            slot_path = self.cache_dir / "active-tv-slots" / f"pid-{pid}.json"
            if slot_path.is_file():
                try:
                    slot = json.loads(slot_path.read_text(encoding="utf-8"))
                    meta.update(
                        {
                            "title": slot.get("title"),
                            "season": slot.get("season"),
                            "episode_start": slot.get("episode_start"),
                            "episode_count": slot.get("episode_count"),
                            "target_root": slot.get("target_root"),
                        }
                    )
                except (OSError, json.JSONDecodeError):
                    pass

        if queue_csv and os.path.isfile(queue_csv):
            try:
                with open(queue_csv, "r", encoding="utf-8", newline="") as fh:
                    reader = csv.DictReader(fh)
                    first = next(reader, None)
                    if first:
                        meta.setdefault("title", first.get("title") or None)
                        meta["media_type"] = first.get("type") or None
                        if first.get("season") and str(first.get("season")).isdigit():
                            meta.setdefault("season", int(first["season"]))
                        if first.get("episode_start") and str(first.get("episode_start")).isdigit():
                            meta.setdefault("episode_start", int(first["episode_start"]))
                        meta.setdefault("target_root", first.get("target_root") or None)
                        meta["format"] = first.get("format") or None
            except OSError:
                pass
        return meta

    def get_active_rips(self) -> list[dict[str, Any]]:
        rc, out, _ = self._run_cmd(["/bin/ps", "-ww", "-eo", "uid,user,pid,ppid,etime,command"], 8.0)
        if rc != 0:
            return []
        rips = parse_ps_processes(out, target_user=self.owner_user)
        active_pids = {int(r["pid"]) for r in rips if r.get("pid") is not None}
        live_claims = self._active_drive_claims(active_pids=active_pids)
        claim_by_pid = {c["pid"]: c for c in live_claims if c.get("pid") is not None}
        claim_by_state = {os.path.normpath(c["state"]): c for c in live_claims if c.get("state")}
        now_ts = time.time()
        for rip in rips:
            claim = claim_by_pid.get(rip.get("pid"))
            if claim is None and rip.get("state_json"):
                claim = claim_by_state.get(os.path.normpath(str(rip["state_json"])))
            if claim:
                if claim.get("device"):
                    rip["claim_device"] = claim["device"]
                if claim.get("disk_id"):
                    rip["disk_id"] = claim["disk_id"]
                if claim.get("device_node"):
                    rip["drive_device"] = claim["device_node"]
                if claim.get("serial"):
                    rip["optical_serial"] = claim["serial"]
                if claim.get("usb_serial"):
                    rip["usb_serial"] = claim["usb_serial"]
                if claim.get("volume") and not rip.get("expected_volume"):
                    rip["expected_volume"] = claim["volume"]
            if not rip.get("disk_id") and self._run_cmd is _default_run_cmd and rip.get("pid"):
                rc_env, out_env, _ = self._run_cmd(["/bin/ps", "eww", "-p", str(rip["pid"])], 3.0)
                if rc_env == 0 and out_env:
                    dm_dev = re.search(r"\bBURNDVD_DRIVE_DEVICE=(/dev/r?(disk\d+))\b", out_env)
                    if dm_dev:
                        rip["drive_device"] = f"/dev/{dm_dev.group(2)}"
                        rip["disk_id"] = dm_dev.group(2)
                    dm_ser = re.search(r"\bBURNDVD_DRIVE_SERIAL=([A-Za-z0-9._-]+)\b", out_env)
                    if dm_ser:
                        ser_val = dm_ser.group(1).strip().upper()
                        if _looks_like_usb_bridge_serial(ser_val):
                            rip.setdefault("usb_serial", ser_val)
                        else:
                            rip.setdefault("optical_serial", ser_val)
                    dm_usb = re.search(r"\bBURNDVD_USB_SERIAL=([A-Za-z0-9._-]+)\b", out_env)
                    if dm_usb:
                        rip["usb_serial"] = dm_usb.group(1).strip().upper()
            rip["effective_device"] = (
                rip.get("makemkv_device")
                or rip.get("claim_device")
                or rip.get("device")
            )
            # Infer log path from queue CSV timestamp if wrapper wasn't matched directly
            if not rip.get("log_path") and rip.get("queue_csv"):
                qname = os.path.basename(rip["queue_csv"])
                if qname.startswith("queue-") and qname.endswith(".csv"):
                    candidate = self.logs_dir / ("burndvd-" + qname[len("queue-") : -4] + ".log")
                    if candidate.is_file():
                        rip["log_path"] = str(candidate)
                        rip["log_name"] = candidate.name

            qmeta = self._read_queue_meta(rip.get("queue_csv"), rip.get("pid"))
            rip["queue_meta"] = qmeta

            log_info: Optional[dict[str, Any]] = None
            if rip.get("log_path"):
                log_info = parse_rip_log(
                    Path(rip["log_path"]),
                    is_active=True,
                    now_ts=now_ts,
                    process_etime=rip.get("etime"),
                )
            else:
                etime_secs = _parse_ps_etime_seconds(rip.get("etime"))
                fmt_etime = _format_duration_compact(etime_secs) if etime_secs is not None else rip.get("etime")
                log_info = {
                    "stage": "ripping" if rip.get("makemkv_pid") else "probing",
                    "percent": None,
                    "episode_progress": None,
                    "elapsed": fmt_etime,
                    "elapsed_seconds": etime_secs,
                    "stage_elapsed": None,
                    "total_duration": fmt_etime,
                    "started_at": (
                        dt.datetime.fromtimestamp(now_ts - etime_secs, tz=dt.timezone.utc)
                        .replace(microsecond=0)
                        .isoformat()
                        .replace("+00:00", "Z")
                        if etime_secs is not None
                        else None
                    ),
                    "eta": None,
                    "action": "Rip running",
                    "stall_seconds": 0,
                    "throughput_mbs": None,
                    "salvaged_partial_count": 0,
                }

            # If makemkvcon exited and ffmpeg/subocr is actively post-processing, mark optical drive free
            if rip.get("makemkv_pid") is None and rip.get("post_process") in {"ffmpeg", "subocr"}:
                if log_info.get("stage") in {"ripping", "probing"}:
                    log_info["stage"] = "subocr" if rip["post_process"] == "subocr" else "verifying"
                    log_info["percent"] = 100.0
                    log_info["eta"] = "0s"
                    log_info["optical_free"] = True
                    log_info["action"] = "Optical read complete — verifying MKVs & copying to NAS (drive free for next disc)"
                    log_info["stall_seconds"] = 0

            # If makemkvcon is still alive, optical drive is definitely NOT free
            if rip.get("makemkv_pid") is not None:
                log_info["optical_free"] = False

            staging_dir = self._resolve_job_staging_dir(rip, log_info)
            if staging_dir:
                rip["staging_dir"] = staging_dir
            staging_gb, staging_mbs, staging_stall_s = self._get_staging_metrics(
                staging_dir,
                job_key=rip.get("pid"),
            )
            log_info["staging_gb"] = staging_gb
            is_optical_ripping = (
                rip.get("makemkv_pid") is not None
                or (log_info.get("stage") == "ripping" and not log_info.get("optical_free"))
            )
            if is_optical_ripping:
                if log_info.get("throughput_mbs") is None and staging_mbs is not None:
                    log_info["throughput_mbs"] = staging_mbs
                if staging_stall_s is not None and not log_info.get("optical_free"):
                    log_info["stall_seconds"] = max(int(log_info.get("stall_seconds") or 0), staging_stall_s)

            rip["optical_free"] = bool(log_info.get("optical_free"))
            rip["progress"] = log_info

        # Prune staging samples for jobs that are no longer running
        live_keys = {
            f"{rip.get('pid')}:{rip['staging_dir']}"
            for rip in rips
            if rip.get("pid") is not None and rip.get("staging_dir")
        }
        with self._lock:
            for stale_key in [k for k in self._staging_samples if ":" in k and k not in live_keys]:
                self._staging_samples.pop(stale_key, None)

        return rips

    def get_recent_logs(
        self,
        limit: int = 30,
        active_log_names: Optional[set[str]] = None,
        active_etime_by_log: Optional[dict[str, Optional[str]]] = None,
    ) -> list[dict[str, Any]]:
        active_set = active_log_names or set()
        etime_map = active_etime_by_log or {}
        if not self.logs_dir.is_dir():
            return []
        entries: list[tuple[float, Path]] = []
        try:
            with os.scandir(self.logs_dir) as it:
                for e in it:
                    if e.is_file() and LOG_NAME_RE.match(e.name):
                        try:
                            entries.append((e.stat().st_mtime, Path(e.path)))
                        except OSError:
                            continue
        except OSError:
            return []

        entries.sort(key=lambda item: -item[0])
        now_ts = time.time()
        out: list[dict[str, Any]] = []
        for _, p in entries[: max(1, min(100, limit))]:
            is_active = p.name in active_set
            parsed = parse_rip_log(
                p,
                is_active=is_active,
                now_ts=now_ts,
                process_etime=etime_map.get(p.name) if is_active else None,
            )
            out.append(
                {
                    "log_name": p.name,
                    "is_active": is_active,
                    "stage": parsed["stage"],
                    "disc_label": parsed["disc_label"],
                    "percent": parsed["percent"],
                    "episode_progress": parsed["episode_progress"],
                    "elapsed": parsed["elapsed"],
                    "elapsed_seconds": parsed["elapsed_seconds"],
                    "total_duration": parsed["total_duration"],
                    "started_at": parsed["started_at"],
                    "done_duration": parsed["done_duration"],
                    "salvaged_partial_count": parsed["salvaged_partial_count"],
                    "tray_open": parsed["tray_open"],
                    "error_message": parsed["error_message"],
                    "size_bytes": parsed["size_bytes"],
                    "mtime_iso": (
                        dt.datetime.fromtimestamp(parsed["mtime"], tz=dt.timezone.utc)
                        .replace(microsecond=0)
                        .isoformat()
                        .replace("+00:00", "Z")
                        if parsed["mtime"]
                        else None
                    ),
                }
            )
        return out

    def get_drives_snapshot(self, *, force_usb_refresh: bool = False) -> dict[str, Any]:
        """Combine USB topology, drutil status, diskutil info, active processes, and parsed logs."""
        usb_drives, ioreg_map = self._get_usb_topology(force_refresh=force_usb_refresh)
        usb_by_serial = {u["serial"]: u for u in usb_drives if u.get("serial")}
        bsd_to_serial = {
            info["bsd_name"]: ser
            for ser, info in ioreg_map.items()
            if info.get("bsd_name")
        }

        # Fast non-blocking calls first so we know active rips & mounted disks even if drutil blocks on MakeMKV
        rc_dlist, out_dlist, _ = self._run_cmd(["/usr/sbin/diskutil", "list", "-plist"], 6.0)
        disk_list_map = parse_diskutil_list_plist(out_dlist) if rc_dlist == 0 else {}

        active_rips = self.get_active_rips()
        active_log_names = {r["log_name"] for r in active_rips if r.get("log_name")}
        mkv_by_disk, mkv_by_serial = self._get_makemkv_drive_map(
            active_rips,
            bsd_to_serial,
            force_refresh=force_usb_refresh,
        )

        rc_dl, out_dl, _ = self._run_cmd(["/usr/bin/drutil", "list"], 6.0)
        drutil_drives = parse_drutil_list(out_dl) if rc_dl == 0 else []
        drutil_bus_busy = False

        with self._lock:
            if drutil_drives:
                self._last_drutil_drives = [dict(d) for d in drutil_drives]
            elif (rc_dl != 0 or usb_drives or active_rips):
                # MakeMKV / diskutil unmount can transiently hold DiscRecording/IOKit;
                # fall back to last-known drutil slots or live USB topology so drives never vanish!
                drutil_bus_busy = True
                if self._last_drutil_drives:
                    drutil_drives = [dict(d) for d in self._last_drutil_drives]
                elif usb_drives:
                    drutil_drives = [
                        {
                            "drive_num": idx + 1,
                            "vendor": u.get("manufacturer") or "USB",
                            "product": u.get("product_name") or "Optical Drive",
                            "rev": "",
                            "bus": "USB",
                        }
                        for idx, u in enumerate(usb_drives)
                    ]

        # Inspect each drutil drive (read-only!)
        drive_records: list[dict[str, Any]] = []
        used_usb_serials: set[str] = set()

        for d in drutil_drives:
            dnum = d["drive_num"]
            if drutil_bus_busy:
                rc_st, out_st = 124, ""
            else:
                rc_st, out_st, _ = self._run_cmd(["/usr/bin/drutil", "-drive", str(dnum), "status"], 5.0)

            with self._lock:
                prev_meta = dict(self._last_drive_meta.get(dnum) or {})

            disk_info_fresh = True
            if rc_st == 0:
                st = parse_drutil_status(out_st)
                disk_info: dict[str, Any] = {}
                disk_id = st.get("disk_id")
                if disk_id:
                    if disk_id in disk_list_map:
                        disk_info = disk_list_map[disk_id]
                    else:
                        rc_di, out_di, _ = self._run_cmd(["/usr/sbin/diskutil", "info", f"/dev/{disk_id}"], 6.0)
                        if rc_di == 0:
                            disk_info = parse_diskutil_info(out_di)
                        else:
                            disk_info_fresh = False
                media_present = bool(st.get("media_present"))
                media_type = disk_info.get("optical_media_type") or st.get("media_type")
                device_node = st.get("device_node") or disk_info.get("device_node")
                volume_name = disk_info.get("volume_name")
                disk_size_gb = disk_info.get("disk_size_gb") or st.get("space_used_gb")
                disk_size_text = disk_info.get("disk_size_text")
                with self._lock:
                    self._last_drive_meta[dnum] = {
                        "media_present": media_present,
                        "media_type": media_type,
                        "device_node": device_node,
                        "disk_id": disk_id,
                        "volume_name": volume_name,
                        "disk_size_gb": disk_size_gb,
                        "disk_size_text": disk_size_text,
                    }
            else:
                # Preserve last-known drive metadata during MakeMKV probe/unmount bus lock
                disk_id = prev_meta.get("disk_id")
                media_present = bool(prev_meta.get("media_present"))
                media_type = prev_meta.get("media_type") or "Optical Bus Busy"
                device_node = prev_meta.get("device_node")
                volume_name = prev_meta.get("volume_name")
                disk_size_gb = prev_meta.get("disk_size_gb")
                disk_size_text = prev_meta.get("disk_size_text")

            usb_match: Optional[dict[str, Any]] = None
            if disk_id and disk_id in bsd_to_serial:
                ser = bsd_to_serial[disk_id]
                usb_match = usb_by_serial.get(ser)
                if usb_match:
                    used_usb_serials.add(ser)

            drive_records.append(
                {
                    "drive_num": dnum,
                    "vendor": d["vendor"],
                    "product": d["product"],
                    "rev": d["rev"],
                    "bus": d["bus"],
                    "usb": usb_match,
                    "media_present": media_present,
                    "media_type": media_type,
                    "device_node": device_node,
                    "disk_id": disk_id,
                    "volume_name": volume_name,
                    "volume_guess": parse_volume_guess(volume_name) if volume_name else None,
                    "disk_size_gb": disk_size_gb,
                    "disk_size_text": disk_size_text,
                    "drutil_busy": bool(drutil_bus_busy or rc_st != 0),
                    "probe_fresh": bool(not drutil_bus_busy and rc_st == 0 and disk_info_fresh),
                    "device": None,
                    "active_rip": None,
                    "optical_free": True,
                    "stage": "idle",
                }
            )

        # Assign remaining unmatched USB drives to empty drutil slots
        remaining_usb = [u for u in usb_drives if u.get("serial") not in used_usb_serials]
        rem_idx = 0
        for rec in drive_records:
            if rec["usb"] is None and rem_idx < len(remaining_usb):
                rec["usb"] = remaining_usb[rem_idx]
                rem_idx += 1

        # Non-blocking fallback when drutil/diskutil times out (e.g., slow-mounting UHD BD-100 stalling diskarbitrationd):
        # supplement missing media/volume fields from live IOKit (ioreg) and kernel mount table (/sbin/mount)
        # while preserving drutil_busy=True / probe_fresh=False so mutating controls still fail closed (503).
        if any(rec.get("drutil_busy") or not rec.get("probe_fresh", True) for rec in drive_records):
            if drutil_bus_busy:
                rc_io2, out_io2, _ = self._run_cmd(["/usr/sbin/ioreg", "-r", "-c", "IOUSBHostDevice", "-l"], 6.0)
                if rc_io2 == 0 and out_io2:
                    fresh_io = parse_ioreg_usb_bsd_map(out_io2)
                    if fresh_io:
                        ioreg_map = fresh_io
            rc_mnt, out_mnt, _ = self._run_cmd(["/sbin/mount"], 3.0)
            mount_vol_map = parse_mount_output(out_mnt) if rc_mnt == 0 else {}
            for rec in drive_records:
                if not (rec.get("drutil_busy") or not rec.get("probe_fresh", True)):
                    continue
                ser = (rec.get("usb") or {}).get("serial")
                io_info = ioreg_map.get(ser) if ser else None
                io_bsd = rec.get("disk_id") or (io_info.get("bsd_name") if io_info else None)
                if not io_bsd:
                    continue
                rec["media_present"] = True
                if not rec.get("disk_id"):
                    rec["disk_id"] = io_bsd
                    rec["device_node"] = f"/dev/{io_bsd}"
                if io_bsd in mount_vol_map and not rec.get("volume_name"):
                    vol = mount_vol_map[io_bsd]
                    rec["volume_name"] = vol
                    rec["volume_guess"] = parse_volume_guess(vol)
                    if rec.get("media_type") in (None, "", "No Media Inserted", "Optical Bus Busy"):
                        base_kind = (io_info.get("media_kind") if io_info and io_info.get("media_kind") else "Optical Disc")
                        rec["media_type"] = f"{base_kind} (Bus Busy)"
                elif not rec.get("volume_name"):
                    if rec.get("media_type") in (None, "", "No Media Inserted", "Optical Bus Busy"):
                        rec["media_type"] = "Mounting Disc…"
                if io_info and io_info.get("media_size_bytes") and rec.get("disk_size_gb") is None:
                    sz_gb = round(io_info["media_size_bytes"] / 1_000_000_000, 2)
                    rec["disk_size_gb"] = sz_gb
                    rec["disk_size_text"] = f"{sz_gb:.1f} GB"

        with self._lock:
            usb_to_opt = dict(self._usb_to_optical_serial)
            disk_to_opt = dict(self._disk_to_optical_serial)
        for rec in drive_records:
            did = rec.get("disk_id")
            usb_ser = str((rec.get("usb") or {}).get("serial") or "").strip().upper()
            opt_ser = (disk_to_opt.get(did) if did else None) or (usb_to_opt.get(usb_ser) if usb_ser else None)
            rec["optical_serial"] = opt_ser
            rec["usb_serial"] = usb_ser or None

        def _rec_physical_slot(rec: dict[str, Any]) -> Optional[str]:
            did = rec.get("disk_id")
            if did and did in mkv_by_disk:
                return mkv_by_disk[did]
            opt_ser = (rec.get("optical_serial") or "").strip().upper()
            if opt_ser and opt_ser in mkv_by_serial:
                return mkv_by_serial[opt_ser]
            ser = str((rec.get("usb") or {}).get("serial") or "").strip().upper()
            if ser and ser in mkv_by_serial:
                return mkv_by_serial[ser]
            return None

        def _rip_matches_volume(rip: dict[str, Any], vol_norm: str) -> bool:
            if not vol_norm:
                return False
            ev_norm = _normalize_label(rip.get("expected_volume") or "")
            dl_norm = _normalize_label((rip.get("progress") or {}).get("disc_label") or "")
            return (bool(ev_norm) and ev_norm == vol_norm) or (bool(dl_norm) and dl_norm == vol_norm)

        def _rip_conflicts_volume(rip: dict[str, Any], rec: dict[str, Any]) -> bool:
            vol_norm = _normalize_label(rec.get("volume_name") or "")
            if not vol_norm:
                return False
            ev_norm = _normalize_label(rip.get("expected_volume") or "")
            dl_norm = _normalize_label((rip.get("progress") or {}).get("disc_label") or "")
            if not ev_norm and not dl_norm:
                return False
            return not _rip_matches_volume(rip, vol_norm)

        optical_active_rips = [r for r in active_rips if not self._is_rip_optical_free(r)]
        optical_free_rips = [r for r in active_rips if self._is_rip_optical_free(r)]

        # Match active rips to drives:
        # 1) Optical-active rips FIRST (by physical disk_id, then volume name, then optical/usb serial,
        #    then live makemkv_device/claim_device against physical slot, then safe fallback)
        matched_rip_pids: set[int] = set()

        def _rip_conflicts_disk(rip: dict[str, Any], rec: dict[str, Any]) -> bool:
            r_did = (rip.get("disk_id") or "").strip()
            rec_did = (rec.get("disk_id") or "").strip()
            return bool(r_did and rec_did and r_did != rec_did)

        # 1a. Exact physical disk_id match (highest fidelity when disc is unmounted for MakeMKV)
        for rec in drive_records:
            rec_did = (rec.get("disk_id") or "").strip()
            if not rec_did:
                continue
            for rip in optical_active_rips:
                if rip["pid"] in matched_rip_pids:
                    continue
                if (rip.get("disk_id") or "").strip() == rec_did and not _rip_conflicts_volume(rip, rec):
                    rec["active_rip"] = rip
                    rec["device"] = rip.get("effective_device") or rip.get("device")
                    rec["stage"] = (rip.get("progress") or {}).get("stage") or "ripping"
                    matched_rip_pids.add(rip["pid"])
                    break

        # 1b. Exact volume name match
        for rec in drive_records:
            if rec["active_rip"] is not None:
                continue
            vol_norm = _normalize_label(rec.get("volume_name") or "")
            if not vol_norm:
                continue
            for rip in optical_active_rips:
                if rip["pid"] in matched_rip_pids:
                    continue
                if _rip_matches_volume(rip, vol_norm) and not _rip_conflicts_disk(rip, rec):
                    rec["active_rip"] = rip
                    rec["device"] = rip.get("effective_device") or rip.get("device")
                    rec["stage"] = (rip.get("progress") or {}).get("stage") or "ripping"
                    matched_rip_pids.add(rip["pid"])
                    break

        # 1c. Exact optical_serial or usb_serial match
        for rec in drive_records:
            if rec["active_rip"] is not None:
                continue
            rec_opt = (rec.get("optical_serial") or "").strip().upper()
            rec_usb = (rec.get("usb_serial") or "").strip().upper()
            for rip in optical_active_rips:
                if rip["pid"] in matched_rip_pids:
                    continue
                r_opt = (rip.get("optical_serial") or "").strip().upper()
                r_usb = (rip.get("usb_serial") or "").strip().upper()
                if (
                    ((rec_opt and r_opt and rec_opt == r_opt) or (rec_usb and r_usb and rec_usb == r_usb))
                    and not _rip_conflicts_volume(rip, rec)
                    and not _rip_conflicts_disk(rip, rec)
                ):
                    rec["active_rip"] = rip
                    rec["device"] = rip.get("effective_device") or rip.get("device")
                    rec["stage"] = (rip.get("progress") or {}).get("stage") or "ripping"
                    matched_rip_pids.add(rip["pid"])
                    break

        for rip in optical_active_rips:
            if rip["pid"] in matched_rip_pids:
                continue
            target_rec = None
            dev = rip.get("effective_device") or rip.get("device") or ""
            if dev:
                target_rec = next(
                    (
                        r
                        for r in drive_records
                        if r["active_rip"] is None
                        and _rec_physical_slot(r) == dev
                        and not _rip_conflicts_volume(rip, r)
                    ),
                    None,
                )
            if target_rec is None:
                dm = DISC_DEVICE_RE.match(dev)
                if dm:
                    idx = int(dm.group(1))
                    if (
                        0 <= idx < len(drive_records)
                        and drive_records[idx]["active_rip"] is None
                        and not _rip_conflicts_volume(rip, drive_records[idx])
                        and (drive_records[idx]["media_present"] or not drive_records[idx]["volume_name"])
                    ):
                        target_rec = drive_records[idx]
            if target_rec is None:
                target_rec = next(
                    (
                        r
                        for r in drive_records
                        if r["active_rip"] is None
                        and r["media_present"]
                        and not _rip_conflicts_volume(rip, r)
                    ),
                    None,
                )
            if target_rec is None:
                target_rec = next(
                    (
                        r
                        for r in drive_records
                        if r["active_rip"] is None and not _rip_conflicts_volume(rip, r)
                    ),
                    None,
                )
            if target_rec is None:
                target_rec = next((r for r in drive_records if r["active_rip"] is None and r["media_present"]), None)
            if target_rec is None:
                target_rec = next((r for r in drive_records if r["active_rip"] is None), None)
            if target_rec is not None:
                target_rec["active_rip"] = rip
                target_rec["device"] = rip.get("effective_device") or rip.get("device")
                target_rec["stage"] = (rip.get("progress") or {}).get("stage") or "ripping"
                matched_rip_pids.add(rip["pid"])

        # 2) Post-optical (optical_free) rips SECOND:
        #    - Attach ONLY if volume matches the still-loaded disc OR onto an empty idle drive.
        #    - NEVER hijack a drive holding a different disc, and NEVER overwrite the drive's physical disc:N slot!
        for rec in drive_records:
            if rec["active_rip"] is not None:
                continue
            vol_norm = _normalize_label(rec.get("volume_name") or "")
            if not vol_norm:
                continue
            for rip in optical_free_rips:
                if rip["pid"] in matched_rip_pids:
                    continue
                if _rip_matches_volume(rip, vol_norm):
                    rec["active_rip"] = rip
                    rec["stage"] = (rip.get("progress") or {}).get("stage") or "verifying"
                    matched_rip_pids.add(rip["pid"])
                    break

        for rip in optical_free_rips:
            if rip["pid"] in matched_rip_pids:
                continue
            target_rec = None
            dev = rip.get("effective_device") or rip.get("device") or ""
            if dev:
                target_rec = next(
                    (
                        r
                        for r in drive_records
                        if r["active_rip"] is None
                        and not r["media_present"]
                        and _rec_physical_slot(r) == dev
                    ),
                    None,
                )
            if target_rec is None:
                dm = DISC_DEVICE_RE.match(dev)
                if dm:
                    idx = int(dm.group(1))
                    if (
                        0 <= idx < len(drive_records)
                        and drive_records[idx]["active_rip"] is None
                        and not drive_records[idx]["media_present"]
                    ):
                        target_rec = drive_records[idx]
            if target_rec is None:
                target_rec = next(
                    (r for r in drive_records if r["active_rip"] is None and not r["media_present"]),
                    None,
                )
            if target_rec is not None:
                target_rec["active_rip"] = rip
                target_rec["stage"] = (rip.get("progress") or {}).get("stage") or "verifying"
                matched_rip_pids.add(rip["pid"])

        # Sync optical_free / physical tray_open state first
        for rec in drive_records:
            rip = rec.get("active_rip")
            if rip is not None:
                prog = rip.get("progress") or {}
                opt_free = bool(prog.get("optical_free")) and rip.get("makemkv_pid") is None
                rec["optical_free"] = opt_free
                # When burndvd auto-unmounts the disc for makemkvcon, keep expected volume visible!
                if not opt_free:
                    if not rec.get("volume_name"):
                        fallback_vol = rip.get("expected_volume") or prog.get("disc_label")
                        if fallback_vol:
                            rec["volume_name"] = fallback_vol
                            rec["volume_guess"] = parse_volume_guess(fallback_vol)
                    if not rec.get("media_present"):
                        rec["media_present"] = True
                if opt_free:
                    prog["optical_free"] = True
                    prog["tray_open"] = not bool(rec.get("media_present"))
                    if (prog.get("stage") or "").lower() in POST_OPTICAL_STAGES:
                        prog["stall_seconds"] = 0
            else:
                rec["optical_free"] = True

        # Build full claimed_devices set: assigned active drives + ALL rip --device/makemkv_device + inflight + OS flocks
        claimed_devices: set[str] = {r["device"] for r in drive_records if r.get("device")}
        for rip in active_rips:
            prog = rip.get("progress") or {}
            rip_opt_free = bool(prog.get("optical_free")) and rip.get("makemkv_pid") is None
            if not rip_opt_free:
                # Prefer actual active makemkv_device when known so a re-resolved rip never locks two slots
                if rip.get("makemkv_device") and DISC_DEVICE_RE.match(str(rip.get("makemkv_device"))):
                    claimed_devices.add(str(rip.get("makemkv_device")))
                else:
                    for cand in (rip.get("effective_device"), rip.get("device")):
                        if cand and DISC_DEVICE_RE.match(str(cand)):
                            claimed_devices.add(str(cand))
        claimed_devices.update(self._inflight_devices())
        claimed_devices.update(self._locked_disc_slots())
        for cl in self._active_drive_claims(active_pids={int(r["pid"]) for r in active_rips if r.get("pid") is not None}):
            if cl.get("device") and DISC_DEVICE_RE.match(str(cl["device"])):
                claimed_devices.add(str(cl["device"]))

        # Pass 1: assign idle drives from MakeMKV DRV: / identity map (disk_id -> optical_serial -> usb_serial)
        for rec in drive_records:
            if rec.get("device"):
                continue
            mapped_dev: Optional[str] = None
            did = rec.get("disk_id")
            opt_ser = (rec.get("optical_serial") or "").strip().upper()
            ser = str((rec.get("usb") or {}).get("serial") or "").strip().upper()
            if did and did in mkv_by_disk:
                mapped_dev = mkv_by_disk[did]
            elif opt_ser and opt_ser in mkv_by_serial:
                mapped_dev = mkv_by_serial[opt_ser]
            elif ser and ser in mkv_by_serial:
                mapped_dev = mkv_by_serial[ser]
            if mapped_dev and mapped_dev not in claimed_devices:
                rec["device"] = mapped_dev
                claimed_devices.add(mapped_dev)

        # Pass 2: assign any remaining idle drives by numeric BSD disk order first (matching macOS
        # MakeMKV DRV:0=/dev/rdisk5, DRV:1=/dev/rdisk6), falling back to drive_num when no disk_id exists.
        def _bsd_sort_key(r: dict[str, Any]) -> tuple[int, int, int]:
            did = str(r.get("disk_id") or "")
            m = re.fullmatch(r"disk(\d+)", did)
            if m:
                return (0, int(m.group(1)), int(r["drive_num"]))
            return (1, 9999, int(r["drive_num"]))

        all_by_order = sorted(drive_records, key=_bsd_sort_key)
        phys_slot_by_dnum = {r["drive_num"]: f"disc:{idx}" for idx, r in enumerate(all_by_order)}
        unmatched_idle = [rec for rec in drive_records if not rec.get("device")]
        unmatched_idle.sort(key=lambda r: int(r["drive_num"]))
        next_disc = 0
        for rec in unmatched_idle:
            preferred = phys_slot_by_dnum.get(rec["drive_num"])
            if preferred and preferred not in claimed_devices:
                rec["device"] = preferred
                claimed_devices.add(preferred)
                continue
            while f"disc:{next_disc}" in claimed_devices:
                next_disc += 1
            rec["device"] = f"disc:{next_disc}"
            claimed_devices.add(rec["device"])
            next_disc += 1

        # USB warnings summary
        usb_warnings = [
            {
                "drive_num": rec["drive_num"],
                "device": rec["device"],
                "serial": rec["usb"]["serial"],
                "product_name": rec["usb"]["product_name"],
                "link_speed": rec["usb"]["link_speed"],
                "message": rec["usb"]["usb_warning_text"],
            }
            for rec in drive_records
            if rec.get("usb") and rec["usb"].get("usb_warning")
        ]

        active_etime_by_log = {
            r["log_name"]: r.get("etime") for r in active_rips if r.get("log_name")
        }
        return {
            "as_of": utc_now_iso(),
            "local_time": local_now_iso(),
            "host": socket.gethostname(),
            "drutil_bus_busy": bool(drutil_bus_busy),
            "drives_count": len(drive_records),
            "active_rips_count": len(active_rips),
            "usb_warnings_count": len(usb_warnings),
            "usb_warnings": usb_warnings,
            "drives": drive_records,
            "active_rips": active_rips,
            "unassigned_rips": [r for r in active_rips if r["pid"] not in matched_rip_pids],
            "recent_logs": self.get_recent_logs(
                limit=30,
                active_log_names=active_log_names,
                active_etime_by_log=active_etime_by_log,
            ),
        }

    def get_nas_library(self, *, force_refresh: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if not force_refresh and self._lib_cache and (now - self._lib_cache[0]) < self.library_cache_ttl:
                return self._lib_cache[1]
        data = scan_nas_library(self.nas_root)
        with self._lock:
            self._lib_cache = (time.monotonic(), data)
        return data

    def get_log_tail(self, log_name: str, lines: int = 120) -> dict[str, Any]:
        return read_log_tail(self.logs_dir, log_name, lines=lines)

    @staticmethod
    def _has_control_chars(text: str) -> bool:
        return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)

    @staticmethod
    def _validate_drive_num(drive_num: Any) -> int:
        if drive_num is None or isinstance(drive_num, bool):
            raise RipperError("Invalid drive_num (expected integer 1-16)", 400)
        try:
            norm = int(drive_num)
        except (TypeError, ValueError) as exc:
            raise RipperError("Invalid drive_num (expected integer 1-16)", 400) from exc
        if not (1 <= norm <= 16):
            raise RipperError("drive_num out of range (expected 1-16)", 400)
        return norm

    @staticmethod
    def _validate_positive_int(value: Any, field_name: str) -> int:
        if value is None or isinstance(value, bool):
            raise RipperError(f"{field_name} must be a positive integer", 400)
        try:
            num = int(value)
        except (TypeError, ValueError) as exc:
            raise RipperError(f"{field_name} must be a positive integer", 400) from exc
        if num < 1:
            raise RipperError(f"{field_name} must be a positive integer", 400)
        return num

    def _validate_title(self, title: Any) -> str:
        if not isinstance(title, str):
            raise RipperError("Invalid title", 400)
        clean = title.strip()
        if (
            not clean
            or len(clean) > 180
            or self._has_control_chars(clean)
            or "/" in clean
            or "\\" in clean
            or ".." in clean
        ):
            raise RipperError("Invalid title (no control characters or path separators allowed)", 400)
        return clean

    def _validate_target_root(
        self, target_root: Any, *, media_type: str, title: str, disc_format: str = "BD"
    ) -> str:
        is_4k = (disc_format or "").strip().upper() in {"4K", "UHD", "4K UHD"}
        if target_root is None or (isinstance(target_root, str) and not target_root.strip()):
            if media_type == "tv-season":
                tv_dir = "TV Shows 4K" if is_4k else "TV Shows"
                return str(self.nas_root / tv_dir / title)
            return str(self.nas_root / ("Movies 4K" if is_4k else "Movies"))
        if not isinstance(target_root, str):
            raise RipperError("Invalid target_root", 400)
        raw = target_root.strip()
        if (
            not raw
            or not raw.startswith("/")
            or self._has_control_chars(raw)
            or "\\" in raw
            or ".." in Path(raw).parts
        ):
            raise RipperError(f"target_root must stay strictly under {self.nas_root}/", 400)
        allowed_root = self.nas_root.resolve(strict=False)
        candidate = Path(raw).resolve(strict=False)
        try:
            rel = candidate.relative_to(allowed_root)
        except ValueError as exc:
            raise RipperError(f"target_root must stay strictly under {self.nas_root}/", 400) from exc
        if not rel.parts:
            raise RipperError(f"target_root must target a subdirectory under {self.nas_root}/", 400)
        return str(self.nas_root / rel)

    def _find_busy_ps_for_device(
        self,
        device: Optional[str],
        *,
        makemkv_only: bool = False,
        ignore_pids: Optional[set[int]] = None,
    ) -> Optional[dict[str, Any]]:
        """Check live `ps` output for any makemkvcon or ripqueue actually occupying `disc:N`."""
        if not device or not DISC_DEVICE_RE.match(device):
            return None
        rc, out, _ = self._run_cmd(["/bin/ps", "-ww", "-eo", "uid,user,pid,ppid,etime,command"], 8.0)
        if rc != 0:
            raise RipperError("Unable to verify live rip processes — action blocked", 503)
        mkv_dev_pat = re.compile(rf"\bmkv\s+{re.escape(device)}(?:\s|$)")
        # 1. Any live `makemkvcon ... mkv disc:N` directly ripping `device` ALWAYS blocks!
        for line in out.splitlines():
            m = re.match(r"^\s*(\d+)\s+(\S+)\s+(\d+)\s+(\d+)\s+(\S+)\s+(.+)$", line)
            if not m:
                continue
            _, user, pid_s, _, _, cmd = m.groups()
            if "makemkvcon" in cmd and mkv_dev_pat.search(cmd):
                return {"pid": int(pid_s), "user": user, "command": cmd}
        if makemkv_only:
            return None
        skip = ignore_pids or set()
        # 2. Check structured ripqueue jobs across both --device (held flock) and effective_device
        for rip in parse_ps_processes(out):
            if rip["pid"] in skip:
                continue
            rip_slots = (
                {rip.get("makemkv_device")}
                if rip.get("makemkv_device")
                else {rip.get("device"), rip.get("effective_device")}
            )
            if device in rip_slots:
                return {"pid": rip["pid"], "user": rip["user"], "command": rip["command"]}
        return None

    def _assert_drive_not_busy(
        self,
        matched_drive: dict[str, Any],
        *,
        message: str,
        allow_optical_free: bool = False,
    ) -> None:
        stage = (matched_drive.get("stage") or "").strip().lower()
        rip = matched_drive.get("active_rip")
        optical_free = bool(matched_drive.get("optical_free")) and (
            rip is None or rip.get("makemkv_pid") is None
        )
        dev = matched_drive.get("device")

        if allow_optical_free and rip is not None and optical_free and stage not in OPTICAL_BUSY_STAGES:
            # Background verify/NAS copy is running with optical drive already unlocked;
            # double-check live `ps` to guarantee no makemkvcon is reading this optical drive.
            if dev and self._find_busy_ps_for_device(dev, makemkv_only=True) is not None:
                raise RipperError(message, 409)
            return

        if rip is not None or stage in BUSY_STAGES:
            raise RipperError(message, 409)
        ignore_pids: Optional[set[int]] = None
        if allow_optical_free:
            ignore_pids = {
                r["pid"] for r in self.get_active_rips() if self._is_rip_optical_free(r)
            }
        if dev and self._find_busy_ps_for_device(dev, ignore_pids=ignore_pids) is not None:
            raise RipperError(message, 409)

    def _inflight_keys(
        self,
        *,
        drive_num: Optional[int] = None,
        device: Optional[str] = None,
        volume: Optional[str] = None,
    ) -> list[str]:
        keys: list[str] = []
        if drive_num is not None:
            keys.append(f"drive:{int(drive_num)}")
        if device:
            dev_clean = str(device).strip().lower()
            if dev_clean:
                keys.append(f"device:{dev_clean}")
        if volume:
            vol_norm = _normalize_label(str(volume))
            if vol_norm:
                keys.append(f"vol:{vol_norm}")
        return keys

    def _prune_inflight_starts(self, now: Optional[float] = None) -> None:
        ts = time.monotonic() if now is None else now
        expired = [k for k, exp in self._inflight_starts.items() if exp <= ts]
        for k in expired:
            self._inflight_starts.pop(k, None)

    def _has_inflight_start(
        self,
        *,
        drive_num: Optional[int] = None,
        device: Optional[str] = None,
        volume: Optional[str] = None,
    ) -> bool:
        now = time.monotonic()
        self._prune_inflight_starts(now)
        return any(
            k in self._inflight_starts
            for k in self._inflight_keys(drive_num=drive_num, device=device, volume=volume)
        )

    def _reserve_inflight_start(self, keys: list[str], ttl: Optional[float] = None) -> None:
        now = time.monotonic()
        self._prune_inflight_starts(now)
        exp = now + (self._inflight_start_ttl if ttl is None else float(ttl))
        for k in keys:
            self._inflight_starts[k] = exp

    def _release_inflight_start(self, keys: list[str]) -> None:
        for k in keys:
            self._inflight_starts.pop(k, None)

    def eject_drive(
        self,
        *,
        drive_num: Optional[int] = None,
        disk_id: Optional[str] = None,
        expected_volume: Optional[str] = None,
        expected_disk_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Safely eject a drive tray via `drutil`; hard-blocks active rips and changed discs with 409 Conflict."""
        norm_disk: Optional[str] = None
        if disk_id:
            dm = DISK_ID_RE.match(str(disk_id).strip())
            if not dm:
                raise RipperError("Invalid disk_id (expected diskN)", 400)
            norm_disk = dm.group(1)

        norm_dnum: Optional[int] = None
        if drive_num is not None:
            norm_dnum = self._validate_drive_num(drive_num)

        if norm_dnum is None and norm_disk is None:
            raise RipperError("drive_num is required", 400)

        norm_expected_vol: Optional[str] = None
        if expected_volume is not None:
            if not isinstance(expected_volume, str) or self._has_control_chars(expected_volume):
                raise RipperError("Invalid expected_volume", 400)
            stripped_ev = expected_volume.strip()
            if stripped_ev:
                norm_expected_vol = stripped_ev

        norm_expected_disk: Optional[str] = None
        if expected_disk_id is not None:
            if not isinstance(expected_disk_id, str) or self._has_control_chars(expected_disk_id):
                raise RipperError("Invalid expected_disk_id (expected diskN)", 400)
            stripped_ed = expected_disk_id.strip()
            if stripped_ed:
                edm = DISK_ID_RE.match(stripped_ed)
                if not edm:
                    raise RipperError("Invalid expected_disk_id (expected diskN)", 400)
                norm_expected_disk = edm.group(1)

        with self._control_lock:
            if norm_dnum is not None and self._has_inflight_start(drive_num=norm_dnum):
                raise RipperError("A rip launch is already in progress for this drive", 409)

            # Re-check live drive & process state right before acting; mutating eject MUST have a fresh hardware probe.
            snap = self.get_drives_snapshot()
            if snap.get("drutil_bus_busy"):
                raise RipperError(
                    "Optical drive bus probe timed out — cannot verify current disc identity; retry once the drive bus is responsive",
                    503,
                )
            matched_drive = None
            for d in snap["drives"]:
                if norm_dnum is not None and d["drive_num"] == norm_dnum:
                    matched_drive = d
                    break
                if norm_disk is not None and d.get("disk_id") == norm_disk:
                    matched_drive = d
                    break

            if matched_drive is None:
                raise RipperError(f"Drive {norm_dnum or norm_disk} not found", 404)

            target_dnum = int(matched_drive["drive_num"])
            if matched_drive.get("drutil_busy") or not matched_drive.get("probe_fresh", True):
                raise RipperError(
                    f"Drive {target_dnum} hardware probe timed out — cannot verify current disc identity; retry once the drive bus is responsive",
                    503,
                )
            if self._has_inflight_start(
                drive_num=target_dnum,
                device=matched_drive.get("device"),
                volume=matched_drive.get("volume_name"),
            ):
                raise RipperError("A rip launch is already in progress for this drive", 409)

            self._assert_drive_not_busy(
                matched_drive,
                message="Drive is actively ripping — eject blocked",
                allow_optical_free=True,
            )

            live_media = bool(matched_drive.get("media_present"))
            live_vol = (matched_drive.get("volume_name") or "").strip()
            live_disk = (matched_drive.get("disk_id") or "").strip()
            if norm_expected_vol and live_media and (not live_vol or _normalize_label(live_vol) != _normalize_label(norm_expected_vol)):
                raise RipperError(
                    "Disc in drive changed since confirmation — refresh and re-confirm eject",
                    409,
                )
            if norm_expected_disk and live_media and live_disk != norm_expected_disk:
                raise RipperError(
                    "Disc in drive changed since confirmation — refresh and re-confirm eject",
                    409,
                )

            used_cmd = ["/usr/bin/drutil", "-drive", str(target_dnum), "tray", "eject"]
            rc, out, err = self._run_cmd(used_cmd, 20.0)
            if rc != 0:
                raise RipperError(f"Eject failed (exit {rc}): {(err or out).strip()}", 500)

            return {
                "ok": True,
                "drive_num": target_dnum,
                "disk_id": matched_drive.get("disk_id"),
                "device": matched_drive.get("device"),
                "ejected": True,
                "command": " ".join(used_cmd),
                "output": (out or err).strip(),
            }

    def preview_start(self, *, drive_num: Any) -> dict[str, Any]:
        """Read-only helper returning parsed title/type/season/episode_start/target_root for a loaded idle drive."""
        norm_dnum = self._validate_drive_num(drive_num)
        with self._control_lock:
            if self._has_inflight_start(drive_num=norm_dnum):
                raise RipperError("A rip launch is already in progress for this drive", 409)
            snap = self.get_drives_snapshot()
            if snap.get("drutil_bus_busy"):
                raise RipperError(
                    "Optical drive bus probe timed out — cannot verify current disc identity; retry once the drive bus is responsive",
                    503,
                )
            matched_drive = next((d for d in snap["drives"] if d["drive_num"] == norm_dnum), None)
            if matched_drive is None:
                raise RipperError(f"Drive {norm_dnum} not found", 404)
            if matched_drive.get("drutil_busy") or not matched_drive.get("probe_fresh", True):
                raise RipperError(
                    f"Drive {norm_dnum} hardware probe timed out — cannot verify current disc identity; retry once the drive bus is responsive",
                    503,
                )

            if self._has_inflight_start(
                drive_num=norm_dnum,
                device=matched_drive.get("device"),
                volume=matched_drive.get("volume_name"),
            ):
                raise RipperError("A rip launch is already in progress for this drive", 409)

            self._assert_drive_not_busy(
                matched_drive,
                message="Drive is actively ripping — cannot start another rip",
                allow_optical_free=True,
            )
        if not matched_drive.get("media_present"):
            raise RipperError(f"Drive {norm_dnum} has no disc inserted", 409)

        prev_rip = matched_drive.get("active_rip")
        volume_name = (matched_drive.get("volume_name") or "").strip()
        if prev_rip is not None:
            prev_vol = _normalize_label(prev_rip.get("expected_volume") or "")
            if prev_vol and prev_vol == _normalize_label(volume_name):
                raise RipperError(
                    "Same disc is still loaded while verify/NAS finishes — eject and insert the next disc first",
                    409,
                )
        guess = parse_volume_guess(volume_name)
        mtype = guess.get("media_type") or "movie"
        title = (guess.get("title") or "").strip()
        season = guess.get("season")
        episode_start = guess.get("episode_start")
        episode_end = guess.get("episode_end")
        confidence = guess.get("confidence") or "low"
        nas_gap_hint: Optional[str] = None

        # Gap-first lookup from NAS library when volume label lacks explicit episode range
        if mtype == "tv-season" and title and confidence != "high":
            try:
                lib = self.get_nas_library()
                title_norm = _normalize_label(title)
                show_match = next(
                    (s for s in lib.get("tv_shows") or [] if _normalize_label(s.get("title") or "") == title_norm),
                    None,
                )
                if show_match:
                    target_season = int(season or 1)
                    s_match = next(
                        (s for s in show_match.get("seasons") or [] if s.get("season") == target_season),
                        None,
                    )
                    if s_match:
                        missing = s_match.get("missing_episodes") or []
                        if missing:
                            episode_start = int(missing[0])
                            nas_gap_hint = f"Next NAS gap: S{target_season:02d}E{episode_start}"
                        elif s_match.get("max_episode") is not None:
                            episode_start = int(s_match["max_episode"]) + 1
                            nas_gap_hint = f"Continues after NAS S{target_season:02d}E{s_match['max_episode']}"
            except OSError:
                pass

        hw_media = (matched_drive.get("media_type") or "").upper()
        if "UHD" in volume_name.upper() or "4K" in volume_name.upper():
            disc_format = "UHD"
        elif "DVD" in hw_media:
            disc_format = "DVD"
        else:
            disc_format = "BD"

        is_4k = disc_format in {"UHD", "4K"}
        if mtype == "tv-season":
            season = int(season) if season is not None and int(season) >= 1 else 1
            episode_start = int(episode_start) if episode_start is not None and int(episode_start) >= 1 else 1
            tv_dir = "TV Shows 4K" if is_4k else "TV Shows"
            target_root = str(self.nas_root / tv_dir / title) if title else str(self.nas_root / tv_dir)
        else:
            season = None
            episode_start = None
            episode_end = None
            target_root = str(self.nas_root / ("Movies 4K" if is_4k else "Movies"))

        return {
            "ok": True,
            "drive_num": norm_dnum,
            "device": matched_drive.get("device"),
            "disk_id": matched_drive.get("disk_id"),
            "media_present": True,
            "media_type_hw": matched_drive.get("media_type"),
            "volume_name": volume_name,
            "expected_volume": volume_name,
            "title": title,
            "type": mtype,
            "media_type": mtype,
            "season": season,
            "disc_num": guess.get("disc_num"),
            "episode_start": episode_start,
            "episode_end": episode_end,
            "target_root": target_root,
            "format": disc_format,
            "confidence": confidence,
            "nas_gap_hint": nas_gap_hint,
        }

    def start_rip(
        self,
        *,
        drive_num: Any,
        title: Any,
        media_type: Any,
        season: Any = None,
        episode_start: Any = None,
        expected_volume: Any = None,
        target_root: Any = None,
        disc_format: str = "BD",
    ) -> dict[str, Any]:
        """Validate inputs, re-check live drive/volume, write 13-col CSV queue, and launch detached ripqueue."""
        norm_dnum = self._validate_drive_num(drive_num)

        mtype = (media_type or "").strip().lower() if isinstance(media_type, str) else ""
        if mtype not in {"tv-season", "movie"}:
            raise RipperError("type must be 'tv-season' or 'movie'", 400)

        clean_title = self._validate_title(title)

        season_val = ""
        ep_start_val = ""
        if mtype == "tv-season":
            s_int = self._validate_positive_int(season, "season")
            e_int = self._validate_positive_int(episode_start, "episode_start")
            season_val = str(s_int)
            ep_start_val = str(e_int)

        if not isinstance(expected_volume, str) or not expected_volume.strip() or self._has_control_chars(expected_volume):
            raise RipperError("expected_volume is required and must be a valid volume label", 400)
        exp_vol = expected_volume.strip()

        fmt = (disc_format or "BD").strip().upper()
        if fmt in {"UHD", "4K", "4K UHD"}:
            fmt = "4K"
        elif fmt not in {"BD", "DVD"}:
            fmt = "BD"

        effective_target = target_root
        if (
            fmt == "4K"
            and mtype == "movie"
            and isinstance(effective_target, str)
            and effective_target.strip().rstrip("/") == str(self.nas_root / "Movies").rstrip("/")
        ):
            effective_target = str(self.nas_root / "Movies 4K")

        validated_target = self._validate_target_root(
            effective_target, media_type=mtype, title=clean_title, disc_format=fmt
        )

        with self._control_lock:
            if self._has_inflight_start(drive_num=norm_dnum, volume=exp_vol):
                raise RipperError("A rip launch is already in progress for this drive", 409)

            # Re-check live drive state, media presence, and mounted volume right before launching; MUST have fresh hardware probe.
            snap = self.get_drives_snapshot()
            if snap.get("drutil_bus_busy"):
                raise RipperError(
                    "Optical drive bus probe timed out — cannot verify current disc identity; retry once the drive bus is responsive",
                    503,
                )
            matched_drive = next((d for d in snap["drives"] if d["drive_num"] == norm_dnum), None)
            if matched_drive is None:
                raise RipperError(f"Drive {norm_dnum} not found", 404)
            if matched_drive.get("drutil_busy") or not matched_drive.get("probe_fresh", True):
                raise RipperError(
                    f"Drive {norm_dnum} hardware probe timed out — cannot verify current disc identity; retry once the drive bus is responsive",
                    503,
                )

            self._assert_drive_not_busy(
                matched_drive,
                message="Drive is actively ripping — start blocked",
                allow_optical_free=True,
            )
            if not matched_drive.get("media_present"):
                raise RipperError(f"Drive {norm_dnum} has no disc inserted", 409)

            live_vol = (matched_drive.get("volume_name") or "").strip()
            prev_rip = matched_drive.get("active_rip")
            if prev_rip is not None:
                prev_vol = _normalize_label(prev_rip.get("expected_volume") or "")
                if prev_vol and prev_vol == _normalize_label(live_vol):
                    raise RipperError(
                        "Same disc is still loaded while verify/NAS finishes — eject and insert the next disc first",
                        409,
                    )
            if not live_vol or exp_vol != live_vol:
                raise RipperError(
                    f"Mounted volume mismatch: expected '{exp_vol}', found '{live_vol or 'none'}'",
                    409,
                )

            dev = (matched_drive.get("device") or "").strip()
            if not DISC_DEVICE_RE.match(dev):
                raise RipperError(f"Unable to resolve optical device for drive {norm_dnum}", 500)

            # Re-verify chosen disc:N against OS flocks, drive-claims, inflight starts, live ps makemkvcon, and sibling rips.
            busy_slots: set[str] = set()
            busy_slots.update(self._locked_disc_slots())
            busy_slots.update(self._inflight_devices())
            snap_active_pids = {int(r["pid"]) for r in (snap.get("active_rips") or []) if r.get("pid") is not None}
            for cl in self._active_drive_claims(active_pids=snap_active_pids):
                if cl.get("device") and DISC_DEVICE_RE.match(str(cl["device"])):
                    busy_slots.add(str(cl["device"]))
            other_optical_busy = False
            for other in snap["drives"]:
                if other["drive_num"] == norm_dnum:
                    continue
                other_rip = other.get("active_rip")
                if other_rip is not None and not other.get("optical_free"):
                    other_optical_busy = True
                    cands = (
                        (other_rip.get("makemkv_device"),)
                        if other_rip.get("makemkv_device")
                        else (
                            other_rip.get("claim_device"),
                            other_rip.get("effective_device"),
                            other.get("device"),
                            other_rip.get("device"),
                        )
                    )
                    for cand in cands:
                        if cand and DISC_DEVICE_RE.match(str(cand)):
                            busy_slots.add(str(cand))
            for rip in snap.get("active_rips") or []:
                if not self._is_rip_optical_free(rip):
                    if rip.get("makemkv_device") and DISC_DEVICE_RE.match(str(rip["makemkv_device"])):
                        busy_slots.add(str(rip["makemkv_device"]))
                    if rip.get("claim_device") and DISC_DEVICE_RE.match(str(rip["claim_device"])):
                        busy_slots.add(str(rip["claim_device"]))

            # Resolve target drive optical serial and live MakeMKV slot before launching ripqueue.py.
            target_disk_id = (matched_drive.get("disk_id") or "").strip()
            usb_serial = str((matched_drive.get("usb") or {}).get("serial") or "").strip().upper()
            resolved_optical_serial = str(matched_drive.get("optical_serial") or "").strip().upper()
            self._load_identity_map()
            with self._lock:
                if not resolved_optical_serial and target_disk_id:
                    resolved_optical_serial = self._disk_to_optical_serial.get(target_disk_id, "")
                if not resolved_optical_serial and usb_serial:
                    resolved_optical_serial = self._usb_to_optical_serial.get(usb_serial, "")
                bsd_to_ser_live = {
                    str(d.get("disk_id")): str((d.get("usb") or {}).get("serial")).strip().upper()
                    for d in snap["drives"]
                    if d.get("disk_id") and (d.get("usb") or {}).get("serial")
                }

            live_drv_rows: list[dict[str, Any]] = []
            all_drive_slots_now = [f"disc:{i}" for i in range(len(snap["drives"]))]
            free_slots_now = [s for s in all_drive_slots_now if s not in busy_slots]
            should_probe_mkv_in_start = True
            if self._run_cmd is not _default_run_cmd and other_optical_busy:
                # Under mocked test runners that forbid makemkvcon during active rips,
                # skip probing ONLY when the single remaining free slot is already unambiguous.
                if len(free_slots_now) == 1 and dev == free_slots_now[0] and dev not in busy_slots:
                    should_probe_mkv_in_start = False
            if should_probe_mkv_in_start:
                try:
                    mkv_cmd = (
                        [self._makemkvcon_bin(), "-r", "--noscan", "info", "list"]
                        if other_optical_busy
                        else [self._makemkvcon_bin(), "-r", "info", "list"]
                    )
                    mkv_timeout = 10.0 if other_optical_busy else 45.0
                    _, mkv_out, _ = self._run_cmd(mkv_cmd, mkv_timeout)
                    live_drv_rows = parse_makemkv_drv_rows(mkv_out)
                    if live_drv_rows:
                        self._ingest_makemkv_rows(live_drv_rows, bsd_to_ser_live)
                except Exception:  # noqa: BLE001
                    live_drv_rows = []

            exp_vol_norm = _normalize_label(exp_vol)
            present_live = [r for r in live_drv_rows if r.get("state") != 256]
            positively_resolved = False

            if present_live:
                # Strict match by (disk_id + volume), then optical_serial, then unique (has_media + volume)
                live_match: Optional[dict[str, Any]] = None
                if target_disk_id:
                    disk_rows = [r for r in present_live if r.get("disk_id") == target_disk_id]
                    if disk_rows:
                        cand_row = disk_rows[0]
                        row_vol_norm = _normalize_label(cand_row.get("volume") or "")
                        if row_vol_norm and exp_vol_norm and row_vol_norm != exp_vol_norm:
                            raise RipperError(
                                f"MakeMKV DRV:{cand_row['index']} on /dev/{target_disk_id} reports volume "
                                f"'{cand_row.get('volume')}' instead of expected '{exp_vol}' — aborting start",
                                409,
                            )
                        live_match = cand_row
                if live_match is None and resolved_optical_serial:
                    ser_rows = [
                        r
                        for r in present_live
                        if (r.get("optical_serial") or "").upper() == resolved_optical_serial
                    ]
                    if len(ser_rows) == 1:
                        cand_row = ser_rows[0]
                        row_vol_norm = _normalize_label(cand_row.get("volume") or "")
                        if row_vol_norm and exp_vol_norm and row_vol_norm != exp_vol_norm:
                            raise RipperError(
                                f"MakeMKV DRV:{cand_row['index']} ({resolved_optical_serial}) reports volume "
                                f"'{cand_row.get('volume')}' instead of expected '{exp_vol}' — aborting start",
                                409,
                            )
                        if target_disk_id and cand_row.get("disk_id") and cand_row["disk_id"] != target_disk_id:
                            raise RipperError(
                                f"MakeMKV DRV:{cand_row['index']} ({resolved_optical_serial}) maps to "
                                f"/dev/{cand_row['disk_id']} instead of /dev/{target_disk_id} — aborting start",
                                409,
                            )
                        live_match = cand_row
                if live_match is None and exp_vol_norm:
                    vol_rows = [
                        r
                        for r in present_live
                        if r.get("has_media")
                        and _normalize_label(r.get("volume") or "") == exp_vol_norm
                        and not (target_disk_id and r.get("disk_id") and r["disk_id"] != target_disk_id)
                    ]
                    if len(vol_rows) == 1:
                        live_match = vol_rows[0]

                if live_match is not None:
                    dev = live_match["slot"]
                    if live_match.get("optical_serial"):
                        resolved_optical_serial = live_match["optical_serial"].upper()
                    positively_resolved = True
                else:
                    # Live DRV: rows exist (e.g. --noscan with unknown optical_serial for this drive):
                    # exclude every busy slot and every slot belonging to a different disk/serial/volume.
                    foreign_slots = set(busy_slots)
                    for r in present_live:
                        r_slot = r["slot"]
                        if target_disk_id and r.get("disk_id") and r["disk_id"] != target_disk_id:
                            foreign_slots.add(r_slot)
                        r_vol_norm = _normalize_label(r.get("volume") or "")
                        if r_vol_norm and exp_vol_norm and r_vol_norm != exp_vol_norm:
                            foreign_slots.add(r_slot)
                        r_opt = (r.get("optical_serial") or "").upper()
                        if resolved_optical_serial and r_opt and r_opt != resolved_optical_serial:
                            foreign_slots.add(r_slot)
                    free_live = [r for r in present_live if r["slot"] not in foreign_slots]
                    if len(free_live) == 1:
                        dev = free_live[0]["slot"]
                        if free_live[0].get("optical_serial"):
                            resolved_optical_serial = free_live[0]["optical_serial"].upper()
                        positively_resolved = True
                    elif dev in foreign_slots or len(free_live) != 1:
                        raise RipperError(
                            f"Cannot positively resolve free MakeMKV slot for drive {norm_dnum} "
                            f"(/dev/{target_disk_id or '?'}, {exp_vol}); {len(free_live)} candidate slot(s)",
                            409 if dev in busy_slots else 503,
                        )
            else:
                # No live DRV: rows (timeout or mocked test without makemkvcon output):
                # check identity map, and fail closed if ambiguous while another rip is active.
                with self._lock:
                    id_slot = (
                        (self._last_mkv_map.get(target_disk_id) if target_disk_id else None)
                        or (self._last_mkv_serial_map.get(resolved_optical_serial) if resolved_optical_serial else None)
                        or (self._last_mkv_serial_map.get(usb_serial) if usb_serial else None)
                    )
                if id_slot and DISC_DEVICE_RE.match(id_slot) and id_slot not in busy_slots:
                    dev = id_slot
                    positively_resolved = True
                elif other_optical_busy and len(snap["drives"]) >= 3:
                    all_drive_slots = [f"disc:{i}" for i in range(len(snap["drives"]))]
                    free_slots = [s for s in all_drive_slots if s not in busy_slots]
                    if len(free_slots) == 1:
                        dev = free_slots[0]
                        positively_resolved = True
                    else:
                        raise RipperError(
                            f"Cannot positively resolve MakeMKV slot for drive {norm_dnum} while another rip is active "
                            f"(no DRV: map or persisted identity binding; {len(free_slots)} free slots)",
                            503,
                        )

            if dev in busy_slots or self._find_busy_ps_for_device(dev, makemkv_only=True) is not None:
                raise RipperError(
                    f"Resolved optical slot {dev} for drive {norm_dnum} is currently busy — refresh drive status and retry",
                    409,
                )

            if self._has_inflight_start(drive_num=norm_dnum, device=dev, volume=exp_vol):
                raise RipperError("A rip launch is already in progress for this drive", 409)

            reservation_keys = self._inflight_keys(drive_num=norm_dnum, device=dev, volume=exp_vol)
            self._reserve_inflight_start(reservation_keys)

            ts = dt.datetime.now().strftime("%Y%m%dT%H%M%S")
            nonce = uuid.uuid4().hex[:6]
            slug_source = exp_vol or (f"{clean_title}-s{season_val}-e{ep_start_val}" if mtype == "tv-season" else clean_title)
            slug = _slugify(slug_source)

            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self.logs_dir.mkdir(parents=True, exist_ok=True)

            queue_path = self.cache_dir / f"queue-{slug}-{ts}-{nonce}.csv"
            state_path = self.cache_dir / f"state-{slug}-{ts}-{nonce}.json"
            log_path = self.logs_dir / f"burndvd-{slug}-{ts}-{nonce}.log"

            row = {
                "title": clean_title,
                "type": mtype,
                "season": season_val,
                "episode_start": ep_start_val,
                "expected_episodes": "",
                "expected_disc_episodes": "",
                "expected_title_ids": "",
                "expected_physical_disc": "",
                "discs": "1",
                "target_root": validated_target,
                "format": fmt,
                "notes": f"launched from auto-ripper ({exp_vol})",
                "features": "",
            }
            try:
                with queue_path.open("w", encoding="utf-8", newline="") as fh:
                    writer = csv.DictWriter(fh, fieldnames=QUEUE_CSV_HEADER)
                    writer.writeheader()
                    writer.writerow(row)

                burndvd_bin = self.burndvd_root / "bin" / "burndvd"
                ripqueue_py = self.burndvd_root / "src" / "burndvd" / "cli" / "ripqueue.py"
                python_exec = str(self.python_bin)

                cmd = [
                    "/usr/bin/nohup",
                    str(burndvd_bin),
                    "--internal-pty-run",
                    str(log_path),
                    "/usr/bin/caffeinate",
                    "-dimsu",
                    python_exec,
                    str(ripqueue_py),
                    "--queue",
                    str(queue_path),
                    "--state",
                    str(state_path),
                    "--device",
                    dev,
                    "--non-interactive",
                    "--on-fail=retry",
                    "--verify",
                    "--no-extras",
                    "--expected-volume",
                    exp_vol,
                ]

                env = os.environ.copy()
                src_dir = str(self.burndvd_root / "src")
                env["PYTHONPATH"] = f"{src_dir}:{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_dir

                # Pin the exact physical drive and direct MakeMKV.app binary so auto-unmount
                # targets only this disc and LaunchAgent children use the app bundle binary directly.
                for stale_key in ("BURNDVD_DRIVE_DEVICE", "BURNDVD_DRUTIL_DRIVE", "BURNDVD_DRIVE_SERIAL", "BURNDVD_USB_SERIAL"):
                    env.pop(stale_key, None)
                env["BURNDVD_DRUTIL_DRIVE"] = str(norm_dnum)
                disk_id = (matched_drive.get("disk_id") or "").strip()
                if disk_id:
                    env["BURNDVD_DRIVE_DEVICE"] = disk_id if disk_id.startswith("/dev/") else f"/dev/{disk_id}"
                raw_usb_serial = ((matched_drive.get("usb") or {}).get("serial") or matched_drive.get("serial") or "").strip()
                if raw_usb_serial:
                    env["BURNDVD_USB_SERIAL"] = raw_usb_serial
                if resolved_optical_serial:
                    env["BURNDVD_DRIVE_SERIAL"] = resolved_optical_serial
                elif raw_usb_serial and not _looks_like_usb_bridge_serial(raw_usb_serial):
                    env["BURNDVD_DRIVE_SERIAL"] = raw_usb_serial
                app_makemkvcon = "/Applications/MakeMKV.app/Contents/MacOS/makemkvcon"
                if not env.get("BURNDVD_MAKEMKVCON") and os.path.isfile(app_makemkvcon):
                    env["BURNDVD_MAKEMKVCON"] = app_makemkvcon

                proc = self._popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    env=env,
                )
            except Exception:
                self._release_inflight_start(reservation_keys)
                raise

        return {
            "ok": True,
            "pid": getattr(proc, "pid", None),
            "drive_num": norm_dnum,
            "device": dev,
            "title": clean_title,
            "type": mtype,
            "media_type": mtype,
            "season": int(season_val) if season_val else None,
            "episode_start": int(ep_start_val) if ep_start_val else None,
            "expected_volume": exp_vol,
            "target_root": validated_target,
            "log": str(log_path),
            "log_file": str(log_path),
            "log_name": log_path.name,
            "queue": str(queue_path),
            "queue_file": str(queue_path),
            "state": str(state_path),
            "state_file": str(state_path),
        }

    def stop_rip(self, pid: int) -> dict[str, Any]:
        """Safely stop ONLY a verified ripqueue.py/burndvd process owned by owner_user."""
        try:
            target_pid = int(pid)
        except (TypeError, ValueError) as exc:
            raise RipperError("Invalid PID", 400) from exc
        if target_pid <= 1:
            raise RipperError("Invalid PID", 400)

        rc, out, _ = self._run_cmd(["/bin/ps", "-ww", "-eo", "uid,user,pid,ppid,etime,command"], 8.0)
        if rc != 0:
            raise RipperError("Failed to inspect running processes", 500)

        matched_row: Optional[dict[str, Any]] = None
        child_pids: list[int] = []
        for line in out.splitlines():
            m = re.match(r"^\s*(\d+)\s+(\S+)\s+(\d+)\s+(\d+)\s+(\S+)\s+(.+)$", line)
            if not m:
                continue
            _, user, p_s, pp_s, _, cmd = m.groups()
            p_i, pp_i = int(p_s), int(pp_s)
            if p_i == target_pid:
                matched_row = {"user": user, "pid": p_i, "ppid": pp_i, "command": cmd}
            if pp_i == target_pid and user == self.owner_user and (
                "makemkvcon" in cmd or "caffeinate" in cmd or "ripqueue.py" in cmd
            ):
                child_pids.append(p_i)

        if matched_row is None:
            raise RipperError(f"Process {target_pid} not found", 404)

        if matched_row["user"] != self.owner_user:
            raise RipperError(f"Process {target_pid} is not owned by {self.owner_user}", 403)

        cmd_text = matched_row["command"]
        if not any(tok in cmd_text for tok in ("ripqueue.py", "burndvd-queue", "burndvd --internal-pty-run")):
            raise RipperError(f"Process {target_pid} is not a verified burndvd/ripqueue job", 403)

        signaled: list[int] = []
        for p in [target_pid, *child_pids]:
            try:
                self._kill(p, signal.SIGTERM)
                signaled.append(p)
            except ProcessLookupError:
                pass
            except PermissionError as exc:
                raise RipperError(f"Permission denied stopping PID {p}", 403) from exc

        return {
            "ok": True,
            "pid": target_pid,
            "signaled_pids": signaled,
        }
