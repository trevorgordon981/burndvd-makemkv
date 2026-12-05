"""Automatic post-rip EBU R128 loudness normalization for TV episodes.

Targets -23.10 LUFS (TP=-1.5, LRA=11) with a +-1.5 dB skip band so already
well-leveled discs are left untouched. When normalization is needed, all
original video, audio, subtitle, and chapter streams are preserved untouched,
and a normalized AAC track (384k for 5.1/6ch, 192k for stereo) is prepended
as the default audio track using the clean original audio preset name.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Callable, Optional

TARGET_LUFS = -23.10
TARGET_TP = -1.5
TARGET_LRA = 11.0
SKIP_THRESHOLD_DB = 1.5
VERIFY_TOLERANCE_DB = 1.0
STEREO_BITRATE = "192k"
SURROUND_BITRATE = "384k"
MID_CHANNEL_BITRATE = "256k"

_EXTRA_BIN_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin")

# Strip legacy suffixes or loudness annotations if ever encountered.
_LEGACY_SUFFIX_RE = re.compile(
    r"\s*[-–—]\s*(?:matched\s+to\s+[^()]+|normalized).*$",
    re.IGNORECASE,
)
_LUFS_PAREN_RE = re.compile(r"\s*\([^)]*lufs[^)]*\)", re.IGNORECASE)
_LANG_PREFIX_RE = re.compile(
    r"^(?:english|eng|japanese|jpn|spanish|spa|french|fre|fra|german|ger|deu)\s+",
    re.IGNORECASE,
)


@dataclass
class LoudnessResult:
    path: str
    status: str  # "normalized" | "skipped_within_threshold" | "skipped_non_tv" | "error"
    input_lufs: Optional[float] = None
    output_lufs: Optional[float] = None
    track_title: Optional[str] = None
    bitrate: Optional[str] = None
    error: str = ""


def resolve_tool(name: str, override: Optional[str] = None) -> Optional[str]:
    """Locate an executable on PATH or standard Homebrew/system bin dirs."""
    if override:
        if os.path.isfile(override) and os.access(override, os.X_OK):
            return override
        found = shutil.which(override)
        if found:
            return found
        return None
    found = shutil.which(name)
    if found:
        return found
    for d in _EXTRA_BIN_DIRS:
        cand = os.path.join(d, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def default_preset_title(
    channels: Optional[int], channel_layout: Optional[str] = None
) -> str:
    """Derive a clean MakeMKV-style audio preset name from channel count/layout."""
    layout = (channel_layout or "").lower()
    if channels is not None:
        if channels >= 8 or "7.1" in layout:
            return "Surround 7.1"
        if channels >= 5 or "5.1" in layout:
            return "Surround 5.1"
        if channels == 2 or "stereo" in layout:
            return "Stereo"
        if channels == 1 or "mono" in layout:
            return "Mono"
        if channels > 2:
            return f"Surround {channels}.0"
    if "7.1" in layout:
        return "Surround 7.1"
    if "5.1" in layout:
        return "Surround 5.1"
    if "mono" in layout:
        return "Mono"
    return "Stereo"


def clean_audio_track_title(
    raw_title: Optional[str],
    channels: Optional[int],
    channel_layout: Optional[str] = None,
) -> str:
    """Return a clean audio preset title, never containing show names or LUFS."""
    title = (raw_title or "").strip()
    if title:
        title = _LEGACY_SUFFIX_RE.sub("", title).strip()
        title = _LUFS_PAREN_RE.sub("", title).strip()
        # Strip leading language word if followed by a known preset name.
        stripped_lang = _LANG_PREFIX_RE.sub("", title).strip()
        if stripped_lang.lower() in (
            "surround 5.1",
            "surround 7.1",
            "stereo",
            "mono",
            "main audio",
        ):
            title = stripped_lang
        # Guard against any residual forbidden tokens or generic placeholder.
        low = title.lower()
        if (
            not title
            or "lufs" in low
            or "matched" in low
            or low == "main audio"
        ):
            title = ""
    if not title:
        return default_preset_title(channels, channel_layout)
    return title


def target_audio_params(
    channels: Optional[int], channel_layout: Optional[str] = None
) -> tuple[int, str, str]:
    """Return `(out_channels, bitrate, channel_filter)` for normalized AAC output."""
    ch = int(channels or 2)
    if ch >= 5:
        return 6, SURROUND_BITRATE, "aformat=channel_layouts=5.1"
    if ch in (3, 4):
        return ch, MID_CHANNEL_BITRATE, ""
    if ch == 1:
        return 1, STEREO_BITRATE, ""
    return 2, STEREO_BITRATE, ""


def select_primary_audio_stream(streams: list[dict]) -> Optional[dict]:
    """Select the primary English (or default) audio stream from ffprobe streams."""
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    if not audio:
        return None

    def _is_eng(s: dict) -> bool:
        lang = ((s.get("tags") or {}).get("language") or "").strip().lower()
        return lang in ("eng", "en", "und", "")

    def _is_default(s: dict) -> bool:
        return bool((s.get("disposition") or {}).get("default"))

    for pred in (
        lambda s: _is_default(s) and _is_eng(s),
        _is_eng,
        _is_default,
        lambda s: True,
    ):
        for st in audio:
            if pred(st):
                return st
    return audio[0]


def parse_loudnorm_json(stderr: str) -> dict[str, float]:
    """Extract and validate the JSON stats block from ffmpeg loudnorm output."""
    matches = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", stderr, re.DOTALL)
    if not matches:
        raise ValueError("loudnorm JSON stats block not found in ffmpeg output")
    raw = json.loads(matches[-1])
    parsed: dict[str, float] = {}
    for key in (
        "input_i",
        "input_tp",
        "input_lra",
        "input_thresh",
        "target_offset",
    ):
        val = float(raw[key])
        if not math.isfinite(val):
            raise ValueError(f"Non-finite loudnorm measurement for {key}: {raw[key]!r}")
        parsed[key] = val
    return parsed


def parse_ebur128_i(stderr: str) -> float:
    """Parse Summary integrated loudness (LUFS) from ffmpeg ebur128 output."""
    matches = re.findall(
        r"Summary:.*?I:\s*(-?\d+(?:\.\d+)?)\s*LUFS", stderr, re.DOTALL
    )
    if not matches:
        matches = re.findall(r"\bI:\s*(-?\d+(?:\.\d+)?)\s*LUFS", stderr)
    if not matches:
        raise ValueError("ebur128 integrated loudness not found in ffmpeg output")
    val = float(matches[-1])
    if not math.isfinite(val):
        raise ValueError(f"Non-finite ebur128 loudness: {val!r}")
    return val


def probe_media(
    path: Path, *, ffprobe_bin: str
) -> tuple[float, list[dict]]:
    """Return `(duration_s, streams)` from ffprobe JSON output."""
    res = subprocess.run(
        [
            ffprobe_bin,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_entries",
            "format=duration:stream=index,codec_type,codec_name,channels,channel_layout:stream_tags=title,language:stream_disposition=default",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if res.returncode != 0:
        err_msg = (res.stderr or "").strip()[:200]
        raise RuntimeError(f"ffprobe failed (rc={res.returncode}): {err_msg}")
    data = json.loads(res.stdout or "{}")
    dur_raw = (data.get("format") or {}).get("duration")
    dur = float(dur_raw) if dur_raw not in (None, "", "N/A") else 0.0
    streams = data.get("streams") or []
    return dur, streams


def probe_mkvmerge_info(path: Path, *, mkvmerge_bin: str) -> dict:
    """Inspect MKV track IDs and types via `mkvmerge -J`."""
    res = subprocess.run(
        [mkvmerge_bin, "-J", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if res.returncode != 0:
        err_msg = (res.stderr or res.stdout or "").strip()[:200]
        raise RuntimeError(f"mkvmerge -J failed (rc={res.returncode}): {err_msg}")
    return json.loads(res.stdout or "{}")


def measure_loudnorm_pass1(
    path: Path,
    stream_index: int,
    *,
    ffmpeg_bin: str,
    target_lufs: float = TARGET_LUFS,
    target_tp: float = TARGET_TP,
    target_lra: float = TARGET_LRA,
    channel_filter: str = "",
) -> dict[str, float]:
    """Run pass-1 ffmpeg loudnorm analysis on the selected audio stream."""
    af_parts = []
    if channel_filter:
        af_parts.append(channel_filter)
    af_parts.append(
        f"loudnorm=I={target_lufs:.2f}:TP={target_tp:.1f}:LRA={target_lra:.1f}:print_format=json"
    )
    cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-v",
        "info",
        "-i",
        str(path),
        "-map",
        f"0:{stream_index}",
        "-vn",
        "-sn",
        "-dn",
        "-af",
        ",".join(af_parts),
        "-f",
        "null",
        "-",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if res.returncode != 0:
        err_msg = (res.stderr or "").strip()[-240:]
        raise RuntimeError(f"ffmpeg loudnorm pass 1 failed (rc={res.returncode}): {err_msg}")
    return parse_loudnorm_json(res.stderr or "")


def render_normalized_aac(
    src: Path,
    dst_audio: Path,
    stream_index: int,
    stats: dict[str, float],
    *,
    out_channels: int,
    bitrate: str,
    channel_filter: str,
    ffmpeg_bin: str,
    target_lufs: float = TARGET_LUFS,
    target_tp: float = TARGET_TP,
    target_lra: float = TARGET_LRA,
) -> None:
    """Render pass-2 normalized AAC track to `dst_audio` (.mka)."""
    af_parts = []
    if channel_filter:
        af_parts.append(channel_filter)
    af_parts.append(
        "loudnorm="
        f"I={target_lufs:.2f}:TP={target_tp:.1f}:LRA={target_lra:.1f}:"
        f"measured_I={stats['input_i']:.2f}:"
        f"measured_TP={stats['input_tp']:.2f}:"
        f"measured_LRA={stats['input_lra']:.2f}:"
        f"measured_thresh={stats['input_thresh']:.2f}:"
        f"offset={stats['target_offset']:.2f}:"
        "linear=true:print_format=json"
    )
    af_parts.append("aresample=48000")
    cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-y",
        "-v",
        "info",
        "-i",
        str(src),
        "-map",
        f"0:{stream_index}",
        "-vn",
        "-sn",
        "-dn",
        "-af",
        ",".join(af_parts),
        "-c:a",
        "aac",
        "-b:a",
        bitrate,
        "-ac",
        str(out_channels),
        "-ar",
        "48000",
        str(dst_audio),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if res.returncode != 0:
        err_msg = (res.stderr or "").strip()[-240:]
        raise RuntimeError(f"ffmpeg loudnorm pass 2 failed (rc={res.returncode}): {err_msg}")
    if not dst_audio.is_file() or dst_audio.stat().st_size <= 0:
        raise RuntimeError("ffmpeg pass 2 produced an empty normalized audio file")


def measure_ebur128_lufs(
    path: Path, *, audio_spec: str = "0:a:0", ffmpeg_bin: str
) -> float:
    """Independently measure integrated loudness of an audio track via ebur128."""
    cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-v",
        "info",
        "-i",
        str(path),
        "-map",
        audio_spec,
        "-vn",
        "-sn",
        "-dn",
        "-filter:a",
        "ebur128=framelog=quiet",
        "-f",
        "null",
        "-",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if res.returncode != 0:
        err_msg = (res.stderr or "").strip()[-240:]
        raise RuntimeError(f"ffmpeg ebur128 verify failed (rc={res.returncode}): {err_msg}")
    return parse_ebur128_i(res.stderr or "")


def build_mkvmerge_cmd(
    src: Path,
    norm_audio: Path,
    dst: Path,
    mkv_info: dict,
    *,
    track_title: str,
    language: str,
    mkvmerge_bin: str,
) -> list[str]:
    """Build mkvmerge command preserving all original streams & prepending normalized audio."""
    tracks = mkv_info.get("tracks") or []
    video_ids = [t["id"] for t in tracks if t.get("type") == "video"]
    audio_ids = [t["id"] for t in tracks if t.get("type") == "audio"]
    sub_ids = [t["id"] for t in tracks if t.get("type") == "subtitles"]
    other_ids = [
        t["id"]
        for t in tracks
        if t.get("type") not in ("video", "audio", "subtitles")
    ]

    cmd: list[str] = [mkvmerge_bin, "-q", "-o", str(dst)]
    # Clear default flag on all original audio tracks while keeping everything else untouched.
    for aid in audio_ids:
        cmd.extend(["--default-track", f"{aid}:0"])
    cmd.append(str(src))

    # Add prepended normalized AAC audio track as default.
    lang_code = (language or "eng").strip() or "eng"
    cmd.extend(
        [
            "--language",
            f"0:{lang_code}",
            "--track-name",
            f"0:{track_title}",
            "--default-track",
            "0:1",
            "--forced-display-flag",
            "0:0",
            str(norm_audio),
        ]
    )

    order: list[str] = []
    order.extend(f"0:{vid}" for vid in video_ids)
    order.append("1:0")
    order.extend(f"0:{aid}" for aid in audio_ids)
    order.extend(f"0:{sid}" for sid in sub_ids)
    order.extend(f"0:{oid}" for oid in other_ids)
    if order:
        cmd.extend(["--track-order", ",".join(order)])
    return cmd


def normalize_mkv_loudness(
    path: str | Path,
    *,
    target_lufs: float = TARGET_LUFS,
    target_tp: float = TARGET_TP,
    target_lra: float = TARGET_LRA,
    threshold_db: float = SKIP_THRESHOLD_DB,
    verify_tolerance_db: float = VERIFY_TOLERANCE_DB,
    ffmpeg_bin: Optional[str] = None,
    ffprobe_bin: Optional[str] = None,
    mkvmerge_bin: Optional[str] = None,
) -> LoudnessResult:
    """Normalize a single TV MKV to -23.10 LUFS if outside +-1.5 dB, atomically."""
    src = Path(path)
    if not src.is_file():
        return LoudnessResult(str(src), "error", error="file not found")
    try:
        with open(src, "rb") as fh:
            magic = fh.read(4)
    except OSError as exc:
        return LoudnessResult(str(src), "error", error=f"unreadable file: {exc}")
    if magic != b"\x1a\x45\xdf\xa3":
        return LoudnessResult(str(src), "error", error="not a valid Matroska/EBML file")

    ffm = resolve_tool("ffmpeg", ffmpeg_bin)
    ffp = resolve_tool("ffprobe", ffprobe_bin)
    mkvm = resolve_tool("mkvmerge", mkvmerge_bin)
    if not ffm or not ffp or not mkvm:
        missing = [
            n
            for n, b in (("ffmpeg", ffm), ("ffprobe", ffp), ("mkvmerge", mkvm))
            if not b
        ]
        return LoudnessResult(
            str(src), "error", error="missing required tools: " + ", ".join(missing)
        )

    try:
        src_dur, src_streams = probe_media(src, ffprobe_bin=ffp)
        primary = select_primary_audio_stream(src_streams)
        if primary is None:
            return LoudnessResult(str(src), "error", error="no audio streams found")

        orig_video_count = sum(1 for s in src_streams if s.get("codec_type") == "video")
        orig_audio_count = sum(1 for s in src_streams if s.get("codec_type") == "audio")
        orig_sub_count = sum(1 for s in src_streams if s.get("codec_type") == "subtitle")

        tags = primary.get("tags") or {}
        raw_title = tags.get("title")
        lang = (tags.get("language") or "eng").strip() or "eng"
        ch = primary.get("channels")
        layout = primary.get("channel_layout")
        clean_title = clean_audio_track_title(raw_title, ch, layout)
        out_channels, bitrate, ch_filter = target_audio_params(ch, layout)

        stats = measure_loudnorm_pass1(
            src,
            int(primary["index"]),
            ffmpeg_bin=ffm,
            target_lufs=target_lufs,
            target_tp=target_tp,
            target_lra=target_lra,
            channel_filter=ch_filter,
        )
        input_lufs = stats["input_i"]

        if abs(input_lufs - target_lufs) <= threshold_db:
            return LoudnessResult(
                path=str(src),
                status="skipped_within_threshold",
                input_lufs=input_lufs,
                output_lufs=input_lufs,
                track_title=clean_title,
                bitrate=bitrate,
            )

        mkv_info = probe_mkvmerge_info(src, mkvmerge_bin=mkvm)

        tmp_mkv = src.parent / f".{src.name}.loudnorm.{os.getpid()}.mkv"
        tmp_mkv.unlink(missing_ok=True)
        try:
            with tempfile.TemporaryDirectory(prefix="burndvd-loudnorm-") as tdir:
                norm_audio = Path(tdir) / "normalized.mka"
                render_normalized_aac(
                    src,
                    norm_audio,
                    int(primary["index"]),
                    stats,
                    out_channels=out_channels,
                    bitrate=bitrate,
                    channel_filter=ch_filter,
                    ffmpeg_bin=ffm,
                    target_lufs=target_lufs,
                    target_tp=target_tp,
                    target_lra=target_lra,
                )
                mux_cmd = build_mkvmerge_cmd(
                    src,
                    norm_audio,
                    tmp_mkv,
                    mkv_info,
                    track_title=clean_title,
                    language=lang,
                    mkvmerge_bin=mkvm,
                )
                mux_res = subprocess.run(
                    mux_cmd, capture_output=True, text=True, timeout=1800
                )
                if mux_res.returncode not in (0, 1):
                    msg = (mux_res.stderr or mux_res.stdout or "").strip()[:240]
                    raise RuntimeError(f"mkvmerge exit {mux_res.returncode}: {msg}")

            if not tmp_mkv.is_file() or tmp_mkv.stat().st_size <= 0:
                raise RuntimeError("mkvmerge produced empty output")

            # Verify output streams, duration, and loudness before atomic swap.
            out_dur, out_streams = probe_media(tmp_mkv, ffprobe_bin=ffp)
            out_video_count = sum(
                1 for s in out_streams if s.get("codec_type") == "video"
            )
            out_audio = [s for s in out_streams if s.get("codec_type") == "audio"]
            out_sub_count = sum(
                1 for s in out_streams if s.get("codec_type") == "subtitle"
            )
            if out_video_count != orig_video_count:
                raise RuntimeError(
                    f"video stream count mismatch ({out_video_count} vs {orig_video_count})"
                )
            if len(out_audio) != orig_audio_count + 1:
                raise RuntimeError(
                    f"audio stream count mismatch ({len(out_audio)} vs {orig_audio_count + 1})"
                )
            if out_sub_count != orig_sub_count:
                raise RuntimeError(
                    f"subtitle stream count mismatch ({out_sub_count} vs {orig_sub_count})"
                )
            if not (out_audio[0].get("disposition") or {}).get("default"):
                raise RuntimeError("prepended normalized audio track is not marked default")
            if any((s.get("disposition") or {}).get("default") for s in out_audio[1:]):
                raise RuntimeError("original audio track still marked default")

            if src_dur > 0:
                dur_tol = max(2.0, 0.005 * src_dur)
                if out_dur <= 0 or abs(out_dur - src_dur) > dur_tol:
                    raise RuntimeError(
                        f"duration mismatch ({out_dur:.2f}s vs {src_dur:.2f}s)"
                    )

            out_lufs = measure_ebur128_lufs(tmp_mkv, audio_spec="0:a:0", ffmpeg_bin=ffm)
            if abs(out_lufs - target_lufs) > verify_tolerance_db:
                raise RuntimeError(
                    f"verified output loudness {out_lufs:.2f} LUFS outside "
                    f"+-{verify_tolerance_db:.1f} dB of {target_lufs:.2f} LUFS"
                )

            os.chmod(tmp_mkv, 0o644)
            try:
                tfd = os.open(str(tmp_mkv), os.O_RDONLY)
                try:
                    os.fsync(tfd)
                finally:
                    os.close(tfd)
            except OSError:
                pass
            os.replace(tmp_mkv, src)
            try:
                dfd = os.open(str(src.parent), os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            except OSError:
                pass

            return LoudnessResult(
                path=str(src),
                status="normalized",
                input_lufs=input_lufs,
                output_lufs=out_lufs,
                track_title=clean_title,
                bitrate=bitrate,
            )
        finally:
            try:
                tmp_mkv.unlink(missing_ok=True)
            except OSError:
                pass
    except Exception as exc:
        return LoudnessResult(
            path=str(src),
            status="error",
            error=f"{type(exc).__name__}: {exc}",
        )


def normalize_tv_files_postrip(
    files: list[str],
    *,
    item_type: str,
    enabled: bool = True,
    warn_fn: Optional[Callable[[str], None]] = None,
    info_fn: Optional[Callable[[str], None]] = None,
    **kwargs,
) -> list[LoudnessResult]:
    """Fail-open post-rip loudness hook for TV episodes (`item_type == 'tv-season'`)."""
    if not enabled or item_type != "tv-season" or not files:
        return []
    results: list[LoudnessResult] = []
    for fpath in files:
        if not str(fpath).lower().endswith(".mkv"):
            continue
        try:
            res = normalize_mkv_loudness(fpath, **kwargs)
        except Exception as exc:
            res = LoudnessResult(
                path=str(fpath),
                status="error",
                error=f"{type(exc).__name__}: {exc}",
            )
        results.append(res)
        if res.status == "error":
            if warn_fn is not None:
                warn_fn(f"{Path(fpath).name}: {res.error}")
        elif res.status == "normalized":
            if info_fn is not None:
                info_fn(
                    f"{Path(fpath).name}: normalized {res.input_lufs:.2f} -> "
                    f"{res.output_lufs:.2f} LUFS ({res.track_title}, AAC {res.bitrate})"
                )
        elif res.status == "skipped_within_threshold":
            if info_fn is not None:
                info_fn(
                    f"{Path(fpath).name}: already {res.input_lufs:.2f} LUFS "
                    f"(within +-{SKIP_THRESHOLD_DB:.1f} dB of {TARGET_LUFS:.2f})"
                )
    return results
