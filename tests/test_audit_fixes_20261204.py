"""Regression tests for adversarial ripper audit fixes (Bugs #1, #4, #7, #9, #10)."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from burndvd import config, metadata, nas, receipts, ripper, selection
from burndvd.cli import ripqueue
from burndvd.models import QueueItem


def _write_queue_csv(path: Path, row: str) -> None:
    path.write_text(
        "title,type,season,episode_start,expected_episodes,expected_disc_episodes,"
        "expected_title_ids,expected_physical_disc,discs,target_root,format,notes,features\n"
        + row
        + "\n",
        encoding="utf-8",
    )


class Bug1EpisodeNumberingTests(unittest.TestCase):
    def test_compute_next_tv_episode_finds_leading_gap_e01_e03(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            season_dir = root / "True Detective" / "Season 01"
            season_dir.mkdir(parents=True)
            for ep in (4, 5, 6):
                (season_dir / f"True Detective - S01E{ep:02d}.mkv").write_bytes(b"mkv")
            res = metadata.compute_next_tv_episode(
                title="True Detective",
                season=1,
                target_root=str(root / "True Detective"),
                season_dir=season_dir,
                slots_dir=root / "slots",
                active_processes=[],
            )
            self.assertEqual(res["next_episode"], 1)
            self.assertTrue(res["gap_fill"])

    def test_compute_next_tv_episode_preserves_mid_series_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            season_dir = root / "Dragon Ball Super" / "Season 01"
            season_dir.mkdir(parents=True)
            for ep in (90, 91):
                (season_dir / f"Dragon Ball Super - S01E{ep:02d}.mkv").write_bytes(b"mkv")
            res = metadata.compute_next_tv_episode(
                title="Dragon Ball Super",
                season=1,
                target_root=str(root / "Dragon Ball Super"),
                season_dir=season_dir,
                slots_dir=root / "slots",
                active_processes=[],
            )
            self.assertEqual(res["next_episode"], 92)
            self.assertFalse(res["gap_fill"])

    def test_resolve_tv_disc_episode_start_shrinks_overestimated_guesses(self) -> None:
        # Andor D2: req=7, ep_cnt=4, existing=1..4 -> 5
        self.assertEqual(
            metadata.resolve_tv_disc_episode_start(
                requested_start=7,
                disc_n=2,
                episode_count=4,
                existing_episodes={1, 2, 3, 4},
            ),
            5,
        )
        # Andor D3: req=13, ep_cnt=4, existing=1..8 -> 9
        self.assertEqual(
            metadata.resolve_tv_disc_episode_start(
                requested_start=13,
                disc_n=3,
                episode_count=4,
                existing_episodes={1, 2, 3, 4, 5, 6, 7, 8},
            ),
            9,
        )
        # True Detective D2 on empty NAS: req=7, disc_n=2, ep_cnt=3 -> 4
        self.assertEqual(
            metadata.resolve_tv_disc_episode_start(
                requested_start=7,
                disc_n=2,
                episode_count=3,
                existing_episodes=(),
            ),
            4,
        )
        # Dual-drive Andor D1 reserved 1..4, D2 req=7, ep_cnt=4 -> 5
        self.assertEqual(
            metadata.resolve_tv_disc_episode_start(
                requested_start=7,
                disc_n=2,
                episode_count=4,
                reservations=[{"pid": 1234, "episode_start": 1, "episode_end": 4}],
            ),
            5,
        )
        # Explicit contract must NOT be shrunk
        self.assertEqual(
            metadata.resolve_tv_disc_episode_start(
                requested_start=7,
                disc_n=2,
                episode_count=4,
                existing_episodes={1, 2, 3, 4},
                has_explicit_contract=True,
            ),
            7,
        )
        # Explicit mid-series jump on empty NAS must NOT be shrunk
        self.assertEqual(
            metadata.resolve_tv_disc_episode_start(
                requested_start=99,
                disc_n=2,
                episode_count=4,
                existing_episodes=(),
            ),
            99,
        )
        # Overlap still advances past existing episodes
        self.assertEqual(
            metadata.resolve_tv_disc_episode_start(
                requested_start=7,
                disc_n=2,
                episode_count=4,
                existing_episodes={1, 2, 3, 4, 5, 6, 7, 8},
            ),
            9,
        )

    def test_starting_ep_checks_full_proposed_range_against_occupied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            season = Path(tmp) / "True Detective" / "Season 01"
            season.mkdir(parents=True)
            for ep in (4, 5, 6):
                (season / f"True Detective - S01E{ep:02d}.mkv").write_bytes(b"mkv")
            item = QueueItem(
                title="True Detective",
                type="tv-season",
                season=1,
                episode_start=1,
                discs=1,
                target_root=str(season.parent),
                format="BD",
            )
            # 3-episode Disc 1 fits cleanly in E01-E03 gap
            self.assertEqual(
                nas.starting_ep(item, 1, {}, target_dir=season, episode_count=3),
                1,
            )
            # 4-episode Disc 1 would collide with S01E04.mkv -> advances past occupied (E07)
            self.assertEqual(
                nas.starting_ep(item, 1, {}, target_dir=season, episode_count=4),
                7,
            )


class Bug4MovieMultiEpisodeGuardTests(unittest.TestCase):
    def test_rejects_tv_disc_with_three_plus_clustered_episodes(self) -> None:
        info = {
            "cinfo": {2: "ANDOR_S1", 32: "ANDOR_S1"},
            "titles": {
                0: {9: "0:42:10", 11: "8100000001"},
                1: {9: "0:45:05", 11: "8200000002"},
                2: {9: "0:43:30", 11: "8300000003"},
                3: {9: "0:46:20", 11: "8400000004"},
            },
        }
        err = selection.movie_multi_episode_guard_error(info)
        self.assertIsNotNone(err)
        self.assertIn("4 episode-length", err)

    def test_rejects_tv_disc_with_playall_plus_episodes(self) -> None:
        info = {
            "cinfo": {2: "ANIME_VOL1", 32: "ANIME_VOL1"},
            "titles": {
                0: {9: "1:36:00", 11: "16000000000"},  # play-all of 4 x 24m
                1: {9: "0:24:00", 11: "4000000001"},
                2: {9: "0:24:00", 11: "4000000002"},
                3: {9: "0:24:00", 11: "4000000003"},
                4: {9: "0:24:00", 11: "4000000004"},
            },
        }
        err = selection.movie_multi_episode_guard_error(info)
        self.assertIsNotNone(err)

    def test_rejects_tv_label_with_two_equal_length_episodes(self) -> None:
        info = {
            "cinfo": {2: "TRUE_DETECTIVE_S1_D3", 32: "TRUE_DETECTIVE_S1_D3"},
            "titles": {
                0: {9: "0:55:10", 11: "9100000001"},
                1: {9: "0:58:40", 11: "9200000002"},
            },
        }
        err = selection.movie_multi_episode_guard_error(info)
        self.assertIsNotNone(err)
        self.assertIn("TRUE_DETECTIVE_S1_D3", err)

    def test_allows_real_movies_alt_cuts_and_bonus_featurettes(self) -> None:
        # Director's cut + theatrical movie (>75m)
        alt_cut = {
            "cinfo": {2: "BLADE_RUNNER", 32: "BLADE_RUNNER"},
            "titles": {
                0: {9: "1:57:00", 11: "32000000001"},
                1: {9: "2:02:00", 11: "33000000002"},
            },
        }
        self.assertIsNone(selection.movie_multi_episode_guard_error(alt_cut))

        # Movie + 3 making-of docs
        movie_with_docs = {
            "cinfo": {2: "LOTR_EE_DISC1", 32: "LOTR_EE_DISC1"},
            "titles": {
                0: {9: "1:45:00", 11: "35000000001"},
                1: {9: "0:22:00", 11: "2100000001"},
                2: {9: "0:23:00", 11: "2200000002"},
                3: {9: "0:21:00", 11: "2300000003"},
            },
        }
        self.assertIsNone(selection.movie_multi_episode_guard_error(movie_with_docs))

        # Duplicate playlist clones of a single 45m featurette
        clones = {
            "cinfo": {2: "SPECIAL_D1", 32: "SPECIAL_D1"},
            "titles": {
                0: {9: "0:45:00", 26: "101,102,103"},
                1: {9: "0:45:00", 26: "101,102,103"},
                2: {9: "0:45:00", 26: "101,102,103"},
            },
        }
        self.assertIsNone(selection.movie_multi_episode_guard_error(clones))

    def test_ripqueue_cli_exits_4_on_tv_disc_as_movie_and_supports_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "Movies" / "Fake Movie (2024)"
            target.mkdir(parents=True)
            q = root / "q.csv"
            s = root / "state.json"
            _write_queue_csv(q, f"Fake Movie (2024),movie,0,1,0,0,,,1,{target},BD,,")
            tv_info = {
                "cinfo": {2: "FAKE_MOVIE_S1_D1", 32: "FAKE_MOVIE_S1_D1"},
                "titles": {
                    0: {9: "0:45:00", 11: "5000000001"},
                    1: {9: "0:44:00", 11: "5000000002"},
                    2: {9: "0:46:00", 11: "5000000003"},
                },
            }
            stderr_buf = io.StringIO()
            argv = [
                "burndvd-queue",
                "--queue", str(q),
                "--state", str(s),
                "--device", "disc:0",
                "--non-interactive",
                "--no-eject",
                "--no-sound",
                "--no-subocr",
            ]
            with mock.patch.object(sys, "argv", argv),                  mock.patch.object(ripqueue, "check_key_expiry"),                  mock.patch.object(ripqueue, "resolve_makemkv_device", return_value="disc:0"),                  mock.patch.object(ripqueue, "wait_for_disc", return_value=("ok", tv_info)),                  mock.patch.object(ripqueue, "rip") as mock_rip,                  mock.patch.object(sys, "stderr", stderr_buf):
                with self.assertRaises(SystemExit) as ctx:
                    ripqueue.main()
            self.assertEqual(ctx.exception.code, 4)
            mock_rip.assert_not_called()
            self.assertIn("--allow-multi-episode-movie", stderr_buf.getvalue())
            self.assertIn("MOVIE_TV_GUARD", s.with_suffix(".log").read_text(encoding="utf-8"))

            # With --allow-multi-episode-movie, guard is bypassed and rip() is invoked
            s2 = root / "state2.json"
            argv2 = argv + ["--allow-multi-episode-movie", "--state", str(s2)]
            with mock.patch.object(sys, "argv", argv2),                  mock.patch.object(ripqueue, "check_key_expiry"),                  mock.patch.object(ripqueue, "resolve_makemkv_device", return_value="disc:0"),                  mock.patch.object(ripqueue, "wait_for_disc", return_value=("ok", tv_info)),                  mock.patch.object(ripqueue, "rip", return_value=(True, {"files": [], "elapsed_s": 1.0})) as mock_rip2,                  mock.patch.object(ripqueue, "start_background_finalize"):
                ripqueue.main()
            mock_rip2.assert_called_once()


class Bug7SlotReservationEstimateTests(unittest.TestCase):
    def test_estimates_playall_episode_count_from_season_median_and_chapters(self) -> None:
        item = QueueItem(title="Naruto", type="tv-season", season=1, discs=1, target_root="/tmp/Naruto", format="DVD")
        info_ch = {
            "cinfo": {2: "NARUTO_D1"},
            "titles": {0: {8: "28", 9: "1:36:00", 11: "4200000001"}},
        }
        # With season_median_s=1440 (24m)
        self.assertEqual(
            selection.estimate_tv_disc_episode_count(item, info_ch, [0], season_median_s=1440.0),
            4,
        )
        # Without season_median_s (Disc 1 on empty NAS), uses 28 chapters -> 4 x 7ch (24m)
        self.assertEqual(
            selection.estimate_tv_disc_episode_count(item, info_ch, [0], season_median_s=None),
            4,
        )
        # 1 chapter per episode (4 chapters in 96m)
        info_4ch = {
            "cinfo": {2: "NARUTO_D1"},
            "titles": {0: {8: "4", 9: "1:36:00", 11: "4200000001"}},
        }
        self.assertEqual(
            selection.estimate_tv_disc_episode_count(item, info_4ch, [0], season_median_s=None),
            4,
        )
        # --no-split-playall reserves 1
        self.assertEqual(
            selection.estimate_tv_disc_episode_count(
                item, info_ch, [0], season_median_s=1440.0, no_split_playall=True
            ),
            1,
        )

    def test_dedups_angle_clones_and_non_episode_outliers(self) -> None:
        item = QueueItem(title="Andor", type="tv-season", season=1, discs=1, target_root="/tmp/Andor", format="4K")
        info = {
            "cinfo": {2: "ANDOR_D1"},
            "titles": {
                0: {8: "6", 9: "0:45:00", 11: "8123456789", 26: "501,502,503"},
                1: {8: "6", 9: "0:46:00", 11: "8234567891", 26: "504,505,506"},
                2: {8: "6", 9: "0:44:00", 11: "8345678912", 26: "507,508,509"},
                # Duplicate angle clone of t00 (same seg_map)
                3: {8: "6", 9: "0:45:00", 11: "8123456789", 26: "501,502,503"},
                # Short 18m extra that slipped into raw title_ids
                4: {8: "2", 9: "0:18:00", 11: "2123456789", 26: "601"},
            },
        }
        self.assertEqual(
            selection.estimate_tv_disc_episode_count(item, info, [0, 1, 2, 3, 4]),
            3,
        )


class Bug9LogPidAndCacheIsolationTests(unittest.TestCase):
    def test_subocr_postrip_log_includes_pid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            subocr_bin = fake_home / ".local" / "bin" / "subocr"
            subocr_bin.parent.mkdir(parents=True)
            subocr_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            captured = []

            def fake_popen(cmd, **kw):
                captured.append((cmd, kw["stdout"].name))
                return mock.MagicMock()

            args = SimpleNamespace(no_subocr=False)
            with mock.patch.object(Path, "home", return_value=fake_home),                  mock.patch.object(ripper.subprocess, "Popen", side_effect=fake_popen):
                ripper.run_subocr_postrip(args, ["/tmp/ep1.mkv"])

            self.assertEqual(len(captured), 1)
            log_name = Path(captured[0][1]).name
            self.assertTrue(
                log_name.endswith(f"-{os.getpid()}.log"),
                f"expected PID suffix in {log_name}",
            )

    def test_pytest_cache_isolation_never_targets_live_home_cache(self) -> None:
        live_slots = Path.home() / ".cache" / "burndvd" / "active-tv-slots"
        self.assertNotEqual(metadata.active_tv_slots_dir().resolve(), live_slots.resolve())
        live_receipts = Path.home() / ".local" / "state" / "burndvd" / "disc-receipts.jsonl"
        self.assertNotEqual(Path(config.DISC_RECEIPT_DEFAULT).resolve(), live_receipts.resolve())


class Bug10DupDiscSurvivingFilesTests(unittest.TestCase):
    def test_disc_receipt_surviving_files_reports_existing_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            season = root / "TV Shows" / "Andor" / "Season 01"
            season.mkdir(parents=True)
            ep1 = season / "Andor - S01E01.mkv"
            ep2 = season / "Andor - S01E02.mkv"
            ep1.write_bytes(b"mkv1")
            ep2.write_bytes(b"mkv2")
            ledger = root / "receipts.jsonl"
            item = QueueItem(title="Andor", type="tv-season", season=1, discs=1, target_root=str(season.parent), format="4K")
            receipts.append_disc_receipt(ledger, item, 1, "abc1234567890fed", [str(ep1), str(ep2)])

            seen, files = receipts.disc_receipt_surviving_files(ledger, "abc1234567890fed")
            self.assertTrue(seen)
            self.assertEqual(files, [str(ep1), str(ep2)])
            self.assertTrue(receipts.disc_receipt_seen(ledger, "abc1234567890fed"))

            # Delete ep1; only surviving ep2 should be reported
            ep1.unlink()
            seen2, files2 = receipts.disc_receipt_surviving_files(ledger, "abc1234567890fed")
            self.assertTrue(seen2)
            self.assertEqual(files2, [str(ep2)])

            # Delete ep2; receipt is now cleared
            ep2.unlink()
            seen3, files3 = receipts.disc_receipt_surviving_files(ledger, "abc1234567890fed")
            self.assertFalse(seen3)
            self.assertEqual(files3, [])

    def test_ripqueue_dup_disc_logs_surviving_file_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            show_root = root / "TV Shows" / "Andor"
            season = show_root / "Season 01"
            season.mkdir(parents=True)
            ep1 = season / "Andor - S01E01.mkv"
            ep1.write_bytes(b"mkv1")
            ledger = root / "receipts.jsonl"
            q = root / "q.csv"
            s = root / "state.json"
            _write_queue_csv(q, f"Andor,tv-season,1,1,0,0,,,1,{show_root},4K,,")
            info = {
                "cinfo": {2: "ANDOR_S1_D1", 32: "ANDOR_S1_D1"},
                "titles": {0: {9: "0:45:00", 11: "8100000001"}},
            }
            fp = ripqueue.disc_content_fingerprint(info)
            item = QueueItem(title="Andor", type="tv-season", season=1, discs=1, target_root=str(show_root), format="4K")
            receipts.append_disc_receipt(ledger, item, 1, fp, [str(ep1)])

            stderr_buf = io.StringIO()
            argv = [
                "burndvd-queue",
                "--queue", str(q),
                "--state", str(s),
                "--device", "disc:0",
                "--disc-receipts", str(ledger),
                "--non-interactive",
                "--no-eject",
                "--no-sound",
                "--no-subocr",
            ]
            with mock.patch.object(sys, "argv", argv),                  mock.patch.object(ripqueue, "check_key_expiry"),                  mock.patch.object(ripqueue, "resolve_makemkv_device", return_value="disc:0"),                  mock.patch.object(ripqueue, "wait_for_disc", return_value=("ok", info)),                  mock.patch.object(ripqueue, "rip") as mock_rip,                  mock.patch.object(sys, "stderr", stderr_buf):
                with self.assertRaises(SystemExit) as ctx:
                    ripqueue.main()
            self.assertEqual(ctx.exception.code, 4)
            mock_rip.assert_not_called()
            self.assertIn(str(ep1), stderr_buf.getvalue())
            log_txt = s.with_suffix(".log").read_text(encoding="utf-8")
            self.assertIn("DUP_DISC", log_txt)
            self.assertIn(str(ep1), log_txt)


if __name__ == "__main__":
    unittest.main()


def test_avatar_subset_playlist_dedup_sd_extra_and_playall_order():
    """Avatar Book 1 Blu-ray: drops 8 no-intro subset playlists + 1.1 GB SD extra and orders E01 (t17/00601.mpls) first."""
    from burndvd.models import QueueItem
    from burndvd.selection import select_titles

    info = {
        "titles": {
            # Bare episode bodies (no intro)
            0: {9: "0:23:39", 11: "5666961408", 16: "01601.mpls", 26: "1062"},
            1: {9: "0:21:40", 11: "5187803136", 16: "01610.mpls", 26: "1087"},
            2: {9: "0:22:36", 11: "5415929856", 16: "01617.mpls", 26: "1094"},
            3: {9: "0:22:21", 11: "5348401152", 16: "01618.mpls", 26: "1095"},
            4: {9: "0:22:46", 11: "5449365504", 16: "01619.mpls", 26: "1096"},
            5: {9: "0:23:04", 11: "5508077568", 16: "01620.mpls", 26: "1097"},
            6: {9: "0:23:07", 11: "5512839168", 16: "01621.mpls", 26: "1098"},
            7: {9: "0:22:24", 11: "5350189056", 16: "01622.mpls", 26: "1099"},
            # Play-all
            8: {9: "3:07:12", 11: "44753098752", 16: "00600.mpls", 26: "1100,1062,1086,1087,1088,1094,1089,1095,1090,1096,1091,1097,1092,1098,1093,1099"},
            # Full episodes with intro/recap (E02..E08 at t10..t16, E01 at t17!)
            10: {9: "0:22:28", 11: "5375606784", 16: "00602.mpls", 26: "1100,1086,1087"},
            11: {9: "0:23:25", 11: "5580000000", 16: "00603.mpls", 26: "1100,1088,1094"},
            12: {9: "0:23:09", 11: "5520000000", 16: "00604.mpls", 26: "1100,1089,1095"},
            13: {9: "0:23:34", 11: "5600000000", 16: "00605.mpls", 26: "1100,1090,1096"},
            14: {9: "0:23:52", 11: "5680000000", 16: "00606.mpls", 26: "1100,1091,1097"},
            15: {9: "0:23:55", 11: "5690000000", 16: "00607.mpls", 26: "1100,1092,1098"},
            16: {9: "0:23:12", 11: "5530000000", 16: "00608.mpls", 26: "1100,1093,1099"},
            17: {9: "0:23:40", 11: "5670000000", 16: "00601.mpls", 26: "1100,1062"},
            # SD 24m bonus featurette (like Disc 2 t18)
            18: {9: "0:24:26", 11: "1180000000", 16: "00251.mpls", 26: "500"},
        },
        "streams": {
            **{tid: {0: {19: "1920x1080"}} for tid in list(range(9)) + list(range(10, 18))},
            18: {0: {19: "720x480"}},
        },
    }
    item = QueueItem(title="Avatar - The Last Airbender", type="tv-season", season=1, episode_start=1, discs=1, target_root="/tmp/tv", format="BD")
    picked = select_titles(item, info)
    assert picked == [17, 10, 11, 12, 13, 14, 15, 16]


class TestAvatarSelectorAndDriveWedgeFixes(unittest.TestCase):
    def test_planned_rip_selectors_skip_extras_honors_deduped_title_ids_and_budget(self) -> None:
        """Under --no-extras, planned_rip_selectors and staging_space_requirement must
        honor deduplicated title_ids (and order) instead of re-adding skipped duplicates
        and SD featurettes."""
        titles = {}
        streams = {}
        # t00..t07: no-intro strict-subset duplicates (22m30s, 5.0 GB)
        for i in range(8):
            seg = f"{100 + i}"
            titles[i] = {9: "0:22:30", 11: str(5_000_000_000), 16: f"0000{i}.mpls", 26: seg}
            streams[i] = {0: {19: "1920x1080"}}
        # t08: 3h07m play-all covering t17 first, then t10..t16
        pa_segs = ["1", "107", "2"] + [s for idx in range(7) for s in ("1", str(100 + idx), "2")]
        titles[8] = {
            9: "3:07:00",
            11: str(41_600_000_000),
            16: "00008.mpls",
            26: ",".join(pa_segs),
        }
        streams[8] = {0: {19: "1920x1080"}}
        # t10..t16: full HD episodes 2..8 (23m30s, 5.2 GB)
        for idx in range(7):
            tid = 10 + idx
            titles[tid] = {
                9: "0:23:30",
                11: str(5_200_000_000),
                16: f"000{tid}.mpls",
                26: f"1,{100 + idx},2",
            }
            streams[tid] = {0: {19: "1920x1080"}}
        # t17: full HD episode 1 (listed last in disc table, first in play-all)
        titles[17] = {
            9: "0:23:40",
            11: str(5_200_000_000),
            16: "00017.mpls",
            26: "1,107,2",
        }
        streams[17] = {0: {19: "1920x1080"}}
        # t18: 24m26s SD bonus featurette (1.1 GB, 480p)
        titles[18] = {
            9: "0:24:26",
            11: str(1_100_000_000),
            16: "00018.mpls",
            26: "200",
        }
        streams[18] = {0: {19: "720x480"}}

        info = {"cinfo": {2: "Avatar_Book_1_Disc_1"}, "titles": titles, "streams": streams}
        item = QueueItem(
            title="Avatar - The Last Airbender",
            type="tv-season",
            discs=1,
            target_root="/Volumes/Media/TV Shows/Avatar - The Last Airbender",
            format="BD",
            season=1,
        )

        selected = selection.select_titles(item, info)
        self.assertEqual(selected, [17, 10, 11, 12, 13, 14, 15, 16])

        sels, skipped = selection.planned_rip_selectors(
            item, info, selected, skip_extras=True
        )
        self.assertEqual(skipped, {8})
        self.assertEqual(sels, ["17", "10", "11", "12", "13", "14", "15", "16"])

        need_gb, selected_gb, legacy = selection.staging_space_requirement(
            item, info, selected, split_playall=True, skip_extras=True
        )
        self.assertFalse(legacy)
        self.assertIsNotNone(selected_gb)
        # 8 * 5.2 GB = 41.6 GB (must NOT include the 8 skipped duplicates or SD extra)
        self.assertAlmostEqual(selected_gb, 41.6, delta=0.5)
        self.assertLess(need_gb, 60.0)

    def test_wait_for_disc_non_interactive_aborts_on_dropped_media(self) -> None:
        """Non-interactive wait_for_disc must not poll forever when a wedged drive
        drops media (disc_present() == False)."""
        fake_now = [1000.0]

        def advance_time():
            fake_now[0] += 25.0
            return fake_now[0]

        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(
                non_interactive=True,
                device="disc:0",
                state=str(Path(tmp) / "state.json"),
            )
            with mock.patch.object(ripper, "probe_disc", return_value=None), \
                 mock.patch.object(ripper, "disc_present", return_value=False), \
                 mock.patch.object(ripper.time, "sleep", return_value=None), \
                 mock.patch.object(ripper.time, "time", side_effect=advance_time):
                kind, payload = ripper.wait_for_disc(args, {"completed": []})

        self.assertEqual(kind, "error")
        self.assertEqual(payload["reason"], "drive_media_dropped")

    def test_wait_for_disc_non_interactive_recovers_if_disc_reappears(self) -> None:
        """Transient disc_present() == False followed by a valid probe still succeeds."""
        fake_info = {"cinfo": {2: "RECOVERED"}, "titles": {0: {9: "0:22:00"}}}
        probes = iter([None, fake_info])
        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(
                non_interactive=True,
                device="disc:0",
                state=str(Path(tmp) / "state.json"),
            )
            with mock.patch.object(ripper, "probe_disc", side_effect=lambda *a, **kw: next(probes)), \
                 mock.patch.object(ripper, "disc_present", return_value=False), \
                 mock.patch.object(ripper.time, "sleep", return_value=None):
                kind, payload = ripper.wait_for_disc(args, {"completed": []})

        self.assertEqual(kind, "disc")
        self.assertEqual(payload, fake_info)


class TestMultiPartSpecialPlayAllProtection(unittest.TestCase):
    def test_two_part_special_with_unique_segments_not_dropped_as_playall(self) -> None:
        """Avatar Book 2 Disc 2/3 shape: a 46m two-part special with its own unique .m2ts
        segments must NOT be branded as a play-all duplicate even under season_median_s,
        while the real 3h+ play-all (whose segments are covered by episodes) IS skipped."""
        titles = {
            # Single episodes (no-intro subset copies t00..t05 + full copies t08,t10..t15)
            0: {9: "0:24:34", 11: str(5_400_000_000), 16: "00000.mpls", 26: "101"},
            1: {9: "0:24:33", 11: str(5_400_000_000), 16: "00001.mpls", 26: "102"},
            2: {9: "0:24:33", 11: str(5_400_000_000), 16: "00002.mpls", 26: "103"},
            6: {9: "0:45:39", 11: str(10_100_000_000), 16: "00006.mpls", 26: "104,105"},  # no-intro 2-parter
            # Real play-all covering ALL episodes + 2-parter
            7: {9: "3:13:00", 11: str(43_000_000_000), 16: "00007.mpls", 26: "1,101,2,1,102,2,1,104,105,2,1,103,2"},
            10: {9: "0:24:35", 11: str(5_400_000_000), 16: "00010.mpls", 26: "1,101,2"},
            11: {9: "0:24:34", 11: str(5_400_000_000), 16: "00011.mpls", 26: "1,102,2"},
            13: {9: "0:46:27", 11: str(10_300_000_000), 16: "00013.mpls", 26: "1,104,105,2"},  # full 2-parter
            14: {9: "0:24:36", 11: str(5_400_000_000), 16: "00014.mpls", 26: "1,103,2"},
        }
        streams = {tid: {0: {19: "1920x1080"}} for tid in titles}
        info = {"cinfo": {2: "Avatar_Book_2_Disc_2"}, "titles": titles, "streams": streams}
        item = QueueItem(
            title="Avatar - The Last Airbender",
            type="tv-season",
            discs=1,
            target_root="/Volumes/Media/TV Shows/Avatar - The Last Airbender",
            format="BD",
            season=2,
        )
        # Season 2 already has 24m30s episodes -> season_median_s = 1470
        pa = selection.play_all_title_ids(info, season_median_s=1470.0)
        self.assertIn(7, pa)
        self.assertNotIn(13, pa)
        self.assertNotIn(6, pa)

        selected = selection.select_titles(item, info, season_median_s=1470.0)
        # Strict-subset dedup drops t00,t01,t02,t06 and keeps t10,t11,t13 (2-parter!),t14 in play-all order!
        self.assertEqual(selected, [10, 11, 13, 14])

        sels, skipped = selection.planned_rip_selectors(
            item, info, selected, skip_extras=True, season_median_s=1470.0
        )
        self.assertEqual(skipped, {7})
        self.assertEqual(sels, ["10", "11", "13", "14"])

    def test_four_part_finale_special_protected_while_real_playall_skipped(self) -> None:
        """Sozin Comet / 4-part finale (~92m) with unique segments is kept while true disc play-all is skipped."""
        titles = {
            0: {9: "0:24:00", 11: str(5_300_000_000), 16: "00000.mpls", 26: "1,201,2"},
            1: {9: "0:24:00", 11: str(5_300_000_000), 16: "00001.mpls", 26: "1,202,2"},
            2: {9: "0:24:00", 11: str(5_300_000_000), 16: "00002.mpls", 26: "1,203,2"},
            3: {9: "1:32:00", 11: str(20_500_000_000), 16: "00003.mpls", 26: "1,204,205,206,207,2"},
            4: {9: "2:44:00", 11: str(36_400_000_000), 16: "00004.mpls", 26: "1,201,2,1,202,2,1,203,2,1,204,205,206,207,2"},
        }
        streams = {tid: {0: {19: "1920x1080"}} for tid in titles}
        info = {"cinfo": {2: "Avatar_Book_3_Disc_3"}, "titles": titles, "streams": streams}
        item = QueueItem(
            title="Avatar - The Last Airbender",
            type="tv-season",
            discs=1,
            target_root="/Volumes/Media/TV Shows/Avatar - The Last Airbender",
            format="BD",
            season=3,
        )
        pa = selection.play_all_title_ids(info, season_median_s=1440.0)
        self.assertEqual(pa, {4})
        self.assertEqual(selection.select_titles(item, info, season_median_s=1440.0), [0, 1, 2, 3])
