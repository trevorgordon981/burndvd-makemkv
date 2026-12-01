"""Adversarial 3-drive / N-drive slot, serial, claim, and fail-closed tests for burndvd."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from burndvd import drive
from burndvd.cli import ripqueue


SHUFFLED_3DRIVE_DRV = "\n".join(
    [
        'DRV:0,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MO8Q4283637","TOP_GUN_MAVERICK","/dev/rdisk6"',
        'DRV:1,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOBP8JD4640","DUNE_PART_TWO","/dev/rdisk7"',
        'DRV:2,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOEQ41G4438","DOCTOR_STRANGE","/dev/rdisk5"',
        'DRV:3,256,999,0,"","",""',
    ]
)

SHUFFLED_3DRIVE_NOSCAN_DRV = "\n".join(
    [
        'DRV:0,0,999,0,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MO8Q4283637","",""',
        'DRV:1,0,999,0,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOBP8JD4640","",""',
        'DRV:2,0,999,0,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOEQ41G4438","",""',
        'DRV:3,256,999,0,"","",""',
    ]
)


class TestSlotIdentity3DriveAndFailClosed(unittest.TestCase):
    def setUp(self):
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                drive.DRUTIL_DRIVE_ENV: "",
                drive.DRIVE_DEVICE_ENV: "",
                drive.DRIVE_SERIAL_ENV: "",
                drive.DRIVE_USB_SERIAL_ENV: "",
            },
            clear=False,
        )
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()

    def test_usb_bridge_serial_does_not_fail_verification_when_node_and_volume_match(self):
        """Passing Verbatim USB bridge serial 002603490860 (either in BURNDVD_USB_SERIAL or
        legacy BURNDVD_DRIVE_SERIAL) must NEVER falsely mark MOEQ41G4438 unverified when
        device_node (/dev/disk5) and expected_volume (DOCTOR_STRANGE) match DRV:2."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            id_map = root / ".cache" / "burndvd" / "drive-identity-map.json"
            args_legacy = SimpleNamespace(
                device="disc:0",
                drive_device="/dev/disk5",
                drive_serial="002603490860",
                expected_volume="DOCTOR_STRANGE",
                makemkvcon="/fake/makemkvcon",
            )
            with mock.patch.dict(
                os.environ,
                {"HOME": str(root), drive.IDENTITY_MAP_ENV: str(id_map)},
                clear=False,
            ), mock.patch.object(
                drive.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=0, stdout=SHUFFLED_3DRIVE_DRV, stderr=""),
            ):
                resolved = drive.resolve_makemkv_device(args_legacy)
            self.assertEqual(str(resolved), "disc:2")
            self.assertTrue(resolved.verified)
            self.assertEqual(resolved.serial, "MOEQ41G4438")
            self.assertEqual(resolved.device_node, "/dev/disk5")
            # Shared 0600 identity map must record optical_serial <-> usb_serial <-> bsd_name
            self.assertTrue(id_map.is_file())
            self.assertEqual(stat.S_IMODE(id_map.stat().st_mode), 0o600)
            entries = json.loads(id_map.read_text(encoding="utf-8"))["entries"]
            by_opt = {e["optical_serial"]: e for e in entries}
            self.assertEqual(by_opt["MOEQ41G4438"]["usb_serial"], "002603490860")
            self.assertEqual(by_opt["MOEQ41G4438"]["bsd_name"], "disk5")

    def test_3drive_shuffled_noscan_fallback_resolves_all_drives_while_drive1_rips(self):
        """When full `info list` times out because Drive 1 (disc:2, MOEQ41G4438) is actively
        ripping, `--noscan info list` + drive-identity-map.json resolves Drive 2 -> disc:0
        and Drive 3 -> disc:1 with zero cross-targeting."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            id_map = root / ".cache" / "burndvd" / "drive-identity-map.json"
            claim_dir = root / ".cache" / "burndvd" / "drive-claims"
            drive.update_drive_identity_map(
                [
                    {"optical_serial": "MOEQ41G4438", "usb_serial": "002603490860", "bsd_name": "disk5", "makemkv_slot": "disc:2"},
                    {"optical_serial": "MO8Q4283637", "usb_serial": "00260349086C", "bsd_name": "disk6", "makemkv_slot": "disc:0"},
                    {"optical_serial": "MOBP8JD4640", "usb_serial": "002603490870", "bsd_name": "disk7", "makemkv_slot": "disc:1"},
                ],
                map_path=id_map,
            )
            sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"])
            try:
                c1 = claim_dir / f"pid-{sleeper.pid}.claim"
                c1.mkdir(parents=True)
                (c1 / "pid").write_text(f"{sleeper.pid}\n", encoding="utf-8")
                (c1 / "disc").write_text("2\n", encoding="utf-8")
                (c1 / "dev").write_text("/dev/disk5\n", encoding="utf-8")
                (c1 / "serial").write_text("MOEQ41G4438\n", encoding="utf-8")
                (c1 / "volume").write_text("DOCTOR_STRANGE\n", encoding="utf-8")

                def fake_run(cmd, *a, **kw):
                    if cmd == ["/fake/makemkvcon", "-r", "info", "list"]:
                        raise subprocess.TimeoutExpired(cmd, 45)
                    if cmd == ["/fake/makemkvcon", "-r", "--noscan", "info", "list"]:
                        return SimpleNamespace(returncode=0, stdout=SHUFFLED_3DRIVE_NOSCAN_DRV, stderr="")
                    return SimpleNamespace(returncode=0, stdout="", stderr="")

                args_d2 = SimpleNamespace(
                    device="disc:2",  # intentionally wrong/inverted initial hint!
                    drive_device="/dev/disk6",
                    usb_serial="00260349086C",
                    expected_volume="TOP_GUN_MAVERICK",
                    state=str(root / "topgun.json"),
                    makemkvcon="/fake/makemkvcon",
                )
                args_d3 = SimpleNamespace(
                    device="disc:2",  # intentionally wrong/inverted initial hint!
                    drive_device="/dev/disk7",
                    usb_serial="002603490870",
                    expected_volume="DUNE_PART_TWO",
                    state=str(root / "dune.json"),
                    makemkvcon="/fake/makemkvcon",
                )
                with mock.patch.dict(
                    os.environ,
                    {"HOME": str(root), drive.IDENTITY_MAP_ENV: str(id_map)},
                    clear=False,
                ), mock.patch.object(drive.subprocess, "run", side_effect=fake_run):
                    r2 = drive.resolve_makemkv_device(args_d2)
                    r3 = drive.resolve_makemkv_device(args_d3)
                self.assertEqual(str(r2), "disc:0")
                self.assertEqual(r2.serial, "MO8Q4283637")
                self.assertEqual(str(r3), "disc:1")
                self.assertEqual(r3.serial, "MOBP8JD4640")
            finally:
                sleeper.terminate()
                sleeper.wait(timeout=5)

    def test_fail_closed_when_expected_volume_contradicts_drv_row(self):
        """Even when only 1 drive is present or volume matches 0 rows, DRV: reporting a
        DIFFERENT volume than expected_volume MUST raise DriveSlotConflictError."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drv_out = 'DRV:0,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOEQ41G4438","DOCTOR_STRANGE","/dev/rdisk6"\n'
            args = SimpleNamespace(
                device="disc:0",
                drive_device="/dev/disk6",
                drive_serial="MOEQ41G4438",
                expected_volume="TOP_GUN_MAVERICK",
                makemkvcon="/fake/makemkvcon",
            )
            with mock.patch.dict(os.environ, {"HOME": str(root)}, clear=False),                  mock.patch.object(
                     drive.subprocess,
                     "run",
                     return_value=SimpleNamespace(returncode=0, stdout=drv_out, stderr=""),
                 ):
                with self.assertRaises(drive.DriveSlotConflictError):
                    drive.resolve_makemkv_device(args)

    def test_pid_drive_claim_lifecycle_and_self_retry_invariance(self):
        """pid_drive_claim() creates 0600 pid-<pid>.claim with resolved disc/dev/serial/volume/state,
        cleans it up on exit, prunes dead stale pid-*.claim entries, and NEVER self-conflicts
        when the same rip retries its own drive."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            claim_dir = root / ".cache" / "burndvd" / "drive-claims"
            state_path = str(root / "silence.state.json")
            resolved = drive.ResolvedMakemkvDevice(
                "disc:1", device_node="/dev/disk6", serial="MOEQ41G4438", verified=True
            )
            args = SimpleNamespace(
                device=resolved,
                drive_device="/dev/disk6",
                drive_serial="MOEQ41G4438",
                usb_serial="002603490860",
                expected_volume="SILENCE_OF_THE_LAMBS",
                state=state_path,
                makemkvcon="/fake/makemkvcon",
            )
            # Plant a stale dead pid-*.claim to verify automatic pruning
            stale = claim_dir / "pid-999999.claim"
            stale.mkdir(parents=True)
            (stale / "pid").write_text("999999\n", encoding="utf-8")
            (stale / "disc").write_text("1\n", encoding="utf-8")

            with mock.patch.dict(os.environ, {"HOME": str(root)}, clear=False):
                with drive.pid_drive_claim(resolved, target=args, claim_dir=claim_dir) as cpath:
                    self.assertTrue(cpath.is_dir())
                    self.assertEqual((cpath / "disc").read_text(encoding="utf-8").strip(), "1")
                    self.assertEqual((cpath / "dev").read_text(encoding="utf-8").strip(), "/dev/disk6")
                    self.assertEqual((cpath / "serial").read_text(encoding="utf-8").strip(), "MOEQ41G4438")
                    self.assertEqual((cpath / "volume").read_text(encoding="utf-8").strip(), "SILENCE_OF_THE_LAMBS")
                    self.assertEqual(stat.S_IMODE((cpath / "disc").stat().st_mode), 0o600)

                    # Self-retry check: active_busy_disc_claims must NOT flag own slot 1 as foreign!
                    with mock.patch.object(
                        drive,
                        "_active_process_lines",
                        return_value=[
                            (os.getpid(), f"python3 ripqueue.py --state {state_path} --device disc:1"),
                        ],
                    ), mock.patch.object(drive, "_active_makemkv_by_parent_pid", return_value={}):
                        busy = drive.active_busy_disc_claims(
                            exclude_device_node="/dev/disk6",
                            exclude_serial="MOEQ41G4438",
                            exclude_usb_serial="002603490860",
                            exclude_state=state_path,
                            exclude_pid=os.getpid(),
                            claim_dir=claim_dir,
                        )
                    self.assertNotIn(1, busy)
                    # Dead stale pid-999999.claim must have been pruned
                    self.assertFalse(stale.exists())

                # After context exit, pid-<pid>.claim must be removed cleanly
                self.assertFalse((claim_dir / f"pid-{os.getpid()}.claim").exists())


if __name__ == "__main__":
    unittest.main()
