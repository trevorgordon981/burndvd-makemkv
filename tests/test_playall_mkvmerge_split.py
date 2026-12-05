"""Tests for lossless mkvmerge TV Play-All Blu-ray chapter splitting."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from burndvd import selection


def _build_real_chaptered_mkv(
    work_dir: Path,
    *,
    chapter_starts_s: list[float],
    total_s: float,
) -> Path:
    """Create a real multi-track MKV (video + audio + SRT subtitle + chapters)."""
    ff = selection._ff("ffmpeg")
    mkvmerge = selection._find_mkvmerge_bin()
    if not mkvmerge:
        raise unittest.SkipTest("mkvmerge not installed")

    raw_vid = work_dir / "raw.mkv"
    subprocess.run(
        [
            ff,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c=navy:s=160x120:r=24:d={total_s}",
            "-f",
            "lavfi",
            "-i",
            f"anullsrc=r=48000:cl=stereo:d={total_s}",
            "-c:v",
            "libx264",
            "-g",
            "24",
            "-keyint_min",
            "24",
            "-sc_threshold",
            "0",
            "-c:a",
            "aac",
            "-shortest",
            str(raw_vid),
        ],
        check=True,
    )

    srt = work_dir / "subs.srt"
    srt.write_text(
        "1\n00:00:00,500 --> 00:00:03,000\nEpisode 1 line\n\n"
        "2\n00:00:04,500 --> 00:00:07,000\nEpisode 2 line\n\n"
        "3\n00:00:08,500 --> 00:00:11,000\nEpisode 3 line\n",
        encoding="utf-8",
    )

    ch_lines: list[str] = []
    for idx, sec in enumerate(chapter_starts_s, start=1):
        hh = int(sec // 3600)
        mm = int((sec % 3600) // 60)
        ss = sec % 60.0
        ch_lines.append(f"CHAPTER{idx:02d}={hh:02d}:{mm:02d}:{ss:06.3f}")
        ch_lines.append(f"CHAPTER{idx:02d}NAME=Chapter {idx:02d}")
    ch_file = work_dir / "chapters.txt"
    ch_file.write_text("\n".join(ch_lines) + "\n", encoding="utf-8")

    src = work_dir / "Show_t00.mkv"
    subprocess.run(
        [
            mkvmerge,
            "-q",
            "-o",
            str(src),
            "--chapters",
            str(ch_file),
            str(raw_vid),
            "--language",
            "0:eng",
            str(srt),
        ],
        check=True,
    )
    return src


class PlayAllPlannerTests(unittest.TestCase):
    def test_drama_48min_three_episode_bluray_plan(self) -> None:
        # 3 x 48-minute drama episodes (144 min total), 6 chapters/episode
        # (cold open 2m, theme 1.5m, act1 12m, act2 15m, act3 15.5m, credits 2m)
        ep_len = 48 * 60.0
        ep_pattern = [0.0, 120.0, 210.0, 930.0, 1830.0, 2760.0]
        marks = [ep * ep_len + off for ep in range(3) for off in ep_pattern]
        total = 3 * ep_len

        plan = selection._playall_plan(marks, total)
        self.assertIsNotNone(plan)
        spread, stride, edges, lens = plan
        self.assertEqual(stride, 6)
        self.assertEqual(len(lens), 3)
        self.assertAlmostEqual(spread, 0.0, delta=0.1)
        for seg in lens:
            self.assertAlmostEqual(seg, ep_len, delta=0.5)

        split_chapters = selection._plan_split_chapter_numbers(marks, edges)
        self.assertEqual(split_chapters, [7, 13])

    def test_single_chapter_per_episode_anime_cadence(self) -> None:
        # 8 x 23-minute anime episodes authored with 1 chapter mark per episode + trailing cell
        ep = 23 * 60.0
        marks = [i * ep for i in range(8)] + [8 * ep - 5.0]
        total = 8 * ep

        plan = selection._playall_plan(marks, total)
        self.assertIsNotNone(plan)
        spread, stride, edges, lens = plan
        self.assertEqual(stride, 1)
        self.assertEqual(len(lens), 8)
        self.assertLess(spread, 10.0)
        split_chapters = selection._plan_split_chapter_numbers(marks, edges)
        self.assertEqual(split_chapters, [2, 3, 4, 5, 6, 7, 8])

    def test_single_chapter_rejects_unanchored_two_chapter_movie(self) -> None:
        # 100-minute movie with 2 chapters (50m each) and NO expected_episodes/season_median_s
        plan = selection._playall_plan([0.0, 3000.0], 6000.0)
        self.assertIsNone(plan)

    def test_single_chapter_two_episode_disc_allowed_when_expected_episodes_matches(self) -> None:
        plan = selection._playall_plan([0.0, 2880.0], 5760.0, expected_episodes=2)
        self.assertIsNotNone(plan)
        _spread, stride, edges, lens = plan
        self.assertEqual(stride, 1)
        self.assertEqual(len(lens), 2)
        self.assertEqual(selection._plan_split_chapter_numbers([0.0, 2880.0], edges), [2])

    def test_bonus_featurettes_do_not_block_playall_split(self) -> None:
        # Real Death Note 01-08 pattern: 183m Play-All + 2x23m + 2x12m extras (70m << 183m)
        self.assertFalse(
            selection._others_account_for_playall([1377.0, 1377.0, 723.0, 741.0], 10980.0)
        )
        # Disc carrying full 6x23m individual episodes alongside 138m Play-All
        self.assertTrue(
            selection._others_account_for_playall([1380.0] * 6, 8280.0)
        )


class MkvmergePlayAllSplitTests(unittest.TestCase):
    def test_real_mkvmerge_lossless_split_preserves_tracks_chapters_and_original(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            # 12s synthetic MKV: 6 chapters (2s each), split into 3 parts at chapters 3 & 5
            src = _build_real_chaptered_mkv(
                work,
                chapter_starts_s=[0.0, 2.0, 4.0, 6.0, 8.0, 10.0],
                total_s=12.0,
            )
            staging = work / "staging"
            staging.mkdir()
            staged_src = staging / src.name
            src.rename(staged_src)
            orig_size = staged_src.stat().st_size

            mkvmerge_bin = selection._find_mkvmerge_bin()
            self.assertIsNotNone(mkvmerge_bin)

            promoted, err = selection._split_via_mkvmerge(
                staged_src,
                [3, 5],
                [4.0, 4.0, 4.0],
                staging,
                mkvmerge_bin,
            )
            self.assertIsNone(err)
            self.assertIsNotNone(promoted)
            self.assertEqual(len(promoted), 3)
            self.assertEqual(
                [p.name for p in promoted],
                ["Show_t00_split_t900.mkv", "Show_t00_split_t901.mkv", "Show_t00_split_t902.mkv"],
            )

            # Original file MUST remain intact on disk
            self.assertTrue(staged_src.is_file())
            self.assertEqual(staged_src.stat().st_size, orig_size)
            # Temp split directory must be cleaned up
            self.assertFalse((staging / f".playall_split_{staged_src.stem}").exists())

            ffprobe = selection._ff("ffprobe")
            for p in promoted:
                probe = subprocess.run(
                    [
                        ffprobe,
                        "-v",
                        "error",
                        "-show_streams",
                        "-show_chapters",
                        "-show_format",
                        "-of",
                        "json",
                        str(p),
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                meta = json.loads(probe.stdout)
                codecs = {s["codec_type"] for s in meta["streams"]}
                self.assertEqual(codecs, {"video", "audio", "subtitle"})
                self.assertGreaterEqual(len(meta.get("chapters", [])), 2)
                self.assertAlmostEqual(float(meta["chapters"][0]["start_time"]), 0.0, delta=0.1)
                self.assertAlmostEqual(float(meta["format"]["duration"]), 4.0, delta=0.5)

    def test_split_chaptered_playall_uses_mkvmerge_and_handles_bonus_titles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp)
            playall = staging / "DeathNote_t00.mkv"
            extra1 = staging / "DeathNote_t01.mkv"
            extra2 = staging / "DeathNote_t04.mkv"
            for p in (playall, extra1, extra2):
                p.write_bytes(b"source-mkv-bytes" * 16)

            ep = 23 * 60.0
            ep_pat = [0.0, 90.0, 600.0, 1200.0, 1290.0]
            marks = [i * ep + off for i in range(8) for off in ep_pat]
            total = 8 * ep

            dur_map = {
                str(playall): total,
                str(extra1): 1377.0,
                str(extra2): 723.0,
            }
            captured_cmds: list[list[str]] = []

            def fake_run(cmd, capture_output=True, text=True, **kwargs):
                captured_cmds.append(list(cmd))
                out_idx = cmd.index("-o") + 1
                out_tpl = Path(cmd[out_idx])
                for i in range(1, 9):
                    part = out_tpl.parent / f"{out_tpl.stem}-{i:03d}.mkv"
                    part.write_bytes(b"split-ep" * 32)
                    dur_map[str(part)] = ep
                # Simulate mkvmerge rc=1 (non-fatal warning) — must still succeed
                return subprocess.CompletedProcess(cmd, 1, stdout="Warning: non-fatal\n", stderr="")

            args = SimpleNamespace(no_split_playall=False, log_path=None)
            with (
                mock.patch.object(selection, "ffprobe_dur_s", side_effect=lambda p: dur_map.get(str(p), 0.0)),
                mock.patch.object(selection, "chapter_marks_s", return_value=marks),
                mock.patch.object(selection, "_find_mkvmerge_bin", return_value="/opt/homebrew/bin/mkvmerge"),
                mock.patch.object(selection, "_probe_split_has_video", return_value=True),
                mock.patch.object(selection.subprocess, "run", side_effect=fake_run),
                mock.patch.object(selection, "append_log"),
            ):
                result = selection.split_chaptered_playall(
                    args, [playall, extra1, extra2], staging, expected_episodes=8
                )

            self.assertEqual(len(captured_cmds), 1)
            self.assertEqual(captured_cmds[0][0], "/opt/homebrew/bin/mkvmerge")
            self.assertIn("chapters:6,11,16,21,26,31,36", captured_cmds[0])
            # 8 split episodes + the 2 bonus titles preserved in list
            self.assertEqual(len(result), 10)
            self.assertTrue(playall.is_file())
            self.assertEqual(
                [p.name for p in result[:8]],
                [f"DeathNote_t00_split_t{900 + i:03d}.mkv" for i in range(8)],
            )

    def test_mkvmerge_failure_cleans_up_and_keeps_original_intact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp)
            playall = staging / "Drama_t00.mkv"
            playall.write_bytes(b"original-untouched-payload" * 32)

            ep = 48 * 60.0
            ep_pat = [0.0, 120.0, 210.0, 930.0, 1830.0, 2760.0]
            marks = [i * ep + off for i in range(3) for off in ep_pat]
            total = 3 * ep

            def fake_fail(cmd, capture_output=True, text=True, **kwargs):
                out_tpl = Path(cmd[cmd.index("-o") + 1])
                (out_tpl.parent / f"{out_tpl.stem}-001.mkv").write_bytes(b"partial")
                return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="Error: corrupt input")

            args = SimpleNamespace(no_split_playall=False, log_path=None)
            with (
                mock.patch.object(selection, "ffprobe_dur_s", return_value=total),
                mock.patch.object(selection, "chapter_marks_s", return_value=marks),
                mock.patch.object(selection, "_find_mkvmerge_bin", return_value="/opt/homebrew/bin/mkvmerge"),
                mock.patch.object(selection.subprocess, "run", side_effect=fake_fail),
                mock.patch.object(selection, "append_log"),
            ):
                result = selection.split_chaptered_playall(args, [playall], staging)

            self.assertEqual(result, [playall])
            self.assertTrue(playall.is_file())
            self.assertEqual(playall.read_bytes(), b"original-untouched-payload" * 32)
            self.assertFalse((staging / ".playall_split_Drama_t00").exists())
            self.assertEqual(list(staging.glob("*_split_t*.mkv")), [])

    def test_mkvmerge_verification_mismatch_rolls_back_and_preserves_original(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp)
            playall = staging / "Anime_t00.mkv"
            playall.write_bytes(b"keep-me-safe" * 32)

            ep = 24 * 60.0
            ep_pat = [0.0, 90.0, 600.0, 1200.0, 1290.0, 1380.0]
            marks = [i * ep + off for i in range(4) for off in ep_pat]
            total = 4 * ep
            dur_map = {str(playall): total}

            def fake_truncated(cmd, capture_output=True, text=True, **kwargs):
                out_tpl = Path(cmd[cmd.index("-o") + 1])
                for i in range(1, 5):
                    part = out_tpl.parent / f"{out_tpl.stem}-{i:03d}.mkv"
                    part.write_bytes(b"split-data" * 16)
                    # Part 3 truncated to half duration -> must fail verification!
                    dur_map[str(part)] = ep if i != 3 else ep * 0.5
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            args = SimpleNamespace(no_split_playall=False, log_path=None)
            with (
                mock.patch.object(selection, "ffprobe_dur_s", side_effect=lambda p: dur_map.get(str(p), 0.0)),
                mock.patch.object(selection, "chapter_marks_s", return_value=marks),
                mock.patch.object(selection, "_find_mkvmerge_bin", return_value="/opt/homebrew/bin/mkvmerge"),
                mock.patch.object(selection, "_probe_split_has_video", return_value=True),
                mock.patch.object(selection.subprocess, "run", side_effect=fake_truncated),
                mock.patch.object(selection, "append_log"),
            ):
                result = selection.split_chaptered_playall(args, [playall], staging)

            self.assertEqual(result, [playall])
            self.assertTrue(playall.is_file())
            self.assertFalse((staging / ".playall_split_Anime_t00").exists())
            self.assertEqual(list(staging.glob("*_split_t*.mkv")), [])



class DeathNotePlayAllSelectionTests(unittest.TestCase):
    """Regression tests reproducing exact Death Note BD Discs 2, 4, and 5 title tables."""

    @staticmethod
    def _dn_item(
        target_root: str = "/private/nas/media/TV Shows/Death Note",
        *,
        episode_start: int = 24,
        expected_disc_episodes: int = 0,
    ):
        from burndvd.models import QueueItem

        return QueueItem(
            title="Death Note",
            type="tv-season",
            discs=1,
            target_root=target_root,
            format="BD",
            season=1,
            episode_start=episode_start,
            expected_disc_episodes=expected_disc_episodes,
        )

    def test_death_note_disc2_ep09_16_keeps_playall_and_does_not_drop_t00(self) -> None:
        # Exact Disc 2 (EP 09-16) title table: 8 episodes in t00 (3h03m) + only 2 standalone eps (25% of t00)
        info = {
            "cinfo": {2: "Death Note 09 - 16"},
            "titles": {
                0: {9: "3:03:40", 11: str(int(37.8 * 10**9))},
                1: {9: "0:22:59", 11: str(int(4.6 * 10**9))},
                2: {9: "0:22:56", 11: str(int(4.6 * 10**9))},
                3: {9: "0:10:01", 11: str(int(1.9 * 10**9))},
                4: {9: "0:08:27", 11: str(int(1.6 * 10**9))},
            },
        }
        item = self._dn_item(episode_start=9)
        self.assertEqual(selection.play_all_title_ids(info, season_median_s=1377.0), set())
        selected = selection.select_titles(item, info, season_median_s=1377.0)
        self.assertEqual(selected, [0])

        sels_ne, skipped_ne = selection.planned_rip_selectors(
            item, info, selected, skip_extras=True, season_median_s=1377.0
        )
        self.assertEqual(skipped_ne, set())
        self.assertEqual(sels_ne, ["0"])

        sels_all, skipped_all = selection.planned_rip_selectors(
            item, info, selected, skip_extras=False, season_median_s=1377.0
        )
        self.assertEqual(skipped_all, set())
        self.assertEqual(sels_all, ["all"])

    def test_death_note_disc4_ep24_30_keeps_t00_and_never_misclassifies_t01_t02(self) -> None:
        # Exact Disc 4 (EP 24-30) title table where t03 (10m57s) + t04 (10m47s) previously
        # falsely branded t01 (22m58s) and t02 (22m57s) as play-all while season_median dropped t00!
        info = {
            "cinfo": {2: "Death Note 24 - 30"},
            "titles": {
                0: {9: "2:40:42", 11: str(int(37.1 * 10**9))},
                1: {9: "0:22:58", 11: str(int(5.2 * 10**9))},
                2: {9: "0:22:57", 11: str(int(5.3 * 10**9))},
                3: {9: "0:10:57", 11: str(int(2.4 * 10**9))},
                4: {9: "0:10:47", 11: str(int(2.4 * 10**9))},
            },
        }
        item = self._dn_item(episode_start=24)
        self.assertEqual(selection.play_all_title_ids(info, season_median_s=1377.0), set())
        selected = selection.select_titles(item, info, season_median_s=1377.0)
        self.assertEqual(selected, [0])

        sels_ne, skipped_ne = selection.planned_rip_selectors(
            item, info, selected, skip_extras=True, season_median_s=1377.0
        )
        self.assertEqual(skipped_ne, set())
        self.assertEqual(sels_ne, ["0"])

        req_gb, sel_gb, fallback = selection.staging_space_requirement(
            item, info, selected, split_playall=True, skip_extras=True, season_median_s=1377.0
        )
        self.assertFalse(fallback)
        self.assertAlmostEqual(sel_gb, 37.1, places=1)
        # Must budget 2.05x + 8GB headroom for Play-All split
        self.assertGreater(req_gb, 37.1 * 2.0)

    def test_death_note_disc5_ep31_37_keeps_t00_despite_five_featurettes_totaling_65pct(self) -> None:
        # Exact Disc 5 (EP 31-37) title table: t00=2h40m (9618s) vs t01..t05 summing to 6220s (64.7% < 75%)
        info = {
            "cinfo": {2: "Death Note 31 - 37"},
            "titles": {
                0: {9: "2:40:18", 11: str(int(30.1 * 10**9))},
                1: {9: "0:22:35", 11: str(int(4.3 * 10**9))},
                2: {9: "0:15:25", 11: str(int(2.7 * 10**9))},
                3: {9: "0:23:26", 11: str(int(3.9 * 10**9))},
                4: {9: "0:25:04", 11: str(int(4.5 * 10**9))},
                5: {9: "0:17:10", 11: str(int(2.8 * 10**9))},
                6: {9: "0:07:49", 11: str(int(1.4 * 10**9))},
            },
        }
        item = self._dn_item(episode_start=31)
        self.assertEqual(selection.play_all_title_ids(info, season_median_s=1377.0), set())
        selected = selection.select_titles(item, info, season_median_s=1377.0)
        self.assertEqual(selected, [0])

        sels_ne, skipped_ne = selection.planned_rip_selectors(
            item, info, selected, skip_extras=True, season_median_s=1377.0
        )
        self.assertEqual(skipped_ne, set())
        self.assertEqual(sels_ne, ["0"])

    def test_expected_disc_episodes_prevents_dropping_playall_even_above_75pct_duration(self) -> None:
        # 5 titles of 25m (125m = 78% of 160m) on a 7-episode disc MUST NOT drop t00 when expected_disc_episodes=7
        info = {
            "cinfo": {2: "Death Note 31 - 37"},
            "titles": {
                0: {9: "2:40:00", 11: str(int(30.0 * 10**9))},
                1: {9: "0:25:00", 11: str(int(4.0 * 10**9))},
                2: {9: "0:25:00", 11: str(int(4.0 * 10**9))},
                3: {9: "0:25:00", 11: str(int(4.0 * 10**9))},
                4: {9: "0:25:00", 11: str(int(4.0 * 10**9))},
                5: {9: "0:25:00", 11: str(int(4.0 * 10**9))},
            },
        }
        item = self._dn_item(episode_start=31, expected_disc_episodes=7)
        self.assertEqual(
            selection.play_all_title_ids(
                info, season_median_s=1377.0, expected_disc_episodes=7
            ),
            set(),
        )
        self.assertEqual(selection.select_titles(item, info, season_median_s=1377.0), [0])
        sels, skipped = selection.planned_rip_selectors(
            item, info, [0], skip_extras=True, season_median_s=1377.0
        )
        self.assertEqual(skipped, set())
        self.assertEqual(sels, ["0"])

    def test_double_length_finale_keeps_both_titles_under_season_median(self) -> None:
        info = {
            "cinfo": {2: "DRAMA_S1_D4"},
            "titles": {
                0: {9: "0:45:00", 11: str(int(6.0 * 10**9))},
                1: {9: "1:30:00", 11: str(int(12.0 * 10**9))},
            },
        }
        item = self._dn_item(episode_start=10)
        self.assertEqual(selection.play_all_title_ids(info, season_median_s=2700.0), set())
        self.assertEqual(selection.select_titles(item, info, season_median_s=2700.0), [0, 1])

    def test_rip_playall_split_drops_partial_duplicate_and_demotes_bonus_without_reordering(self) -> None:
        import burndvd.nas
        from burndvd import ripper

        class _FakePopen:
            def __init__(self, lines):
                self.stdout = iter(lines)
                self.returncode = 0

            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            show = root / "Media" / "TV Shows" / "Death Note"
            season = show / "Season 01"
            season.mkdir(parents=True)
            for ep in (1, 2, 3):
                (season / f"Death Note - S01E{ep:02d}.mkv").write_bytes(b"existing")

            item = self._dn_item(str(show), episode_start=24)
            info = {
                "cinfo": {2: "Death Note 24 - 30"},
                "titles": {
                    0: {9: "2:40:42", 11: str(int(37.1 * 10**9))},
                    1: {9: "0:22:58", 11: str(int(5.2 * 10**9))},
                    2: {9: "0:23:26", 11: str(int(3.9 * 10**9))},
                },
            }
            args = SimpleNamespace(
                makemkvcon="/fake/makemkvcon",
                device="disc:1",
                overwrite=False,
                rerip_review=False,
                auto_rerip_review=False,
                min_free_gb=0,
                non_interactive=True,
                sync_move=True,
                no_split_playall=False,
                no_extras=False,
                verify=False,
                current_disc_fingerprint="b" * 64,
                review_root=None,
                state=str(root / "state.json"),
                log_path=None,
            )

            ep_len = 1377.0
            ep_pat = [0.0, 90.0, 600.0, 1200.0, 1290.0]
            marks = [i * ep_len + off for i in range(7) for off in ep_pat]
            total = 7 * ep_len
            dur_map: dict[str, float] = {}

            def fake_popen(cmd, **kw):
                staging_dir = Path(cmd[-1])
                t0 = staging_dir / "DeathNote_t00.mkv"
                t1 = staging_dir / "DeathNote_t01.mkv"
                t2 = staging_dir / "DeathNote_t02.mkv"
                t0.write_bytes(b"playall" * 16)
                t1.write_bytes(b"commentary-dup-of-ep26" * 16)
                t2.write_bytes(b"bonus-featurette" * 16)
                os.truncate(t0, int(info["titles"][0][11]))
                os.truncate(t1, int(info["titles"][1][11]))
                info["titles"][2][11] = str(t2.stat().st_size)
                dur_map[str(t0)] = total
                dur_map[str(t1)] = ep_len
                dur_map[str(t2)] = 1406.0
                return _FakePopen(['MSG:5036,0,1,"Copy complete. 3 titles saved."'])

            def fake_mkvmerge(cmd, capture_output=True, text=True, **kwargs):
                out_tpl = Path(cmd[cmd.index("-o") + 1])
                for i in range(1, 8):
                    part = out_tpl.parent / f"{out_tpl.stem}-{i:03d}.mkv"
                    part.write_bytes(f"split-ep-{23 + i}".encode())
                    dur_map[str(part)] = ep_len
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            def fake_ffprobe(path_str: str) -> float:
                if "S01E" in path_str or "_split_t9" in path_str:
                    return ep_len
                return dur_map.get(path_str, 0.0)

            def fake_alt_dup(a: str, b: str, dur: float) -> bool:
                # t01 duplicates split part 3 (t902); t02 is distinct bonus featurette
                return ("t902" in a and "t01" in b) or ("t902" in b and "t01" in a)

            with (
                mock.patch.object(ripper, "LOCAL_STAGING_BASE", root / "staging"),
                mock.patch.object(burndvd.nas, "LOCAL_LOCK_BASE", root / "locks"),
                mock.patch.object(ripper, "_free_gb", return_value=500.0),
                mock.patch.object(ripper._probe, "_optical_mounts", return_value=[]),
                mock.patch.object(ripper.subprocess, "Popen", side_effect=fake_popen),
                mock.patch.object(selection, "ffprobe_dur_s", side_effect=fake_ffprobe),
                mock.patch.object(ripper, "ffprobe_dur_s", side_effect=fake_ffprobe),
                mock.patch.object(selection, "chapter_marks_s", return_value=marks),
                mock.patch.object(selection, "_find_mkvmerge_bin", return_value="/opt/homebrew/bin/mkvmerge"),
                mock.patch.object(selection, "_probe_split_has_video", return_value=True),
                mock.patch.object(selection.subprocess, "run", side_effect=fake_mkvmerge),
                mock.patch.object(selection, "_content_relation", return_value="distinct"),
                mock.patch.object(ripper, "_alt_playlist_duplicate", side_effect=fake_alt_dup),
                mock.patch.object(ripper, "append_log"),
                mock.patch.object(selection, "append_log"),
            ):
                ok, res = ripper.rip(args, item, info, [0], season, {}, 1)

            self.assertTrue(ok, res)
            for ep_num in range(24, 31):
                ep_file = season / f"Death Note - S01E{ep_num:02d}.mkv"
                self.assertTrue(ep_file.is_file(), f"missing {ep_file}")
                # Must contain the exact split episode payload in order — NEVER t01 or t02!
                self.assertEqual(ep_file.read_bytes(), f"split-ep-{ep_num}".encode())
            self.assertFalse((season / "Death Note - S01E31.mkv").exists())
            # Bonus featurette t02 moved to Extras; duplicate t01 dropped cleanly
            extras_files = list((show / "Extras").glob("*.mkv"))
            self.assertEqual(len(extras_files), 1)
            self.assertEqual(extras_files[0].read_bytes(), b"bonus-featurette" * 16)

if __name__ == "__main__":
    unittest.main()
