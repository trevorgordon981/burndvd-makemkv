"""Unit and integration tests for automatic TV post-rip loudness normalization."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
from types import SimpleNamespace
from unittest import mock

import pytest

from burndvd import loudness, ripper
from burndvd.cli import ripqueue
from burndvd.models import QueueItem


def _have_media_tools() -> bool:
    return all(
        loudness.resolve_tool(t) is not None
        for t in ("ffmpeg", "ffprobe", "mkvmerge")
    )


def _make_synthetic_mkv(
    dst: Path,
    *,
    channels: int = 2,
    volume_db: float = -12.0,
    duration_s: float = 5.0,
    track_title: str = "Stereo",
    with_subtitle: bool = True,
    with_chapters: bool = True,
) -> Path:
    """Create a real small MKV (video + audio + optional sub + chapters) via ffmpeg/mkvmerge."""
    ffm = loudness.resolve_tool("ffmpeg")
    mkvm = loudness.resolve_tool("mkvmerge")
    assert ffm and mkvm

    layout = "5.1" if channels == 6 else "stereo"
    codec = "ac3"
    raw_mkv = dst.parent / f".raw_{dst.name}"
    cmd = [
        ffm,
        "-nostdin",
        "-hide_banner",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=black:s=160x90:r=24:d={duration_s}",
        "-f",
        "lavfi",
        "-i",
        f"anoisesrc=d={duration_s}:c=pink:r=48000:a=1.0",
        "-af",
        f"aformat=channel_layouts={layout},volume={volume_db}dB",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        codec,
        "-ac",
        str(channels),
        "-metadata:s:a:0",
        "language=eng",
        "-metadata:s:a:0",
        f"title={track_title}",
        str(raw_mkv),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"ffmpeg synthetic build failed: {res.stderr}"

    mux_cmd = [mkvm, "-q", "-o", str(dst)]
    if with_chapters:
        chap_file = dst.parent / f".chapters_{dst.stem}.txt"
        chap_file.write_text(
            "CHAPTER01=00:00:00.000\nCHAPTER01NAME=Intro\n"
            "CHAPTER02=00:00:02.500\nCHAPTER02NAME=Main\n",
            encoding="utf-8",
        )
        mux_cmd.extend(["--chapters", str(chap_file)])
    mux_cmd.extend(
        [
            "--language",
            "1:eng",
            "--track-name",
            f"1:{track_title}",
            "--default-track",
            "1:1",
            str(raw_mkv),
        ]
    )
    if with_subtitle:
        srt = dst.parent / f".sub_{dst.stem}.srt"
        srt.write_text(
            "1\n00:00:00,500 --> 00:00:02,000\nHello world\n",
            encoding="utf-8",
        )
        mux_cmd.extend(["--language", "0:eng", str(srt)])
    res2 = subprocess.run(mux_cmd, capture_output=True, text=True, check=False)
    assert res2.returncode in (0, 1), f"mkvmerge synthetic build failed: {res2.stderr}"
    raw_mkv.unlink(missing_ok=True)
    return dst


class TestTitleAndParams:
    def test_clean_audio_track_title_preserves_presets_and_never_mentions_south_park(self):
        assert loudness.clean_audio_track_title("Surround 5.1", 6) == "Surround 5.1"
        assert loudness.clean_audio_track_title("Stereo", 2) == "Stereo"
        assert (
            loudness.clean_audio_track_title(
                "English Surround 5.1 - Matched to South Park (-23.10 LUFS)", 6
            )
            == "Surround 5.1"
        )
        assert (
            loudness.clean_audio_track_title(
                "English Stereo - Matched to South Park (-23.10 LUFS)", 2
            )
            == "Stereo"
        )
        assert (
            loudness.clean_audio_track_title(
                "English Stereo - Normalized (-23 LUFS)", 2
            )
            == "Stereo"
        )
        assert loudness.clean_audio_track_title("", 6, "5.1(side)") == "Surround 5.1"
        assert loudness.clean_audio_track_title(None, 2, "stereo") == "Stereo"

    def test_target_audio_params_bitrates(self):
        ch, br, flt = loudness.target_audio_params(6, "5.1(side)")
        assert ch == 6
        assert br == "384k"
        assert "5.1" in flt

        ch2, br2, flt2 = loudness.target_audio_params(2, "stereo")
        assert ch2 == 2
        assert br2 == "192k"
        assert flt2 == ""

    def test_parse_loudnorm_and_ebur128(self):
        sample_ln = """
