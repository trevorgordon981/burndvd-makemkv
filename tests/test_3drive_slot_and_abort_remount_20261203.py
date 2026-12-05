"""Regression tests for 2026-12-03 3-drive simultaneous probe refusal & abort auto-remount."""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from burndvd import drive, probe, ripper
from burndvd.cli import ripqueue


THREE_DRIVE_SWAP_DRV = "\n".join(
    [
        'DRV:0,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOEQ41G4438","THE_SHAWSHANK_REDEMPTION","/dev/rdisk4"',
        'DRV:1,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MO8Q4283637","GHOST_IN_THE_SHELL_UHD","/dev/rdisk6"',
        'DRV:2,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOBP8JD4640","Batman_Beyond_D1","/dev/rdisk5"',
        'DRV:3,256,999,0,"","",""',
    ]
)

THREE_DRIVE_THIRD_STATE0_DRV = "\n".join(
    [
        'DRV:0,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOEQ41G4438","THE_SHAWSHANK_REDEMPTION","/dev/rdisk4"',
        'DRV:1,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MO8Q4283637","GHOST_IN_THE_SHELL_UHD","/dev/rdisk6"',
        'DRV:2,0,999,0,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOBP8JD4640","",""',
        'DRV:3,256,999,0,"","",""',
    ]
)

THREE_DRIVE_NOSCAN_DRV = "\n".join(
    [
        'DRV:0,0,999,0,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOEQ41G4438","",""',
        'DRV:1,0,999,0,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MO8Q4283637","",""',
        'DRV:2,0,999,0,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOBP8JD4640","",""',
        'DRV:3,256,999,0,"","",""',
    ]
)


def _plant_foreign_claim(
    claim_dir: Path,
    *,
    pid: int,
    disc: int,
    dev: str,
    serial: str,
    volume: str,
    state: str,
) -> Path:
    cpath = claim_dir / f"pid-{pid}.claim"
    cpath.mkdir(parents=True, exist_ok=True)
    (cpath / "pid").write_text(f"{pid}\n", encoding="utf-8")
    (cpath / "disc").write_text(f"{disc}\n", encoding="utf-8")
    (cpath / "dev").write_text(f"{dev}\n", encoding="utf-8")
    (cpath / "serial").write_text(f"{serial}\n", encoding="utf-8")
    (cpath / "volume").write_text(f"{volume}\n", encoding="utf-8")
    (cpath / "state").write_text(f"{state}\n", encoding="utf-8")
    return cpath


