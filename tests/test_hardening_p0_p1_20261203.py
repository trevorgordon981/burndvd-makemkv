"""Comprehensive unit tests for P0/P1 reliability hardening in burndvd-makemkv (2026-12-03)."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import burndvd.nas as nas
from burndvd import drive, probe, receipts, ripper, selection
from burndvd.models import QueueItem
from burndvd.subocr import pipeline as subocr_pipeline
from burndvd.subocr import srt as subocr_srt
from burndvd.subocr import tracks as subocr_tracks


class _FakePopen:
    def __init__(self, lines: list[str], returncode: int = 0):
        self.stdout = io.StringIO("\n".join(lines) + ("\n" if lines else ""))
        self.returncode = returncode
        self.killed = False
        self.terminated = False

    def wait(self, timeout=None):
        return self.returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


class HardeningP0P1Tests(unittest.TestCase):
    # --- P0-1: bus enum lock + check_key_expiry --noscan ---

    def test_makemkv_bus_enum_lock_serializes_concurrent_scans(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            lock_dir.mkdir()
            lock_file = lock_dir / "makemkv-bus-enum.lock"
            fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                t0 = time.monotonic()
                with drive.makemkv_bus_enum_lock(timeout=0.25, lock_dir=lock_dir) as acq:
                    elapsed = time.monotonic() - t0
                    self.assertFalse(acq)
                    self.assertGreaterEqual(elapsed, 0.2)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

            with drive.makemkv_bus_enum_lock(timeout=1.0, lock_dir=lock_dir) as acq:
                self.assertTrue(acq)
            self.assertEqual(os.stat(lock_file).st_mode & 0o777, 0o600)

    def test_check_key_expiry_includes_noscan(self):
        seen_cmds: list[list[str]] = []

        def fake_popen(cmd, **kw):
            seen_cmds.append(list(cmd))
            return _FakePopen(['MSG:1005,0,1,"MakeMKV v1.17.7"'])

        args = SimpleNamespace(makemkvcon="/fake/makemkvcon")
        with mock.patch.object(drive.subprocess, "Popen", side_effect=fake_popen):
            drive.check_key_expiry(args)

        self.assertEqual(len(seen_cmds), 1)
        self.assertIn("--noscan", seen_cmds[0])
        self.assertIn("disc:9999", seen_cmds[0])

    # --- P0-1: forced fresh verified slot resolution before mkv ---

    def test_rip_forces_fresh_resolution_and_refuses_unverified_pinned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "Movies" / "Warrior (2011)"
            target.mkdir(parents=True)
            item = QueueItem(
                title="Warrior (2011)",
                type="movie",
                discs=1,
                target_root=str(target),
                format="4K",
            )
            info = {
                "cinfo": {2: "WARRIOR", 32: "WARRIOR"},
                "titles": {2: {9: "2:20:00", 11: "28900000000"}},
            }
            args = argparse.Namespace(
                makemkvcon="/fake/makemkvcon",
                device="disc:1",
                drive_device="/dev/disk6",
                drive_serial="SER123",
                expected_volume="WARRIOR",
                overwrite=False,
                rerip_review=False,
                review_root=None,
                min_free_gb=0,
                no_split_playall=True,
                no_extras=True,
                verify=False,
                sync_move=False,
                non_interactive=True,
                allow_mkvmerge_fallback=False,
                state=str(root / "state.json"),
            )
            calls: list[bool] = []

            def fake_resolve(a, *, force_refresh=False):
                calls.append(bool(force_refresh))
                return drive.ResolvedMakemkvDevice(
                    "disc:1", device_node="/dev/disk6", verified=False
                )

            with mock.patch.object(ripper, "LOCAL_STAGING_BASE", root / "staging"), \
                 mock.patch.object(nas, "LOCAL_LOCK_BASE", root / "locks"), \
                 mock.patch.object(ripper, "_free_gb", return_value=500.0), \
                 mock.patch.object(ripper, "resolve_makemkv_device", side_effect=fake_resolve), \
                 mock.patch.object(ripper.subprocess, "Popen") as m_popen, \
                 contextlib.redirect_stdout(io.StringIO()):
                ok, reason = ripper.rip(args, item, info, [2], target, {}, 1)

            self.assertFalse(ok)
            self.assertEqual(calls, [True])
            self.assertIn("unverified", reason.lower())
            m_popen.assert_not_called()

    # --- P0-1: live CINFO:2 / DRV: contradiction aborts immediately ---

    def test_rip_aborts_on_live_cinfo_contradiction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "Movies" / "Spider-Man No Way Home (2021)"
            target.mkdir(parents=True)
            item = QueueItem(
                title="Spider-Man No Way Home (2021)",
                type="movie",
                discs=1,
                target_root=str(target),
                format="BD",
            )
            info = {
                "cinfo": {2: "SPIDER-MAN_NO_WAY_HOME", 32: "SPIDER-MAN_NO_WAY_HOME"},
                "titles": {0: {9: "2:28:00", 11: "29500000000"}},
            }
            args = argparse.Namespace(
                makemkvcon="/fake/makemkvcon",
                device="disc:0",
                expected_volume="SPIDER-MAN_NO_WAY_HOME",
                overwrite=False,
                rerip_review=False,
                review_root=None,
                min_free_gb=0,
                no_split_playall=True,
                no_extras=True,
                verify=False,
                sync_move=False,
                non_interactive=True,
                allow_mkvmerge_fallback=False,
                state=str(root / "state.json"),
            )
            optical_done_called = False

            def on_done():
                nonlocal optical_done_called
                optical_done_called = True

            proc = _FakePopen(
                [
                    'CINFO:2,0,"SPIDER-MAN_HOMECOMING"',
                    'MSG:5036,0,1,"1 titles saved"',
                ]
            )
            verified_dev = drive.ResolvedMakemkvDevice("disc:0", verified=True)
            with mock.patch.object(ripper, "LOCAL_STAGING_BASE", root / "staging"), \
                 mock.patch.object(nas, "LOCAL_LOCK_BASE", root / "locks"), \
                 mock.patch.object(ripper, "_free_gb", return_value=500.0), \
                 mock.patch.object(ripper._probe, "_optical_mounts", return_value=[]), \
                 mock.patch.object(ripper, "resolve_makemkv_device", return_value=verified_dev), \
                 mock.patch.object(ripper.subprocess, "Popen", return_value=proc), \
                 contextlib.redirect_stdout(io.StringIO()):
                ok, reason = ripper.rip(
                    args, item, info, [0], target, {}, 1, on_optical_done=on_done
                )

            self.assertFalse(ok)
            self.assertIn("WRONG_DISC_SANITY_FAIL", reason)
            self.assertTrue(proc.terminated)
            self.assertFalse(optical_done_called)

    # --- P0-1: Post-rip sanity gate (466 MB vs 28.9 GB, title prefix mismatch, duration) ---

    def test_post_rip_sanity_gate_rejects_size_and_prefix_mismatch_before_optical_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "Movies" / "Spider-Man No Way Home (2021)"
            target.mkdir(parents=True)
            item = QueueItem(
                title="Spider-Man No Way Home (2021)",
                type="movie",
                discs=1,
                target_root=str(target),
                format="4K",
            )
            info = {
                "cinfo": {2: "SPIDER-MAN_NO_WAY_HOME", 32: "SPIDER-MAN_NO_WAY_HOME"},
                "titles": {0: {9: "2:28:00", 11: "28900000000"}},  # 28.9 GB
            }
            args = argparse.Namespace(
                makemkvcon="/fake/makemkvcon",
                device="disc:0",
                expected_volume="SPIDER-MAN_NO_WAY_HOME",
                overwrite=False,
                rerip_review=False,
                review_root=None,
                min_free_gb=0,
                no_split_playall=True,
                no_extras=True,
                verify=False,
                sync_move=False,
                non_interactive=True,
                allow_mkvmerge_fallback=False,
                state=str(root / "state.json"),
            )
            verified_dev = drive.ResolvedMakemkvDevice("disc:0", verified=True)

            # Case 1: 466 MB actual vs 28.9 GB probed -> MUST FAIL CLOSED & skip on_optical_done!
            optical_done_hits = 0

            def on_done():
                nonlocal optical_done_hits
                optical_done_hits += 1

            def fake_popen_466mb(cmd, **kw):
                out_dir = Path(cmd[-1])
                p_mkv = out_dir / "title_t00.mkv"
                p_mkv.write_bytes(b"small")
                os.truncate(p_mkv, 466_000_000)  # 466 MB vs 28.9 GB!
                return _FakePopen(['MSG:5036,0,1,"1 titles saved"'])

            with mock.patch.object(ripper, "LOCAL_STAGING_BASE", root / "staging1"), \
                 mock.patch.object(nas, "LOCAL_LOCK_BASE", root / "locks"), \
                 mock.patch.object(ripper, "_free_gb", return_value=500.0), \
                 mock.patch.object(ripper._probe, "_optical_mounts", return_value=[]), \
                 mock.patch.object(ripper, "resolve_makemkv_device", return_value=verified_dev), \
                 mock.patch.object(ripper, "ffprobe_dur_s", return_value=8880.0), \
                 mock.patch.object(ripper.subprocess, "Popen", side_effect=fake_popen_466mb), \
                 contextlib.redirect_stdout(io.StringIO()):
                ok, reason = ripper.rip(
                    args, item, info, [0], target, {}, 1, on_optical_done=on_done
                )

            self.assertFalse(ok)
            self.assertIn("WRONG_DISC_SANITY_FAIL", reason)
            self.assertIn("size mismatch", reason)
            self.assertEqual(optical_done_hits, 0)
            self.assertEqual(list((root / "staging1").rglob("*.mkv")), [])

            # Case 2: Mismatched filename prefix (`Spider-Man- Homecoming_t00.mkv` under `SPIDER-MAN_NO_WAY_HOME`)
            def fake_popen_wrong_prefix(cmd, **kw):
                out_dir = Path(cmd[-1])
                p_mkv = out_dir / "Spider-Man- Homecoming_t00.mkv"
                p_mkv.write_bytes(b"wrong-title")
                os.truncate(p_mkv, 28_900_000_000)
                return _FakePopen(['MSG:5036,0,1,"1 titles saved"'])

            with mock.patch.object(ripper, "LOCAL_STAGING_BASE", root / "staging2"), \
                 mock.patch.object(nas, "LOCAL_LOCK_BASE", root / "locks"), \
                 mock.patch.object(ripper, "_free_gb", return_value=500.0), \
                 mock.patch.object(ripper._probe, "_optical_mounts", return_value=[]), \
                 mock.patch.object(ripper, "resolve_makemkv_device", return_value=verified_dev), \
                 mock.patch.object(ripper, "ffprobe_dur_s", return_value=8880.0), \
                 mock.patch.object(ripper.subprocess, "Popen", side_effect=fake_popen_wrong_prefix), \
                 contextlib.redirect_stdout(io.StringIO()):
                ok2, reason2 = ripper.rip(
                    args, item, info, [0], target, {}, 1, on_optical_done=on_done
                )

            self.assertFalse(ok2)
            self.assertIn("WRONG_DISC_SANITY_FAIL", reason2)
            self.assertIn("contradicts", reason2)
            self.assertEqual(optical_done_hits, 0)
            self.assertEqual(list((root / "staging2").rglob("*.mkv")), [])

            # Case 3: Matching prefix + matching size + matching dur -> PASSES!
            good_mkv = root / "Spider-Man- No Way Home_t00.mkv"
            good_mkv.write_bytes(b"ok")
            os.truncate(good_mkv, 28_900_000_000)
            with mock.patch.object(ripper, "ffprobe_dur_s", return_value=8880.0):
                s_ok, s_err = ripper._validate_staged_rips_sanity(args, info, [good_mkv])
            self.assertTrue(s_ok, s_err)

    def test_post_rip_sanity_gate_allows_bluray_720p_pip_secondary_stream_exemption(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = argparse.Namespace(
                expected_volume="PACIFIC_DISC3",
                state=str(root / "state.json"),
            )
            info = {
                "cinfo": {2: "The Pacific Disc 3", 32: "PACIFIC_DISC3"},
                "titles": {
                    4: {9: "1:00:24", 11: "8170000000"},  # 3624s, 8.17 GB probed raw M2TS/PiP
                },
            }
            pip_mkv = root / "The Pacific Disc 3_t04.mkv"
            pip_mkv.write_bytes(b"valid-720p-mkv")
            os.truncate(pip_mkv, 1_130_000_000)  # 1.13 GB (13.8% of 8.17 GB, ~2.49 Mbps)

            ffprobe_720p = SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {"streams": [{"codec_type": "video", "width": 1280, "height": 720}]}
                ),
                stderr="",
            )
            buf = io.StringIO()
            with mock.patch.object(ripper, "ffprobe_dur_s", return_value=3624.3), \
                 mock.patch.object(ripper.subprocess, "run", return_value=ffprobe_720p), \
                 contextlib.redirect_stdout(buf):
                ok, err = ripper._validate_staged_rips_sanity(args, info, [pip_mkv])

            self.assertTrue(ok, err)
            self.assertEqual(err, "")
            self.assertIn("size-ratio exemption", buf.getvalue())
            log_text = (root / "state.log").read_text(encoding="utf-8")
            self.assertIn("SANITY_EXEMPT", log_text)

            # Without an intact video stream (e.g. corrupt/dummy file), MUST fail closed!
            ffprobe_empty = SimpleNamespace(returncode=1, stdout="", stderr="Invalid data")
            with mock.patch.object(ripper, "ffprobe_dur_s", return_value=3624.3), \
                 mock.patch.object(ripper.subprocess, "run", return_value=ffprobe_empty):
                ok_bad_vid, err_bad_vid = ripper._validate_staged_rips_sanity(args, info, [pip_mkv])
            self.assertFalse(ok_bad_vid)
            self.assertIn("size mismatch", err_bad_vid)

            # Case 1 ratio guard: 466 MB vs 28.9 GB (1.6% < 10%) MUST STILL fail closed even with video!
            stub_info = {
                "cinfo": {2: "SPIDER-MAN_NO_WAY_HOME", 32: "SPIDER-MAN_NO_WAY_HOME"},
                "titles": {0: {9: "2:28:00", 11: "28900000000"}},
            }
            stub_args = argparse.Namespace(
                expected_volume="SPIDER-MAN_NO_WAY_HOME",
                state=str(root / "state2.json"),
            )
            stub_mkv = root / "title_t00.mkv"
            stub_mkv.write_bytes(b"small")
            os.truncate(stub_mkv, 466_000_000)
            with mock.patch.object(ripper, "ffprobe_dur_s", return_value=8880.0), \
                 mock.patch.object(ripper.subprocess, "run", return_value=ffprobe_720p):
                ok_stub, err_stub = ripper._validate_staged_rips_sanity(stub_args, stub_info, [stub_mkv])
            self.assertFalse(ok_stub)
            self.assertIn("size mismatch", err_stub)

    # --- P0-2: 25s remount early probe kill + exact device_node unmount + lock release before retry ---

    def test_probe_disc_25s_remount_kills_early_unmounts_exact_node_and_releases_lock_before_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock_dir = root / "locks"
            args = argparse.Namespace(
                makemkvcon="/fake/makemkvcon",
                device="disc:1",
                drive_device="/dev/disk6",
                drutil_drive=2,
                state=str(root / "state.json"),
            )

            events: list[str] = []
            unmount_calls: list[dict] = []
            resolve_calls: list[tuple[bool, bool]] = []
            lock_depth = 0
            attempt = 0

            @contextlib.contextmanager
            def tracked_lock(dev, target=None):
                nonlocal lock_depth
                lock_depth += 1
                events.append(f"lock_enter:{dev}")
                try:
                    yield
                finally:
                    events.append(f"lock_exit:{dev}")
                    lock_depth -= 1

            def fake_resolve(a, *, force_refresh=False):
                resolve_calls.append((force_refresh, lock_depth == 0))
                return "disc:1" if len(resolve_calls) == 1 else "disc:0"

            def fake_unmount(rdisk, drive_idx=None, *, drutil_drive=None, device_node=None):
                unmount_calls.append(
                    {
                        "rdisk": rdisk,
                        "drive_idx": drive_idx,
                        "drutil_drive": drutil_drive,
                        "device_node": device_node,
                    }
                )
                return True

            class _HangingFirstProc:
                def __init__(self):
                    self.stdout = self
                    self.returncode = -9
                    self.killed = False
                    self._gate = threading.Event()

                def __iter__(self):
                    return self

                def __next__(self):
                    self._gate.wait(timeout=30.0)
                    raise StopIteration

                def close(self):
                    pass

                def kill(self):
                    self.killed = True
                    self._gate.set()

                def wait(self, timeout=None):
                    return self.returncode

            first_proc = _HangingFirstProc()

            def fake_popen(cmd, **kw):
                nonlocal attempt
                attempt += 1
                if attempt == 1:
                    return first_proc
                return _FakePopen(
                    [
                        'CINFO:2,0,"WARRIOR"',
                        'TINFO:0,9,0,"2:20:00"',
                        'TINFO:0,11,0,"28900000000"',
                    ]
                )

            # Simulate clock advancing past 25s on attempt 1
            clock = [1000.0]

            def fake_time():
                if attempt == 1:
                    clock[0] += 15.0
                return clock[0]

            with mock.patch.dict(os.environ, {"BURNDVD_LOCK_DIR": str(lock_dir)}), \
                 mock.patch.object(probe, "disc_slot_lock", side_effect=tracked_lock), \
                 mock.patch.object(probe, "resolve_makemkv_device", side_effect=fake_resolve), \
                 mock.patch.object(probe, "_drive_idx_from_args", return_value=None), \
                 mock.patch.object(probe, "_optical_mounts", return_value=[]), \
                 mock.patch.object(probe, "optical_mount_point", return_value=Path("/Volumes/WARRIOR")), \
                 mock.patch.object(probe, "unmount_blocking_volume", side_effect=fake_unmount), \
                 mock.patch.object(probe.subprocess, "Popen", side_effect=fake_popen), \
                 mock.patch.object(probe.time, "time", side_effect=fake_time), \
                 contextlib.redirect_stdout(io.StringIO()):
                res = probe.probe_disc(args)

            self.assertIsNotNone(res)
            self.assertIn(0, res["titles"])
            self.assertTrue(first_proc.killed)
            # Exact device_node passed to unmount_blocking_volume (never MakeMKV disc:N int!)
            self.assertTrue(unmount_calls)
            self.assertEqual(unmount_calls[0]["device_node"], "/dev/disk6")
            self.assertEqual(unmount_calls[0]["drutil_drive"], 2)
            self.assertIsNone(unmount_calls[0]["drive_idx"])
            # Second resolve_makemkv_device(force_refresh=True) happened AFTER first lock was released!
            self.assertEqual(resolve_calls[1], (True, True))
            self.assertEqual(
                events,
                ["lock_enter:disc:1", "lock_exit:disc:1", "lock_enter:disc:0", "lock_exit:disc:0"],
            )

    # --- P0-3: Atomic .exit sentinel + receipts blank line & 0600 ---

    def test_atomic_write_exit_sentinel_0600_no_leftover_tmp(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = Path(tmp) / "state-test.json"
            ripper._write_exit_sentinel(str(st), 0, "done")
            ex = Path(f"{st}.exit")
            self.assertTrue(ex.is_file())
            self.assertEqual(os.stat(ex).st_mode & 0o777, 0o600)
            doc = json.loads(ex.read_text(encoding="utf-8"))
            self.assertEqual(doc["exit_code"], 0)
            self.assertEqual(doc["reason"], "done")
            self.assertEqual(list(Path(tmp).glob("*.tmp.*")), [])

    def test_receipts_skips_blank_lines_and_enforces_0600(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "receipts.jsonl"
            item = QueueItem(title="Show", type="tv-season", discs=1, target_root=tmp, format="BD", season=1)
            receipts.append_disc_receipt(ledger, item, 1, "fp-abc", ["/nas/ep1.mkv"])
            self.assertEqual(os.stat(ledger).st_mode & 0o777, 0o600)
            # Inject blank lines -> disc_receipt_seen must skip them cleanly
            with ledger.open("a", encoding="utf-8") as fh:
                fh.write("\n   \n")
            self.assertTrue(receipts.disc_receipt_seen(ledger, "fp-abc"))
            self.assertFalse(receipts.disc_receipt_seen(ledger, "fp-other"))

    # --- P1: verify fail-closed when decoded_s is None + remux duration verification ---

    def test_verify_single_fails_closed_when_decoded_s_missing_and_timeout_handled(self):
        with tempfile.TemporaryDirectory() as tmp:
            mkv = Path(tmp) / "sample.mkv"
            mkv.write_bytes(b"0" * 1024)
            with mock.patch.object(ripper, "_probe_verify_meta", return_value=(120.0, "h264", None)), \
                 mock.patch.object(
                     ripper.subprocess,
                     "run",
                     return_value=subprocess.CompletedProcess(["ffmpeg"], 0, stdout="", stderr=""),
                 ):
                ok, err = ripper._verify_single(str(mkv))
            self.assertFalse(ok)
            self.assertIn("no decoded duration", err)

            with mock.patch.object(
                ripper.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(["ffmpeg"], 3600),
            ):
                proc, stderr_txt = ripper._run_verify_ffmpeg(str(mkv), use_vt=False)
            self.assertEqual(proc.returncode, 124)
            self.assertIn("timed out", stderr_txt)

    def test_remux_mkv_timestamps_lossless_verifies_duration_before_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "ep.mkv"
            src.write_bytes(b"ORIGINAL-CONTENT")

            def fake_mkvmerge(cmd, **kw):
                self.assertIn("timeout", kw)
                tmp_out = Path(cmd[cmd.index("-o") + 1])
                tmp_out.write_bytes(b"TRUNCATED-OUTPUT")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with mock.patch.object(ripper, "MKVMERGE_BIN", "/usr/bin/true"), \
                 mock.patch.object(ripper.os.path, "isfile", return_value=True), \
                 mock.patch.object(ripper.os, "access", return_value=True), \
                 mock.patch.object(ripper.subprocess, "run", side_effect=fake_mkvmerge), \
                 mock.patch.object(ripper, "ffprobe_dur_s", side_effect=[1400.0, 200.0]):
                ok, err = ripper._remux_mkv_timestamps_lossless(str(src))

            self.assertFalse(ok)
            self.assertIn("duration mismatch", err)
            self.assertEqual(src.read_bytes(), b"ORIGINAL-CONTENT")

    # --- P1: glob.escape on [2024] titles in playall split ---

    def test_playall_split_handles_brackets_in_title_with_glob_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            staging = Path(tmp)
            src = staging / "Anime [2024]_t00.mkv"
            src.write_bytes(b"playall")

            def fake_mkvmerge(cmd, **kw):
                self.assertIn("timeout", kw)
                out_tpl = Path(cmd[cmd.index("-o") + 1])
                for i in (1, 2):
                    (out_tpl.parent / f"{out_tpl.stem}-{i:03d}.mkv").write_bytes(f"p{i}".encode())
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with mock.patch.object(selection.subprocess, "run", side_effect=fake_mkvmerge), \
                 mock.patch.object(selection, "_verify_split_mkv", return_value=(True, 1380.0, "")):
                promoted, err = selection._split_via_mkvmerge(
                    src,
                    [5],
                    [1380.0, 1380.0],
                    staging,
                    "/opt/homebrew/bin/mkvmerge",
                )

            self.assertIsNone(err)
            self.assertEqual(len(promoted), 2)

    # --- P1: nas._title_complete dur AND size + 0o644 + subocr srt 0o644 ---

    def test_nas_title_complete_requires_both_dur_and_size_and_0644_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            staged = Path(tmp) / "title_t00.mkv"
            staged.write_bytes(b"small")
            os.truncate(staged, 466_000_000)
            info = {"titles": {0: {9: "2:00:00", 11: "28900000000"}}}
            # Even if duration matches, 466 MB vs 28.9 GB MUST be False!
            with mock.patch.object(nas, "ffprobe_dur_s", return_value=7200.0):
                self.assertFalse(nas._title_complete(staged, info))

            # Both duration and size match -> True
            os.truncate(staged, 28_500_000_000)
            with mock.patch.object(nas, "ffprobe_dur_s", return_value=7200.0):
                self.assertTrue(nas._title_complete(staged, info))

            # SRT writer sets 0o644
            srt_path = Path(tmp) / "movie.en.srt"
            subocr_srt.write_srt([(1000, 2000, "Hi")], srt_path)
            self.assertEqual(os.stat(srt_path).st_mode & 0o777, 0o644)

            # move_with_progress sets 0o644 on published file
            src_small = Path(tmp) / "src.mkv"
            dst_small = Path(tmp) / "dst.mkv"
            src_small.write_bytes(b"valid-payload")
            with mock.patch.object(nas, "_verify_nas_mount_identity", return_value=True):
                nas.move_with_progress(src_small, dst_small)
            self.assertEqual(os.stat(dst_small).st_mode & 0o777, 0o644)


    # --- P0: AB-BA swapped-slot mutual deadlock regression (2026-12-03) ---

    def test_abba_swapped_slot_pinned_drives_resolve_cleanly_without_deadlock(self):
        """AB-BA swapped-slot regression:
        Process A (MOBP8JD4640, /dev/disk5, LAWRENCE) launches with stale --device disc:1,
        Process B (MO8Q4283637, /dev/disk6, MAD_MAX) launches with stale --device disc:2,
        while live MakeMKV reports disc:1 = MO8Q4283637 (MAD_MAX) and
        disc:2 = MOBP8JD4640 (LAWRENCE).

        Verifies BOTH layers of the fix:
        1. Outer pinned queue locks hold ONLY physical identity (dev-*.lock, serial-*.lock)
           and do NOT acquire disc-1.lock / disc-2.lock or publish stale disc claims, so
           two concurrent processes resolve A -> disc:2 and B -> disc:1 and acquire their
           verified disc-2.lock / disc-1.lock with ZERO deadlock and ZERO DriveSlotConflictError.
        2. Belt-and-suspenders: even if a legacy sibling process DOES hold a stale
           pid-*.claim/disc or disc-N.lock for a DIFFERENT optical serial (with no active
           makemkvcon on that slot), resolve_makemkv_device() still resolves cleanly for
           the true serial owner; conversely, same-serial foreign claims or an active
           foreign `makemkvcon mkv disc:N` STILL fail closed with DriveSlotConflictError.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock_dir = root / "locks"
            claim_dir = root / "claims"
            lock_dir.mkdir(parents=True)
            claim_dir.mkdir(parents=True)

            drv_rows = (
                'DRV:0,2,999,12,"BD-RE BU40N 1.03 MOEQ41G4438","SUPERBAD_BONUS","/dev/rdisk4"\n'
                'DRV:1,2,999,12,"BD-RE BU40N 1.03 MO8Q4283637","MAD_MAX_FURY_ROAD","/dev/rdisk6"\n'
                'DRV:2,2,999,12,"BD-RE BU40N 1.03 MOBP8JD4640","LAWRENCE_OF_ARABIA_DISC_1","/dev/rdisk5"\n'
            )

            # Layer 1: Real two-process AB-BA concurrency test (Process B holds outer
            # pinned locks + claim in a separate OS process while Process A holds its own
            # outer pinned locks + claim in this process; BOTH resolve & lock verified slots).
            ready_file = root / "proc_b.ready"
            go_file = root / "proc_b.go"
            result_file = root / "proc_b.result"
            proc_b_script = root / "proc_b.py"
            proc_b_script.write_text(
                f"""import os, sys, time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from burndvd import drive

drv_rows = {drv_rows!r}
args_b = SimpleNamespace(
    device="disc:2",
    drive_device="/dev/disk6",
    drive_serial="MO8Q4283637",
    expected_volume="MAD_MAX_FURY_ROAD",
    state={str(root / 'mad_max.state.json')!r},
    makemkvcon="/fake/makemkvcon",
)
with mock.patch.dict(
    os.environ,
    {{
        "HOME": {str(root)!r},
        "BURNDVD_LOCK_DIR": {str(lock_dir)!r},
        "BURNDVD_CLAIM_DIR": {str(claim_dir)!r},
        "BURNDVD_DRIVE_DEVICE": "/dev/disk6",
        "BURNDVD_DRIVE_SERIAL": "MO8Q4283637",
    }},
    clear=False,
), mock.patch.object(
    drive.subprocess,
    "run",
    return_value=SimpleNamespace(returncode=0, stdout=drv_rows, stderr=""),
):
    with drive.slot_lock_scope():
        with drive.disc_slot_lock(args_b.device, target=args_b, include_slot_lock=False), \
             drive.pid_drive_claim(args_b.device, target=args_b, include_disc=False):
            Path({str(ready_file)!r}).write_text(str(os.getpid()), encoding="utf-8")
            deadline = time.time() + 10.0
            while not Path({str(go_file)!r}).exists() and time.time() < deadline:
                time.sleep(0.02)
            resolved_b = drive.resolve_makemkv_device(args_b, force_refresh=True)
            with drive.disc_slot_lock(resolved_b, target=args_b):
                Path({str(result_file)!r}).write_text(
                    f"{{resolved_b}}|{{resolved_b.verified}}|{{resolved_b.serial}}",
                    encoding="utf-8",
                )
""",
                encoding="utf-8",
            )
            env_b = dict(os.environ)
            env_b["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
            proc_b = subprocess.Popen([sys.executable, str(proc_b_script)], env=env_b)
            try:
                deadline = time.time() + 10.0
                while not ready_file.exists() and time.time() < deadline:
                    time.sleep(0.02)
                self.assertTrue(ready_file.exists(), "Process B failed to acquire outer physical locks")
                # Outer lock MUST NOT hold disc-2.lock or write stale disc claim
                self.assertFalse((lock_dir / "disc-2.lock").exists())
                self.assertTrue((lock_dir / "dev-disk6.lock").exists())
                self.assertTrue((lock_dir / "serial-MO8Q4283637.lock").exists())

                args_a = SimpleNamespace(
                    device="disc:1",
                    drive_device="/dev/disk5",
                    drive_serial="MOBP8JD4640",
                    expected_volume="LAWRENCE_OF_ARABIA_DISC_1",
                    state=str(root / "lawrence.state.json"),
                    makemkvcon="/fake/makemkvcon",
                )
                with mock.patch.dict(
                    os.environ,
                    {
                        "HOME": str(root),
                        "BURNDVD_LOCK_DIR": str(lock_dir),
                        "BURNDVD_CLAIM_DIR": str(claim_dir),
                        "BURNDVD_DRIVE_DEVICE": "/dev/disk5",
                        "BURNDVD_DRIVE_SERIAL": "MOBP8JD4640",
                    },
                    clear=False,
                ), mock.patch.object(
                    drive.subprocess,
                    "run",
                    return_value=SimpleNamespace(returncode=0, stdout=drv_rows, stderr=""),
                ):
                    with drive.slot_lock_scope():
                        with drive.disc_slot_lock(args_a.device, target=args_a, include_slot_lock=False), \
                             drive.pid_drive_claim(args_a.device, target=args_a, include_disc=False):
                            # Neither A nor B holds disc-1.lock / disc-2.lock yet
                            self.assertFalse((lock_dir / "disc-1.lock").exists())
                            self.assertFalse((lock_dir / "disc-2.lock").exists())
                            # Release Process B to resolve & acquire verified disc:1 concurrently
                            go_file.write_text("go", encoding="utf-8")
                            resolved_a = drive.resolve_makemkv_device(args_a, force_refresh=True)
                            self.assertEqual(str(resolved_a), "disc:2")
                            self.assertTrue(resolved_a.verified)
                            self.assertEqual(resolved_a.serial, "MOBP8JD4640")
                            with drive.disc_slot_lock(resolved_a, target=args_a):
                                # While inside probe/rip, disc-2.lock & pid-<pid>.claim/disc=2 are active
                                disc_file = claim_dir / f"pid-{os.getpid()}.claim" / "disc"
                                self.assertEqual(disc_file.read_text(encoding="utf-8").strip(), "2")
                            # Immediately cleared when probe/rip exits
                            self.assertFalse((claim_dir / f"pid-{os.getpid()}.claim" / "disc").exists())

                proc_b.wait(timeout=10)
                self.assertEqual(proc_b.returncode, 0)
                self.assertEqual(result_file.read_text(encoding="utf-8").strip(), "disc:1|True|MO8Q4283637")
            finally:
                if proc_b.poll() is None:
                    proc_b.terminate()
                    proc_b.wait(timeout=5)

            # Layer 2 (belt-and-suspenders): even with a legacy sibling holding a stale
            # pid-*.claim/disc=2 for a DIFFERENT serial (MO8Q4283637), Lawrence (MOBP8JD4640)
            # resolves disc:2 cleanly when no foreign makemkvcon is active on disc:2.
            sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            try:
                stale_claim = claim_dir / f"pid-{sleeper.pid}.claim"
                stale_claim.mkdir(parents=True, exist_ok=True)
                (stale_claim / "pid").write_text(f"{sleeper.pid}\n", encoding="utf-8")
                (stale_claim / "disc").write_text("2\n", encoding="utf-8")
                (stale_claim / "dev").write_text("/dev/disk6\n", encoding="utf-8")
                (stale_claim / "serial").write_text("MO8Q4283637\n", encoding="utf-8")
                (stale_claim / "state").write_text(str(root / "mad_max.state.json") + "\n", encoding="utf-8")

                args_a2 = SimpleNamespace(
                    device="disc:1",
                    drive_device="/dev/disk5",
                    drive_serial="MOBP8JD4640",
                    expected_volume="LAWRENCE_OF_ARABIA_DISC_1",
                    state=str(root / "lawrence.state.json"),
                    makemkvcon="/fake/makemkvcon",
                )
                with mock.patch.dict(
                    os.environ,
                    {
                        "HOME": str(root),
                        "BURNDVD_LOCK_DIR": str(lock_dir),
                        "BURNDVD_CLAIM_DIR": str(claim_dir),
                        "BURNDVD_DRIVE_DEVICE": "/dev/disk5",
                        "BURNDVD_DRIVE_SERIAL": "MOBP8JD4640",
                    },
                    clear=False,
                ), mock.patch.object(
                    drive.subprocess,
                    "run",
                    return_value=SimpleNamespace(returncode=0, stdout=drv_rows, stderr=""),
                ):
                    # 2a. Different serial + NO active makemkvcon on disc:2 -> allowed!
                    with mock.patch.object(drive, "_active_process_lines", return_value=[]):
                        res = drive.resolve_makemkv_device(args_a2, force_refresh=True)
                        self.assertEqual(str(res), "disc:2")
                        self.assertTrue(res.verified)

                    # 2b. Different serial + ACTIVE makemkvcon mkv disc:2 -> MUST fail closed!
                    with mock.patch.object(
                        drive,
                        "_active_process_lines",
                        return_value=[(sleeper.pid, "/Applications/MakeMKV.app/Contents/MacOS/makemkvcon -r mkv disc:2 0 /tmp/stage")],
                    ):
                        with self.assertRaises(drive.DriveSlotConflictError):
                            drive.resolve_makemkv_device(args_a2, force_refresh=True)

                    # 2c. SAME serial (MOBP8JD4640) held by another live process -> MUST fail closed!
                    (stale_claim / "serial").write_text("MOBP8JD4640\n", encoding="utf-8")
                    with mock.patch.object(drive, "_active_process_lines", return_value=[]):
                        with self.assertRaises(drive.DriveSlotConflictError):
                            drive.resolve_makemkv_device(args_a2, force_refresh=True)
            finally:
                sleeper.terminate()
                sleeper.wait(timeout=5)

if __name__ == "__main__":
    unittest.main()
