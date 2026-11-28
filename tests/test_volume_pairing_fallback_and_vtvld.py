"""Regression tests for normalized volume drive pairing, safe mkvmerge unmount, and HEVC videotoolbox_vld verify."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest

from burndvd import drive, fallback, models, ripper


class TestNormalizedVolumeDrivePairing:
    def test_normalize_volume_label_strips_hyphen_punctuation(self):
        assert drive._normalize_volume_label("Naruto Shippuden 159 - 165") == "naruto shippuden 159 165"
        assert drive._normalize_volume_label("Naruto Shippuden 159 165") == "naruto shippuden 159 165"
        assert drive._normalize_volume_label("  MY_DISC--01! ") == "my disc 01"

    def test_resolve_makemkv_device_matches_expected_volume_when_slots_reversed(self):
        drv_out = "\n".join(
            [
                'DRV:0,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOEQ41G4438","Naruto Shippuden 166 - 172",""',
                'DRV:1,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MO8Q4283637","Naruto Shippuden 159 - 165",""',
            ]
        )
        args = argparse.Namespace(
            device="disc:0",
            drive_device="/dev/disk5",
            drive_serial=None,
            expected_volume="Naruto Shippuden 159 165",
            makemkvcon="/opt/homebrew/bin/makemkvcon",
            state=None,
        )
        fake_res = subprocess.CompletedProcess([], 0, stdout=drv_out, stderr="")
        with mock.patch.object(drive.subprocess, "run", return_value=fake_res):
            resolved = drive.resolve_makemkv_device(args)
        assert str(resolved) == "disc:1"
        assert resolved.serial == "MO8Q4283637"
        assert resolved.verified is True

    def test_resolve_makemkv_device_overrides_stale_serial_contradicting_expected_volume(self):
        drv_out = "\n".join(
            [
                'DRV:0,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOEQ41G4438","Naruto Shippuden 166 - 172","/dev/rdisk6"',
                'DRV:1,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MO8Q4283637","Naruto Shippuden 159 - 165","/dev/rdisk5"',
            ]
        )
        args = argparse.Namespace(
            device="disc:0",
            drive_device="/dev/disk6",
            drive_serial="MOEQ41G4438",
            expected_volume="Naruto Shippuden 159 165",
            makemkvcon="/opt/homebrew/bin/makemkvcon",
            state=None,
        )
        fake_res = subprocess.CompletedProcess([], 0, stdout=drv_out, stderr="")
        with mock.patch.object(drive.subprocess, "run", return_value=fake_res):
            resolved = drive.resolve_makemkv_device(args)
        assert str(resolved) == "disc:1"
        assert resolved.serial == "MO8Q4283637"


class TestMkvmergeFallbackMultiDriveSafety:
    def test_fallback_uses_pinned_disk_node_and_refuses_foreign_volume(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wrong_vol = root / "Naruto Shippuden 152 158"
            (wrong_vol / "AACS").mkdir(parents=True)
            staging = root / "staging"
            args = argparse.Namespace(
                device="disc:1",
                drive_device="/dev/disk5",
                expected_volume="Naruto Shippuden 159 165",
            )
            item = models.QueueItem(
                title="Naruto Shippuden",
                type="tv-season",
                season=1,
                episode_start=159,
                discs=1,
                target_root=str(root / "nas"),
                format="BD",
            )
            with (
                mock.patch.object(fallback, "_resolve_drive_target", return_value=(1, "/dev/disk5", "")),
                mock.patch.object(fallback, "optical_mount_point", return_value=None),
                mock.patch.object(fallback, "mount_optical_readonly", return_value=wrong_vol),
                mock.patch.object(fallback, "unmount_blocking_volume") as mock_unmount,
            ):
                res = fallback.mkvmerge_fallback_rip(args, item, staging)

            assert res.ok is False
            assert "does not match expected volume" in res.error
            mock_unmount.assert_called_once_with(None, drive_idx=None, device_node="/dev/disk5")

    def test_fallback_does_not_unmount_preexisting_mount(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vol = root / "Naruto Shippuden 159 165"
            (vol / "AACS").mkdir(parents=True)
            args = argparse.Namespace(
                device="disc:1",
                drive_device="/dev/disk5",
                expected_volume="Naruto Shippuden 159 165",
            )
            item = models.QueueItem(
                title="Naruto Shippuden",
                type="tv-season",
                season=1,
                episode_start=159,
                discs=1,
                target_root=str(root / "nas"),
                format="BD",
            )
            with (
                mock.patch.object(fallback, "_resolve_drive_target", return_value=(1, "/dev/disk5", "")),
                mock.patch.object(fallback, "optical_mount_point", return_value=vol),
                mock.patch.object(fallback, "unmount_blocking_volume") as mock_unmount,
            ):
                res = fallback.mkvmerge_fallback_rip(args, item, root / "staging")

            assert res.ok is False
            assert "AACS" in res.error
            mock_unmount.assert_not_called()


class TestHevcVideotoolboxVerify:
    def test_hevc_uses_videotoolbox_vld_on_macos(self, tmp_path):
        mkv = tmp_path / "movie_4k.mkv"
        mkv.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 64)
        ffprobe_json = json.dumps(
            {
                "format": {"duration": "120.0"},
                "streams": [{"codec_type": "video", "codec_name": "hevc", "duration": "120.0"}],
            }
        )
        seen_cmds: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            seen_cmds.append(list(cmd))
            if "ffprobe" in str(cmd[0]):
                return subprocess.CompletedProcess(cmd, 0, stdout=ffprobe_json, stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="out_time_us=120000000\n", stderr="")

        with (
            mock.patch.object(ripper.sys, "platform", "darwin"),
            mock.patch.dict(os.environ, {"BURNDVD_HWACCEL_VERIFY": "1"}, clear=False),
            mock.patch.object(ripper.subprocess, "run", side_effect=fake_run),
        ):
            ok, msg = ripper._verify_single(str(mkv))

        assert ok is True, msg
        ffmpeg_cmd = seen_cmds[1]
        assert "-hwaccel" in ffmpeg_cmd
        assert "videotoolbox" in ffmpeg_cmd
        assert "-hwaccel_output_format" in ffmpeg_cmd
        assert "videotoolbox_vld" in ffmpeg_cmd

    def test_h264_uses_software_decode_even_on_macos(self, tmp_path):
        mkv = tmp_path / "episode_bd.mkv"
        mkv.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 64)
        ffprobe_json = json.dumps(
            {
                "format": {"duration": "1400.0"},
                "streams": [{"codec_type": "video", "codec_name": "h264", "duration": "1400.0"}],
            }
        )
        seen_cmds: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            seen_cmds.append(list(cmd))
            if "ffprobe" in str(cmd[0]):
                return subprocess.CompletedProcess(cmd, 0, stdout=ffprobe_json, stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="out_time_us=1400000000\n", stderr="")

        with (
            mock.patch.object(ripper.sys, "platform", "darwin"),
            mock.patch.object(ripper.subprocess, "run", side_effect=fake_run),
        ):
            ok, msg = ripper._verify_single(str(mkv))

        assert ok is True, msg
        assert "-hwaccel" not in seen_cmds[1]

    def test_hevc_falls_back_to_software_only_on_hwaccel_init_error(self, tmp_path):
        mkv = tmp_path / "movie_4k.mkv"
        mkv.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 64)
        ffprobe_json = json.dumps(
            {
                "format": {"duration": "120.0"},
                "streams": [{"codec_type": "video", "codec_name": "hevc", "duration": "120.0"}],
            }
        )
        seen_cmds: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            seen_cmds.append(list(cmd))
            if "ffprobe" in str(cmd[0]):
                return subprocess.CompletedProcess(cmd, 0, stdout=ffprobe_json, stderr="")
            if "-hwaccel" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 1, stdout="", stderr="Failed setup for format videotoolbox_vld: hwaccel initialisation returned error."
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="out_time_us=120000000\n", stderr="")

        with (
            mock.patch.object(ripper.sys, "platform", "darwin"),
            mock.patch.object(ripper.subprocess, "run", side_effect=fake_run),
        ):
            ok, msg = ripper._verify_single(str(mkv))

        assert ok is True, msg
        assert len(seen_cmds) == 3
        assert "-hwaccel" in seen_cmds[1]
        assert "-hwaccel" not in seen_cmds[2]

    def test_hevc_real_bitstream_corruption_never_falls_back(self, tmp_path):
        mkv = tmp_path / "corrupt_4k.mkv"
        mkv.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 64)
        ffprobe_json = json.dumps(
            {
                "format": {"duration": "120.0"},
                "streams": [{"codec_type": "video", "codec_name": "hevc", "duration": "120.0"}],
            }
        )
        seen_cmds: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            seen_cmds.append(list(cmd))
            if "ffprobe" in str(cmd[0]):
                return subprocess.CompletedProcess(cmd, 0, stdout=ffprobe_json, stderr="")
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="[hevc @ 0x1] CABAC_MAX_BIN : 7\nInvalid data found when processing input"
            )

        with (
            mock.patch.object(ripper.sys, "platform", "darwin"),
            mock.patch.object(ripper.subprocess, "run", side_effect=fake_run),
        ):
            ok, msg = ripper._verify_single(str(mkv))

        assert ok is False
        assert "Invalid data" in msg
        assert len(seen_cmds) == 2
