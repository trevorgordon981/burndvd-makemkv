"""Regression tests for Fox DVD non-monotonic DTS verify, dual-drive TV disc planning,
and sitcom bonus featurette filtering (2026-12-01).
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from burndvd import metadata, ripper
from burndvd.cli import checkrip
from burndvd.models import QueueItem
from burndvd.selection import disc_n_from_label, episode_bonus_split, select_titles


def _hms(seconds: int) -> str:
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    return f"{h}:{m:02d}:{s:02d}"


class TestBug1FoxDvdNonMonotonicDtsVerify(unittest.TestCase):
    def test_dts_stderr_classifier_accepts_only_null_muxer_dts(self):
        dts_only = (
            "[null @ 0xb3f04b200] Application provided invalid, non monotonically increasing dts to muxer in stream 0: 18 >= 18\n"
            "[null @ 0xb3f04b200] Application provided invalid, non monotonically increasing dts to muxer in stream 0: 23 >= 23\n"
            "Last message repeated 4 times\n"
        )
        self.assertTrue(ripper._is_only_non_monotonic_dts_stderr(dts_only))

        mixed_corrupt = dts_only + "[mpeg2video @ 0x1234] Invalid frame dimensions 0x0.\n"
        self.assertFalse(ripper._is_only_non_monotonic_dts_stderr(mixed_corrupt))
        self.assertFalse(ripper._is_only_non_monotonic_dts_stderr("Invalid data found when processing input"))
        self.assertFalse(ripper._is_only_non_monotonic_dts_stderr(""))

    def test_non_monotonic_dts_auto_remuxes_losslessly_and_passes_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            mkv = Path(tmp) / "B1_t00.mkv"
            mkv.write_bytes(b"fake-mkv-payload-bytes" * 64)

            dts_err = (
                "[null @ 0xb3f04b200] Application provided invalid, "
                "non monotonically increasing dts to muxer in stream 0: 18 >= 18\n"
            )
            calls: list[list[str]] = []

            def fake_run(cmd, capture_output=True, text=True, **kwargs):
                calls.append(list(cmd))
                if cmd[0] == ripper.FFMPEG_BIN:
                    # First call (before remux) hits Fox DVD non-monotonic DTS
                    if len([c for c in calls if c[0] == ripper.FFMPEG_BIN]) == 1:
                        return subprocess.CompletedProcess(
                            cmd, 0, stdout="out_time_us=1310000000\n", stderr=dts_err
                        )
                    # Post-remux strict ffmpeg pass is completely clean
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout="out_time_us=1310000000\n", stderr=""
                    )
                raise AssertionError(f"Unexpected command: {cmd}")

            remux_called: list[str] = []

            def fake_remux(path: str):
                remux_called.append(path)
                return True, ""

            with mock.patch.object(ripper, "_probe_verify_meta", return_value=(1310.0, "mpeg2video", None)), \
                 mock.patch.object(ripper, "_remux_mkv_timestamps_lossless", side_effect=fake_remux), \
                 mock.patch.object(ripper.subprocess, "run", side_effect=fake_run):
                ok, err = ripper._verify_single(str(mkv))

            self.assertTrue(ok, f"Expected clean verify after lossless remux, got: {err}")
            self.assertEqual(err, "")
            self.assertEqual(remux_called, [str(mkv)])

    def test_persistent_dts_after_remux_uses_genpts_passthrough_still_strict(self):
        with tempfile.TemporaryDirectory() as tmp:
            mkv = Path(tmp) / "B1_t02.mkv"
            mkv.write_bytes(b"fake-mkv-payload-bytes" * 64)
            dts_err = (
                "[null @ 0x8c8c3b200] Application provided invalid, "
                "non monotonically increasing dts to muxer in stream 0: 18 >= 18\n"
            )
            ff_cmds: list[list[str]] = []

            def fake_run(cmd, capture_output=True, text=True, **kwargs):
                ff_cmds.append(list(cmd))
                if "-fps_mode" in cmd:
                    # Relaxed muxer mode keeps -err_detect explode -xerror and decodes cleanly
                    self.assertIn("-err_detect", cmd)
                    self.assertIn("explode", cmd)
                    self.assertIn("-xerror", cmd)
                    self.assertIn("+genpts", cmd)
                    return subprocess.CompletedProcess(
                        cmd, 0, stdout="out_time_us=1302000000\n", stderr=""
                    )
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="out_time_us=1302000000\n", stderr=dts_err
                )

            with mock.patch.object(ripper, "_probe_verify_meta", return_value=(1302.0, "mpeg2video", None)), \
                 mock.patch.object(ripper, "_remux_mkv_timestamps_lossless", return_value=(True, "")), \
                 mock.patch.object(ripper.subprocess, "run", side_effect=fake_run):
                ok, err = ripper._verify_single(str(mkv))

            self.assertTrue(ok, f"Expected pass on clean MPEG-2 decode, got: {err}")
            self.assertEqual(len(ff_cmds), 3)

    def test_genuine_corrupt_decode_still_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            mkv = Path(tmp) / "corrupt.mkv"
            mkv.write_bytes(b"corrupt-bytes" * 64)
            mixed_err = (
                "[null @ 0xb3f04b200] Application provided invalid, "
                "non monotonically increasing dts to muxer in stream 0: 18 >= 18\n"
                "[mpeg2video @ 0x1234] ac-tex damaged at 12 4\n"
            )

            def fake_run(cmd, capture_output=True, text=True, **kwargs):
                return subprocess.CompletedProcess(
                    cmd, 1, stdout="out_time_us=5000000\n", stderr=mixed_err
                )

            with mock.patch.object(ripper, "_probe_verify_meta", return_value=(1300.0, "mpeg2video", None)), \
                 mock.patch.object(ripper, "_remux_mkv_timestamps_lossless") as mock_remux, \
                 mock.patch.object(ripper.subprocess, "run", side_effect=fake_run):
                ok, err = ripper._verify_single(str(mkv))

            self.assertFalse(ok)
            self.assertIn("ac-tex damaged", err)
            mock_remux.assert_not_called()

    def test_checkrip_verify_stream_integrity_allows_dts_only_and_fails_corrupt(self):
        dts_err = (
            "[null @ 0x123] Application provided invalid, "
            "non monotonically increasing dts to muxer in stream 0: 18 >= 18\n"
        )
        with mock.patch.object(
            checkrip.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["ffmpeg"], 0, stdout="out_time_us=1300000000\n", stderr=dts_err),
        ):
            ok, err = checkrip.verify_stream_integrity("/fake/ep.mkv", expected_dur=1300.0)
        self.assertTrue(ok, err)

        with mock.patch.object(
            checkrip.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["ffmpeg"], 0, stdout="", stderr="Read error at pos 42"),
        ):
            ok2, err2 = checkrip.verify_stream_integrity("/fake/ep.mkv", expected_dur=1300.0)
        self.assertFalse(ok2)
        self.assertIn("Read error", err2)


class TestBug3DualDriveTvPlanningAndBonusFilter(unittest.TestCase):
    def test_disc_n_from_label_handles_compact_s2d2_and_d_suffixes(self):
        cases = [
            ("ARRESTED_D1", 1),
            ("ARRESTED_D2", 2),
            ("ARRESTED_D3", 3),
            ("ARRESTED_DEVELOPMENT_S2D1", 1),
            ("ARRESTED_DEVELOPMENT_S2D2", 2),
            ("ARRESTED_DEVELOPMENT_S2D3", 3),
            ("ARRESTED_DEVELOPMENT_S03_DISC_2", 2),
        ]
        for label, expected in cases:
            self.assertEqual(disc_n_from_label({"cinfo": {2: label}}), expected, label)

    def test_resolve_tv_disc_episode_start_scenarios(self):
        # 1. Disc 1 already on NAS (E01-E07) -> Disc 2 starts at E08
        self.assertEqual(
            metadata.resolve_tv_disc_episode_start(
                requested_start=1,
                disc_n=2,
                episode_count=8,
                existing_episodes={1, 2, 3, 4, 5, 6, 7},
            ),
            8,
        )
        # 2. Disc 1 actively reserved E01-E06 -> Disc 2 starts at E07
        self.assertEqual(
            metadata.resolve_tv_disc_episode_start(
                requested_start=1,
                disc_n=2,
                episode_count=6,
                reservations=[{"pid": 1001, "episode_start": 1, "episode_end": 6}],
            ),
            7,
        )
        # 3. Dual-drive simultaneous S2D1 + S2D2 (S2D1 still scanning, no NAS eps yet) -> S2D2 starts at E07
        self.assertEqual(
            metadata.resolve_tv_disc_episode_start(
                requested_start=1,
                disc_n=2,
                episode_count=6,
                pending_plans=[{"pid": 1001, "episode_start": 1}],
            ),
            7,
        )
        # 4. Disc 3 with 6 eps when nothing on NAS yet -> starts at E13
        self.assertEqual(
            metadata.resolve_tv_disc_episode_start(
                requested_start=1,
                disc_n=3,
                episode_count=6,
            ),
            13,
        )

    def test_dual_drive_disjoint_ranges_have_zero_overlap_conflict(self):
        # S2D1 (E1-E6) vs S2D2 (E7-E12)
        err1, _ = metadata.find_episode_plan_conflict(
            1,
            episode_count=6,
            reservations=[{"pid": 2002, "episode_start": 7, "episode_end": 12}],
            check_existing=False,
        )
        self.assertIsNone(err1)

        err2, _ = metadata.find_episode_plan_conflict(
            7,
            episode_count=6,
            reservations=[{"pid": 2001, "episode_start": 1, "episode_end": 6}],
            check_existing=False,
        )
        self.assertIsNone(err2)

        # Pending scan with disjoint start (S2D1 at E1 vs S2D2 at E7)
        err3, _ = metadata.find_episode_plan_conflict(
            1,
            episode_count=6,
            pending_plans=[{"pid": 2002, "episode_start": 7}],
            check_existing=False,
        )
        self.assertIsNone(err3)

        # Overlapping range MUST still be rejected
        err_overlap, _ = metadata.find_episode_plan_conflict(
            1,
            episode_count=6,
            reservations=[{"pid": 2002, "episode_start": 1, "episode_end": 6}],
            check_existing=False,
        )
        self.assertIsNotNone(err_overlap)

    def test_arrested_s1d1_excludes_16m35s_bonus_while_preserving_28m31s_pilot(self):
        # Exact live title table from ARRESTED_D1
        info = {
            "cinfo": {2: "ARRESTED_D1"},
            "titles": {
                0: {9: "0:28:31", 11: "1050000000", 27: "B1_t00.mkv"},
                2: {9: "0:21:42", 11: "870000000", 27: "B1_t02.mkv"},
                3: {9: "0:22:00", 11: "910000000", 27: "B1_t03.mkv"},
                4: {9: "0:22:06", 11: "850000000", 27: "B1_t04.mkv"},
                5: {9: "0:21:41", 11: "850000000", 27: "B1_t05.mkv"},
                6: {9: "0:21:41", 11: "850000000", 27: "B1_t06.mkv"},
                7: {9: "0:21:41", 11: "850000000", 27: "B1_t07.mkv"},
                8: {9: "0:16:35", 11: "610000000", 27: "E1_t08.mkv"},
                9: {9: "0:02:29", 11: "89000000", 27: "D4_t09.mkv"},
                10: {9: "0:06:29", 11: "233000000", 27: "D1_t10.mkv"},
            },
        }
        item = QueueItem(
            title="Arrested Development",
            type="tv-season",
            discs=1,
            target_root="/private/nas/media/TV Shows/Arrested Development",
            format="DVD",
            season=1,
            episode_start=1,
        )
        selected = select_titles(item, info)
        self.assertEqual(selected, [0, 2, 3, 4, 5, 6, 7])
        self.assertIn(0, selected)      # 28m31s extended pilot preserved
        self.assertNotIn(8, selected)   # 16m35s E1_t08 bonus featurette excluded

    def test_tight_sitcom_cluster_excludes_16m35s_bonus_even_without_title_groups(self):
        candidates = [
            (0, 28 * 60 + 31),
            (2, 21 * 60 + 42),
            (3, 22 * 60 + 0),
            (4, 22 * 60 + 6),
            (5, 21 * 60 + 41),
            (6, 21 * 60 + 41),
            (7, 21 * 60 + 41),
            (8, 16 * 60 + 35),
        ]
        eps, bonus, _ = episode_bonus_split(candidates)
        self.assertEqual(eps, [0, 2, 3, 4, 5, 6, 7])
        self.assertEqual(bonus, [8])


if __name__ == "__main__":
    unittest.main()