[Parsed_loudnorm_0 @ 0x1] {
    "input_i" : "-18.42",
    "input_tp" : "-1.20",
    "input_lra" : "7.50",
    "input_thresh" : "-28.90",
    "output_i" : "-23.10",
    "output_tp" : "-1.50",
    "output_lra" : "7.50",
    "output_thresh" : "-33.50",
    "normalization_type" : "linear",
    "target_offset" : "0.12"
}
"""
        parsed = loudness.parse_loudnorm_json(sample_ln)
        assert parsed["input_i"] == pytest.approx(-18.42)
        assert parsed["target_offset"] == pytest.approx(0.12)

        sample_ebur = "Summary:\n  Integrated loudness:\n    I:         -23.1 LUFS\n    Threshold: -33.2 LUFS\n"
        assert loudness.parse_ebur128_i(sample_ebur) == pytest.approx(-23.1)


class TestHookGatingAndFailOpen:
    def test_movie_items_are_not_normalized(self):
        item = QueueItem(title="Interstellar", type="movie", discs=1, target_root="/tmp", format="4K")
        args = SimpleNamespace(no_loudness_norm=False)
        with mock.patch.object(loudness, "normalize_mkv_loudness") as m_norm:
            res = ripper.run_tv_loudness_postrip(args, item, ["/tmp/Interstellar.mkv"])
        assert res == []
        m_norm.assert_not_called()

    def test_no_loudness_norm_flag_disables_hook(self):
        item = QueueItem(title="Andor", type="tv-season", discs=1, target_root="/tmp", format="BD", season=1)
        args = SimpleNamespace(no_loudness_norm=True)
        with mock.patch.object(loudness, "normalize_mkv_loudness") as m_norm:
            res = ripper.run_tv_loudness_postrip(args, item, ["/tmp/Andor - S01E01.mkv"])
        assert res == []
        m_norm.assert_not_called()

    def test_parser_exposes_no_loudness_norm_default_false(self):
        parser = ripqueue.build_parser()
        ns = parser.parse_args([])
        assert ns.no_loudness_norm is False
        ns2 = parser.parse_args(["--no-loudness-norm"])
        assert ns2.no_loudness_norm is True

    def test_fail_open_on_tool_failure_never_raises_and_warns(self, tmp_path):
        fake = tmp_path / "Show - S01E01.mkv"
        fake.write_bytes(b"\x1a\x45\xdf\xa3original-media-bytes")
        warnings: list[str] = []
        with mock.patch.object(
            loudness, "measure_loudnorm_pass1", side_effect=RuntimeError("ffmpeg boom")
        ), mock.patch.object(
            loudness,
            "probe_media",
            return_value=(
                1200.0,
                [
                    {"index": 0, "codec_type": "video"},
                    {
                        "index": 1,
                        "codec_type": "audio",
                        "channels": 2,
                        "tags": {"language": "eng", "title": "Stereo"},
                        "disposition": {"default": 1},
                    },
                ],
            ),
        ):
            results = loudness.normalize_tv_files_postrip(
                [str(fake)],
                item_type="tv-season",
                enabled=True,
                warn_fn=warnings.append,
            )
        assert len(results) == 1
        assert results[0].status == "error"
        assert "ffmpeg boom" in results[0].error
        assert len(warnings) == 1
        assert fake.read_bytes() == b"\x1a\x45\xdf\xa3original-media-bytes"

    def test_run_finalize_calls_loudness_hook_for_tv_and_survives_error(self, tmp_path):
        dst = tmp_path / "Andor - S01E01.mkv"
        dst.write_bytes(b"x" * 2048)
        item = QueueItem(title="Andor", type="tv-season", discs=1, target_root="/tmp", format="BD", season=1)
        args = SimpleNamespace(
            verify=False,
            no_subocr=True,
            no_loudness_norm=False,
            state=None,
            log=str(tmp_path / "rip.log"),
            no_sound=True,
            disc_receipts=str(tmp_path / "receipts.jsonl"),
        )
        result = {"files": [str(dst)], "move_jobs": []}
        with mock.patch.object(
            ripper, "run_tv_loudness_postrip", side_effect=RuntimeError("boom")
        ) as m_hook, mock.patch.object(ripper, "run_subocr_postrip"):
            ok = ripper._run_finalize(args, result, item, 1)
        assert ok is True
        m_hook.assert_called_once()


@pytest.mark.skipif(not _have_media_tools(), reason="ffmpeg/ffprobe/mkvmerge unavailable")
class TestEndToEndSyntheticMkv:
    def test_stereo_offender_normalized_cleanly_with_streams_chapters_and_0644(self, tmp_path):
        mkv = _make_synthetic_mkv(
            tmp_path / "TestShow - S01E01.mkv",
            channels=2,
            volume_db=-6.0,  # loud (~ -14 to -16 LUFS), well outside +-1.5 dB of -23.10
            duration_s=6.0,
            track_title="Stereo",
            with_subtitle=True,
            with_chapters=True,
        )
        res = loudness.normalize_mkv_loudness(mkv)
        assert res.status == "normalized", f"unexpected status: {res}"
        assert res.bitrate == "192k"
        assert res.track_title == "Stereo"
        assert res.output_lufs is not None
        assert abs(res.output_lufs - loudness.TARGET_LUFS) <= 1.0

        # Verify file permissions are 0644
        mode = stat.S_IMODE(os.stat(mkv).st_mode)
        assert mode == 0o644

        # Verify streams, default flags, clean title, subtitles, and chapters preserved
        ffp = loudness.resolve_tool("ffprobe")
        mkvm = loudness.resolve_tool("mkvmerge")
        dur, streams = loudness.probe_media(mkv, ffprobe_bin=ffp)
        assert abs(dur - 6.0) <= 1.0
        videos = [s for s in streams if s["codec_type"] == "video"]
        audios = [s for s in streams if s["codec_type"] == "audio"]
        subs = [s for s in streams if s["codec_type"] == "subtitle"]
        assert len(videos) == 1
        assert len(audios) == 2
        assert len(subs) == 1

        # Track 0: prepended normalized AAC Stereo, default=1, clean title
        assert audios[0]["codec_name"] == "aac"
        assert audios[0]["disposition"]["default"] == 1
        title0 = audios[0]["tags"]["title"]
        assert title0 == "Stereo"
        assert "south park" not in title0.lower()
        assert "lufs" not in title0.lower()

        # Track 1: untouched original AC3 audio, flipped to default=0
        assert audios[1]["codec_name"] == "ac3"
        assert audios[1]["disposition"]["default"] == 0

        # Chapters preserved
        mkv_info = loudness.probe_mkvmerge_info(mkv, mkvmerge_bin=mkvm)
        assert mkv_info.get("chapters")

    def test_surround_51_offender_uses_384k_and_surround_title(self, tmp_path):
        mkv = _make_synthetic_mkv(
            tmp_path / "TestShow - S01E02.mkv",
            channels=6,
            volume_db=-24.0,  # quiet (~ -31 LUFS), > 1.5 dB below -23.10
            duration_s=6.0,
            track_title="Surround 5.1",
            with_subtitle=False,
            with_chapters=False,
        )
        res = loudness.normalize_mkv_loudness(mkv)
        assert res.status == "normalized", f"unexpected status: {res}"
        assert res.bitrate == "384k"
        assert res.track_title == "Surround 5.1"
        assert abs(res.output_lufs - loudness.TARGET_LUFS) <= 1.0

        ffp = loudness.resolve_tool("ffprobe")
        _, streams = loudness.probe_media(mkv, ffprobe_bin=ffp)
        audios = [s for s in streams if s["codec_type"] == "audio"]
        assert len(audios) == 2
        assert audios[0]["codec_name"] == "aac"
        assert audios[0]["channels"] == 6
        assert audios[0]["disposition"]["default"] == 1
        assert audios[0]["tags"]["title"] == "Surround 5.1"
        assert audios[1]["codec_name"] == "ac3"
        assert audios[1]["disposition"]["default"] == 0

    def test_within_threshold_file_is_skipped_untouched(self, tmp_path):
        # First normalize a file so its default track sits at ~-23.10 LUFS
        mkv = _make_synthetic_mkv(
            tmp_path / "TestShow - S01E03.mkv",
            channels=2,
            volume_db=-6.0,
            duration_s=6.0,
            track_title="Stereo",
            with_subtitle=False,
            with_chapters=False,
        )
        first = loudness.normalize_mkv_loudness(mkv)
        assert first.status == "normalized"
        mtime_before = mkv.stat().st_mtime_ns
        inode_before = mkv.stat().st_ino

        # Running a second time must detect it is within +-1.5 dB and skip untouched!
        second = loudness.normalize_mkv_loudness(mkv)
        assert second.status == "skipped_within_threshold"
        assert mkv.stat().st_ino == inode_before
        assert mkv.stat().st_mtime_ns == mtime_before