class TestThreeDriveSlotAndAbortRemount(unittest.TestCase):
    def setUp(self):
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                drive.DRUTIL_DRIVE_ENV: "",
                drive.DRIVE_DEVICE_ENV: "",
                drive.DRIVE_SERIAL_ENV: "",
                drive.DRIVE_USB_SERIAL_ENV: "",
                "BURNDVD_LOCK_DIR": "",
                "BURNDVD_CLAIM_DIR": "",
                drive.IDENTITY_MAP_ENV: "",
            },
            clear=False,
        )
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()

    def test_3drive_swapped_disc_raises_volume_mismatch_and_aborts_immediately_without_looping(self):
        """Bug 1 live scenario (2026-12-03 19:00-19:06 PST):
        While disc:0 (Shawshank) and disc:1 (Ghost in the Shell) actively rip,
        disc:2 (MOBP8JD4640, /dev/disk5) has Batman_Beyond_D1 inserted while the
        running job expects DARK_KNIGHT_RISES.
        - resolve_makemkv_device() raises DiscVolumeMismatchError (subclass of DriveSlotConflictError).
        - probe_disc() propagates DiscVolumeMismatchError instead of swallowing it as None.
        - ripqueue.main() exits 4 immediately (never enters retry/respin loop).
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claim_dir = root / ".cache" / "burndvd" / "drive-claims"
            lock_dir = root / ".cache" / "burndvd" / "locks"
            queue_csv = root / "queue.csv"
            queue_csv.write_text(
                "title,type,discs,target_root,format,notes\n"
                f"The Dark Knight Rises (2012),movie,1,{root / 'nas'},4K,launched from auto-ripper (DARK_KNIGHT_RISES)\n",
                encoding="utf-8",
            )
            state_json = root / "state-dkr.json"
            fake_mkv = root / "makemkvcon"
            fake_mkv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_mkv.chmod(0o755)

            sleeper0 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            sleeper1 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            try:
                _plant_foreign_claim(
                    claim_dir,
                    pid=sleeper0.pid,
                    disc=0,
                    dev="/dev/disk4",
                    serial="MOEQ41G4438",
                    volume="THE_SHAWSHANK_REDEMPTION",
                    state=str(root / "shawshank.state.json"),
                )
                _plant_foreign_claim(
                    claim_dir,
                    pid=sleeper1.pid,
                    disc=1,
                    dev="/dev/disk6",
                    serial="MO8Q4283637",
                    volume="GHOST_IN_THE_SHELL_UHD",
                    state=str(root / "gits.state.json"),
                )
                args = SimpleNamespace(
                    device="disc:2",
                    drive_device="/dev/disk5",
                    drive_serial="MOBP8JD4640",
                    usb_serial="0025084C01A9",
                    expected_volume="DARK_KNIGHT_RISES",
                    state=str(state_json),
                    makemkvcon=str(fake_mkv),
                )
                env = {
                    "HOME": str(root),
                    "BURNDVD_LOCK_DIR": str(lock_dir),
                    "BURNDVD_CLAIM_DIR": str(claim_dir),
                    "BURNDVD_DRIVE_DEVICE": "/dev/disk5",
                    "BURNDVD_DRIVE_SERIAL": "MOBP8JD4640",
                    "BURNDVD_USB_SERIAL": "0025084C01A9",
                }
                with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                    drive.subprocess,
                    "run",
                    return_value=SimpleNamespace(returncode=0, stdout=THREE_DRIVE_SWAP_DRV, stderr=""),
                ):
                    with self.assertRaises(drive.DiscVolumeMismatchError) as ctx:
                        drive.resolve_makemkv_device(args, force_refresh=True)
                    self.assertIsInstance(ctx.exception, drive.DriveSlotConflictError)
                    self.assertIn("Batman_Beyond_D1", str(ctx.exception))
                    self.assertIn("DARK_KNIGHT_RISES", str(ctx.exception))

                    # probe_disc MUST propagate DiscVolumeMismatchError (never swallow -> None)
                    with self.assertRaises(drive.DiscVolumeMismatchError), contextlib.redirect_stdout(io.StringIO()):
                        probe.probe_disc(args, force_refresh=True)

                    # End-to-end ripqueue.main() MUST abort immediately with exit 4 (no respin loop)
                    argv = [
                        "ripqueue.py",
                        "--queue", str(queue_csv),
                        "--state", str(state_json),
                        "--device", "disc:2",
                        "--makemkvcon", str(fake_mkv),
                        "--non-interactive",
                        "--expected-volume", "DARK_KNIGHT_RISES",
                    ]
                    with mock.patch.object(sys, "argv", argv), \
                         mock.patch.object(ripqueue, "_drive_identity", return_value="HL-DT-ST BD-RE BU40N 1.03"), \
                         mock.patch.object(ripqueue, "check_key_expiry"), \
                         mock.patch.object(ripper, "time", SimpleNamespace(sleep=lambda _s: None, time=lambda: 1000.0)), \
                         mock.patch.object(ripper, "respin_drive") as mock_respin, \
                         contextlib.redirect_stdout(io.StringIO()), \
                         contextlib.redirect_stderr(io.StringIO()):
                        with self.assertRaises(SystemExit) as sysexit:
                            ripqueue.main()
                    self.assertEqual(sysexit.exception.code, 4)
                    mock_respin.assert_not_called()
                    log_text = state_json.with_suffix(".log").read_text(encoding="utf-8")
                    self.assertIn("DISC_INTENT_MISMATCH", log_text)
            finally:
                for p in (sleeper0, sleeper1):
                    p.terminate()
                    p.wait(timeout=5)

    def test_3drive_full_info_list_state0_uncontested_serial_resolves_cleanly(self):
        """Bug 1b: While disc:0 and disc:1 are actively ripping (foreign claims),
        full `makemkvcon -r info list` returns disc:2 (MOBP8JD4640) with state=0
        (unmounted / spinning up: empty device_node and empty volume, has_media=False).
        resolve_makemkv_device() MUST resolve to disc:2 (even if orig_idx was stale disc:0)
        instead of rejecting it, and MUST still fail closed if disc:2 has a foreign claim."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claim_dir = root / ".cache" / "burndvd" / "drive-claims"
            lock_dir = root / ".cache" / "burndvd" / "locks"
            sleeper0 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            sleeper1 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            sleeper2 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            try:
                _plant_foreign_claim(
                    claim_dir,
                    pid=sleeper0.pid,
                    disc=0,
                    dev="/dev/disk4",
                    serial="MOEQ41G4438",
                    volume="THE_SHAWSHANK_REDEMPTION",
                    state=str(root / "shawshank.state.json"),
                )
                _plant_foreign_claim(
                    claim_dir,
                    pid=sleeper1.pid,
                    disc=1,
                    dev="/dev/disk6",
                    serial="MO8Q4283637",
                    volume="GHOST_IN_THE_SHELL_UHD",
                    state=str(root / "gits.state.json"),
                )
                args = SimpleNamespace(
                    device="disc:0",  # Stale/shifted initial slot!
                    drive_device="/dev/disk5",
                    drive_serial="MOBP8JD4640",
                    expected_volume="DARK_KNIGHT_RISES",
                    state=str(root / "dkr.state.json"),
                    makemkvcon="/fake/makemkvcon",
                )
                env = {
                    "HOME": str(root),
                    "BURNDVD_LOCK_DIR": str(lock_dir),
                    "BURNDVD_CLAIM_DIR": str(claim_dir),
                }
                with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(
                    drive.subprocess,
                    "run",
                    return_value=SimpleNamespace(returncode=0, stdout=THREE_DRIVE_THIRD_STATE0_DRV, stderr=""),
                ):
                    resolved = drive.resolve_makemkv_device(args, force_refresh=True)
                    self.assertEqual(str(resolved), "disc:2")
                    self.assertEqual(resolved.serial, "MOBP8JD4640")
                    self.assertFalse(resolved.verified)

                    # Safety invariant: if disc:2 IS claimed by another active rip on MOBP8JD4640, fail closed!
                    _plant_foreign_claim(
                        claim_dir,
                        pid=sleeper2.pid,
                        disc=2,
                        dev="/dev/disk5",
                        serial="MOBP8JD4640",
                        volume="DARK_KNIGHT_RISES",
                        state=str(root / "other-dkr.state.json"),
                    )
                    with self.assertRaises(drive.DriveSlotConflictError):
                        drive.resolve_makemkv_device(args, force_refresh=True)
            finally:
                for p in (sleeper0, sleeper1, sleeper2):
                    p.terminate()
                    p.wait(timeout=5)

    def test_3drive_noscan_fallback_uses_ioregistry_when_identity_map_empty(self):
        """Bug 1c: When full `info list` times out and `--noscan info list` returns all 3 drives
        with state=0 and empty device_node/volume, and drive-identity-map.json does not yet map
        USB bridge serial 0025084C01A9 -> MOBP8JD4640, IORegistry enrichment resolves disc:2 cleanly."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claim_dir = root / ".cache" / "burndvd" / "drive-claims"
            lock_dir = root / ".cache" / "burndvd" / "locks"
            id_map = root / "missing-identity-map.json"

            def fake_run(cmd, **kw):
                if "--noscan" in cmd:
                    return SimpleNamespace(returncode=0, stdout=THREE_DRIVE_NOSCAN_DRV, stderr="")
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=45)

            ioreg_rows = [
                {"device_node": "/dev/disk4", "bsd_name": "disk4", "usb_serial": "002603490860", "optical_serial": "MOEQ41G4438", "location_id": "0x1"},
                {"device_node": "/dev/disk6", "bsd_name": "disk6", "usb_serial": "00260349086C", "optical_serial": "MO8Q4283637", "location_id": "0x2"},
                {"device_node": "/dev/disk5", "bsd_name": "disk5", "usb_serial": "0025084C01A9", "optical_serial": "MOBP8JD4640", "location_id": "0x3"},
            ]
            args = SimpleNamespace(
                device="disc:0",
                drive_device="/dev/disk5",
                drive_serial="0025084C01A9",
                usb_serial="0025084C01A9",
                expected_volume="Batman_Beyond_D1",
                state=str(root / "bb.state.json"),
                makemkvcon="/fake/makemkvcon",
            )
            env = {
                "HOME": str(root),
                "BURNDVD_LOCK_DIR": str(lock_dir),
                "BURNDVD_CLAIM_DIR": str(claim_dir),
                drive.IDENTITY_MAP_ENV: str(id_map),
            }
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch.object(drive.subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(drive, "_ioreg_optical_drives", return_value=ioreg_rows):
                resolved = drive.resolve_makemkv_device(args, force_refresh=True)
            self.assertEqual(str(resolved), "disc:2")
            self.assertEqual(resolved.serial, "MOBP8JD4640")
            self.assertFalse(resolved.verified)

    def test_unmount_blocking_volume_ignores_stale_drutil_drive_when_device_node_explicit(self):
        """Zero-downside safety fix: when explicit device_node=/dev/disk5 is provided,
        a stale drutil_drive=3 (which renumbered to /dev/disk6) must NEVER cause /dev/disk6
        to be unmounted."""
        unmounted_cmds: list[list[str]] = []

        def fake_run(cmd, **kw):
            if cmd[0] == "pkill":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if cmd[0] == drive.MOUNT_BIN:
                return SimpleNamespace(
                    returncode=0,
                    stdout=(
                        "/dev/disk5 on /Volumes/DARK_KNIGHT_RISES (udf, local, read-only)\n"
                        "/dev/disk6 on /Volumes/GHOST_IN_THE_SHELL_UHD (udf, local, read-only)\n"
                    ),
                    stderr="",
                )
            if cmd[0] == drive.DISKUTIL_BIN:
                unmounted_cmds.append(list(cmd))
                return SimpleNamespace(returncode=0, stdout="Volume unmounted", stderr="")
            raise AssertionError(f"unexpected subprocess cmd: {cmd}")

        with drive.slot_lock_scope(), \
             mock.patch.object(drive.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(drive, "_drutil_disk_node", return_value="/dev/disk6") as mock_drutil, \
             contextlib.redirect_stdout(io.StringIO()):
            did = drive.unmount_blocking_volume(None, drutil_drive=3, device_node="/dev/disk5")
        self.assertTrue(did)
        mock_drutil.assert_not_called()
        self.assertEqual(unmounted_cmds, [[drive.DISKUTIL_BIN, "unmount", "/dev/disk5"]])

    def test_volume_mismatch_abort_remounts_auto_unmounted_drive_after_releasing_locks(self):
        """Bug 2 regression: when burndvd auto-unmounts /dev/disk5 before probing and then
        aborts on probed-disc volume mismatch ('Batman Beyond' != 'DARK_KNIGHT_RISES'),
        it MUST release its drive locks/claims and best-effort remount /dev/disk5 via
        `diskutil mount /dev/disk5` so auto_ripper immediately sees the swapped disc."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock_dir = root / ".cache" / "burndvd" / "locks"
            claim_dir = root / ".cache" / "burndvd" / "drive-claims"
            queue_csv = root / "queue.csv"
            queue_csv.write_text(
                "title,type,discs,target_root,format,notes\n"
                f"The Dark Knight Rises (2012),movie,1,{root / 'nas'},4K,launched from auto-ripper (DARK_KNIGHT_RISES)\n",
                encoding="utf-8",
            )
            state_json = root / "state-dkr.json"
            fake_mkv = root / "makemkvcon"
            fake_mkv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_mkv.chmod(0o755)

            events: list[tuple[str, object]] = []
            mounted_state = {"disk5_mounted": True}

            def fake_drive_run(cmd, **kw):
                if cmd[0] == "pkill":
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                if cmd[0] == drive.MOUNT_BIN:
                    out = (
                        "/dev/disk5 on /Volumes/Batman_Beyond_D1 (udf, local, read-only)\n"
                        if mounted_state["disk5_mounted"]
                        else ""
                    )
                    return SimpleNamespace(returncode=0, stdout=out, stderr="")
                if cmd[0] == drive.DISKUTIL_BIN and len(cmd) >= 3 and cmd[1] == "unmount":
                    mounted_state["disk5_mounted"] = False
                    events.append(("unmount", cmd[-1]))
                    return SimpleNamespace(returncode=0, stdout="Unmounted", stderr="")
                if cmd[0] == drive.DISKUTIL_BIN and len(cmd) >= 3 and cmd[1] == "mount":
                    # Verify pid-*.claim is ALREADY removed before remount wakes WatchPaths!
                    claim_exists = (claim_dir / f"pid-{os.getpid()}.claim").exists()
                    events.append(("remount", cmd[-1], claim_exists, kw.get("timeout")))
                    mounted_state["disk5_mounted"] = True
                    return SimpleNamespace(returncode=0, stdout="Mounted", stderr="")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            def fake_wait_for_disc(args, state):
                # Simulate probe_disc() auto-unmounting /dev/disk5 right before probing Batman Beyond
                drive.unmount_blocking_volume(None, device_node="/dev/disk5")
                return (
                    "disc",
                    {
                        "cinfo": {
                            2: "Batman Beyond™: The Complete Series Disc 1",
                            32: "Batman_Beyond_D1",
                        },
                        "titles": {1: {2: "Ep 1", 9: "0:22:00", 10: "4.0 GB", 11: "4000000000"}},
                        "msgs": [],
                    },
                )

            argv = [
                "ripqueue.py",
                "--queue", str(queue_csv),
                "--state", str(state_json),
                "--device", "disc:2",
                "--makemkvcon", str(fake_mkv),
                "--non-interactive",
                "--expected-volume", "DARK_KNIGHT_RISES",
            ]
            env = {
                "HOME": str(root),
                "BURNDVD_LOCK_DIR": str(lock_dir),
                "BURNDVD_CLAIM_DIR": str(claim_dir),
                "BURNDVD_DRIVE_DEVICE": "/dev/disk5",
                "BURNDVD_DRIVE_SERIAL": "MOBP8JD4640",
            }
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch.object(sys, "argv", argv), \
                 mock.patch.object(drive.subprocess, "run", side_effect=fake_drive_run), \
                 mock.patch.object(drive, "_is_node_claimed_by_foreign_rip", return_value=False), \
                 mock.patch.object(ripqueue, "_drive_identity", return_value="HL-DT-ST BD-RE BU40N 1.03"), \
                 mock.patch.object(ripqueue, "check_key_expiry"), \
                 mock.patch.object(ripqueue, "wait_for_disc", side_effect=fake_wait_for_disc), \
                 contextlib.redirect_stdout(io.StringIO()), \
                 contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as sysexit:
                    ripqueue.main()

            self.assertEqual(sysexit.exception.code, 4)
            self.assertEqual(events[0], ("unmount", "/dev/disk5"))
            self.assertEqual(events[1][0], "remount")
            self.assertEqual(events[1][1], "/dev/disk5")
            # pid-*.claim MUST be released BEFORE diskutil mount runs!
            self.assertFalse(events[1][2])
            self.assertLessEqual(events[1][3], 15.0)
            self.assertTrue(mounted_state["disk5_mounted"])
            log_text = state_json.with_suffix(".log").read_text(encoding="utf-8")
            self.assertIn("DISC_INTENT_MISMATCH", log_text)

    def test_remount_ignores_errors_and_skips_ejected_or_foreign_claimed_drives(self):
        """Bug 2 safety invariants:
        - TimeoutExpired / OSError from `diskutil mount` is ignored cleanly (returns False).
        - After confirmed eject_disc(), the node is cleared and NOT remounted.
        - A node claimed by a foreign active rip is NEVER remounted.
        """
        with drive.slot_lock_scope():
            drive._record_auto_unmounted_node("/dev/disk5")
            with mock.patch.object(drive, "_is_node_claimed_by_foreign_rip", return_value=False), \
                 mock.patch.object(drive, "optical_mount_point", return_value=None), \
                 mock.patch.object(
                     drive.subprocess,
                     "run",
                     side_effect=subprocess.TimeoutExpired(cmd=["diskutil", "mount", "/dev/disk5"], timeout=10),
                 ):
                self.assertFalse(drive.remount_optical_volume())

        # Foreign-claimed node must NEVER be mounted
        with drive.slot_lock_scope():
            drive._record_auto_unmounted_node("/dev/disk5")
            with mock.patch.object(drive, "_is_node_claimed_by_foreign_rip", return_value=True), \
                 mock.patch.object(drive.subprocess, "run") as mock_run:
                self.assertFalse(drive.remount_optical_volume())
                mock_run.assert_not_called()

        # Cleared after eject -> no remount attempt
        with drive.slot_lock_scope():
            drive._record_auto_unmounted_node("/dev/disk5")
            drive._clear_auto_unmounted_node("/dev/disk5")
            with mock.patch.object(drive.subprocess, "run") as mock_run:
                self.assertFalse(drive.remount_optical_volume())
                mock_run.assert_not_called()


    def test_3drive_serial_aware_active_makemkv_and_lock_do_not_deadlock_renumbered_slot(self):
        """Regression (2026-12-03 21:54-22:11 PST live Pacific deadlock):
        MO8Q4283637 (sleeper1) is actively running `makemkvcon mkv disc:2` from an earlier
        enumeration (holding pid-claim with serial=MO8Q4283637 AND disc-2.lock), then
        `--noscan info list` enumerates DRV:0=MOEQ41G4438, DRV:1=MO8Q4283637, DRV:2=MOBP8JD4640.
        MOBP8JD4640 (/dev/disk5) MUST resolve disc:2 AND acquire disc_slot_lock WITHOUT refusing!
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claim_dir = root / ".cache" / "burndvd" / "drive-claims"
            lock_dir = root / ".cache" / "burndvd" / "locks"
            lock_dir.mkdir(parents=True, exist_ok=True)
            sleeper1 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            # Hold an external OS flock on disc-2.lock belonging to MO8Q4283637
            lock_holder = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    (
                        "import fcntl, sys, time; "
                        "fh = open(sys.argv[1], 'w'); "
                        "fcntl.flock(fh.fileno(), fcntl.LOCK_EX); "
                        "fh.write(sys.argv[2] + chr(10)); fh.flush(); "
                        "print('LOCKED', flush=True); time.sleep(30)"
                    ),
                    str(lock_dir / "disc-2.lock"),
                    f"pid={sleeper1.pid} slot=disc:2 dev=/dev/disk6 serial=MO8Q4283637",
                ],
                stdout=subprocess.PIPE,
                text=True,
            )
            try:
                assert lock_holder.stdout is not None and lock_holder.stdout.readline().strip() == "LOCKED"
                _plant_foreign_claim(
                    claim_dir,
                    pid=sleeper1.pid,
                    disc=2,
                    dev="/dev/disk6",
                    serial="MO8Q4283637",
                    volume="PACIFIC_DISC2",
                    state=str(root / "pacific-disc2.state.json"),
                )
                mkv_pid = 77106
                proc_lines = [
                    (sleeper1.pid, f"python3 ripqueue.py --state {root / 'pacific-disc2.state.json'} --device disc:2"),
                    (mkv_pid, "/Applications/MakeMKV.app/Contents/MacOS/makemkvcon -r --noscan mkv disc:2 0 /tmp/st"),
                ]
                parent_of = {mkv_pid: sleeper1.pid, sleeper1.pid: 1}
                cmd_of = {p: c for p, c in proc_lines}

                def fake_run(cmd, **kw):
                    if cmd and cmd[0] == "ps":
                        return SimpleNamespace(returncode=0, stdout="", stderr="")
                    if "--noscan" in cmd and "info" in cmd and "list" in cmd:
                        return SimpleNamespace(returncode=0, stdout=THREE_DRIVE_NOSCAN_DRV, stderr="")
                    raise AssertionError(f"full info list should not run when --noscan matches serial: {cmd}")

                args = SimpleNamespace(
                    device="disc:2",
                    drive_device="/dev/disk5",
                    drive_serial="MOBP8JD4640",
                    usb_serial="0025084C01A9",
                    expected_volume="PACIFIC_DISC1",
                    state=str(root / "pacific-disc1.state.json"),
                    makemkvcon="/fake/makemkvcon",
                )
                env = {
                    "HOME": str(root),
                    "BURNDVD_LOCK_DIR": str(lock_dir),
                    "BURNDVD_CLAIM_DIR": str(claim_dir),
                }
                with mock.patch.dict(os.environ, env, clear=False),                      mock.patch.object(drive.subprocess, "run", side_effect=fake_run),                      mock.patch.object(drive, "_active_process_lines", return_value=proc_lines),                      mock.patch.object(drive, "_active_process_tree", return_value=(parent_of, cmd_of)):
                    with drive.slot_lock_scope():
                        resolved = drive.resolve_makemkv_device(args, force_refresh=True)
                        self.assertEqual(str(resolved), "disc:2")
                        self.assertEqual(resolved.serial, "MOBP8JD4640")
                        with drive.disc_slot_lock(resolved, target=args, lock_dir=lock_dir):
                            # Physical serial + dev locks for MOBP8JD4640 must be held cleanly!
                            self.assertTrue((lock_dir / "serial-MOBP8JD4640.lock").exists())
                            self.assertTrue((lock_dir / "dev-disk5.lock").exists())
            finally:
                for p in (sleeper1, lock_holder):
                    p.terminate()
                    p.wait(timeout=5)

    def test_foreign_makemkv_on_slot_with_unknown_or_same_serial_still_fails_closed(self):
        """Safety invariant: a foreign makemkvcon on disc:2 with an UNKNOWN parent claim
        OR the SAME optical serial (MOBP8JD4640) MUST still fail closed with DriveSlotConflictError!"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claim_dir = root / ".cache" / "burndvd" / "drive-claims"
            lock_dir = root / ".cache" / "burndvd" / "locks"
            sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            try:
                args = SimpleNamespace(
                    device="disc:2",
                    drive_device="/dev/disk5",
                    drive_serial="MOBP8JD4640",
                    expected_volume="PACIFIC_DISC1",
                    state=str(root / "pacific-disc1.state.json"),
                    makemkvcon="/fake/makemkvcon",
                )
                env = {
                    "HOME": str(root),
                    "BURNDVD_LOCK_DIR": str(lock_dir),
                    "BURNDVD_CLAIM_DIR": str(claim_dir),
                }
                # Case 1: Foreign claim on disc:2 for MO8Q4283637, but orphan makemkvcon on disc:2
                # has UNKNOWN parent claim -> MUST FAIL CLOSED!
                _plant_foreign_claim(
                    claim_dir,
                    pid=sleeper.pid,
                    disc=2,
                    dev="/dev/disk6",
                    serial="MO8Q4283637",
                    volume="PACIFIC_DISC2",
                    state=str(root / "pacific-disc2.state.json"),
                )
                orphan_pid = 88881
                orphan_procs = [
                    (orphan_pid, "/Applications/MakeMKV.app/Contents/MacOS/makemkvcon -r --noscan mkv disc:2 0 /tmp/st"),
                ]
                with mock.patch.dict(os.environ, env, clear=False),                      mock.patch.object(
                         drive.subprocess,
                         "run",
                         return_value=SimpleNamespace(returncode=0, stdout=THREE_DRIVE_NOSCAN_DRV, stderr=""),
                     ),                      mock.patch.object(drive, "_active_process_lines", return_value=orphan_procs),                      mock.patch.object(drive, "_active_process_tree", return_value=({orphan_pid: 1}, {orphan_pid: orphan_procs[0][1]})):
                    with self.assertRaises(drive.DriveSlotConflictError):
                        drive.resolve_makemkv_device(args, force_refresh=True)

                # Case 2: Foreign makemkvcon on disc:2 belongs to SAME serial MOBP8JD4640 -> MUST FAIL CLOSED!
                (claim_dir / f"pid-{sleeper.pid}.claim" / "serial").write_text("MOBP8JD4640\n", encoding="utf-8")
                same_procs = [
                    (sleeper.pid, f"python3 ripqueue.py --state {root / 'other.state.json'} --device disc:2"),
                    (88882, "/Applications/MakeMKV.app/Contents/MacOS/makemkvcon -r --noscan mkv disc:2 0 /tmp/st"),
                ]
                with mock.patch.dict(os.environ, env, clear=False),                      mock.patch.object(
                         drive.subprocess,
                         "run",
                         return_value=SimpleNamespace(returncode=0, stdout=THREE_DRIVE_NOSCAN_DRV, stderr=""),
                     ),                      mock.patch.object(drive, "_active_process_lines", return_value=same_procs),                      mock.patch.object(drive, "_active_process_tree", return_value=({88882: sleeper.pid, sleeper.pid: 1}, {p: c for p, c in same_procs})):
                    with self.assertRaises(drive.DriveSlotConflictError):
                        drive.resolve_makemkv_device(args, force_refresh=True)
            finally:
                sleeper.terminate()
                sleeper.wait(timeout=5)

    def test_known_optical_serial_resolves_fast_via_noscan_without_calling_full_info_list(self):
        """When immutable optical serial is known, resolve_makemkv_device MUST query fast
        `--noscan info list` FIRST and NEVER stall on full `info list`."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            seen_cmds: list[list[str]] = []

            def fake_run(cmd, **kw):
                seen_cmds.append(list(cmd))
                if "--noscan" in cmd:
                    return SimpleNamespace(returncode=0, stdout=THREE_DRIVE_NOSCAN_DRV, stderr="")
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=45)

            args = SimpleNamespace(
                device="disc:0",
                drive_device="/dev/disk5",
                drive_serial="MOBP8JD4640",
                expected_volume="PACIFIC_DISC1",
                state=str(root / "p1.state.json"),
                makemkvcon="/fake/makemkvcon",
            )
            env = {
                "HOME": str(root),
                "BURNDVD_LOCK_DIR": str(root / "locks"),
                "BURNDVD_CLAIM_DIR": str(root / "claims"),
            }
            with mock.patch.dict(os.environ, env, clear=False),                  mock.patch.object(drive.subprocess, "run", side_effect=fake_run):
                resolved = drive.resolve_makemkv_device(args, force_refresh=True)
            self.assertEqual(str(resolved), "disc:2")
            self.assertEqual(resolved.serial, "MOBP8JD4640")
            self.assertEqual(seen_cmds, [["/fake/makemkvcon", "-r", "--noscan", "info", "list"]])

if __name__ == "__main__":
    unittest.main()
