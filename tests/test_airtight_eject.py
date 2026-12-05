"""Regression tests for airtight physical-serial auto-eject across BSD re-enumeration,
MakeMKV slot drift, busy mounts, and foreign-drive fail-closed safety."""

from __future__ import annotations

import io
import os
import plistlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from burndvd import drive


def _status_loaded(disk_node: str) -> str:
    return (
        " Vendor   Product           Rev\n"
        " HL-DT-ST BD-RE BU40N       1.03\n\n"
        f"           Type: BD-ROM               Name: {disk_node}\n"
        "       Sessions: 1                  Tracks: 1\n"
    )


def _status_empty() -> str:
    return (
        " Vendor   Product           Rev\n"
        " HL-DT-ST BD-RE BU40N       1.03\n\n"
        "           Type: No Media Inserted\n"
    )


def _ioreg_plist(entries: list[tuple[str, str]]) -> bytes:
    """Build a minimal macOS IORegistry plist mapping `(usb_serial, bsd_name)` pairs."""
    nodes = []
    for idx, (usb_ser, bsd_name) in enumerate(entries, 1):
        nodes.append(
            {
                "IOObjectClass": "IOUSBHostDevice",
                "USB Serial Number": usb_ser,
                "locationID": 0x01000000 * idx,
                "IORegistryEntryChildren": [
                    {
                        "IOObjectClass": "IOBDBlockStorageDriver",
                        "Device Characteristics": {
                            "Vendor Name": "HL-DT-ST",
                            "Product Name": "BD-RE BU40N",
                        },
                        "IORegistryEntryChildren": [
                            {
                                "IOObjectClass": "IOBDMedia",
                                "BSD Name": bsd_name,
                            }
                        ],
                    }
                ],
            }
        )
    return plistlib.dumps(nodes)


class TestAirtightEject(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.id_map = self.tmp_path / "drive-identity-map.json"
        self.claim_dir = self.tmp_path / "claims"
        self.claim_dir.mkdir()
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in (
                drive.DRUTIL_DRIVE_ENV,
                drive.DRIVE_DEVICE_ENV,
                drive.DRIVE_SERIAL_ENV,
                drive.DRIVE_USB_SERIAL_ENV,
                drive.DRIVE_CLAIM_ENV,
                drive.IDENTITY_MAP_ENV,
                "BURNDVD_CLAIM_DIR",
            )
        }
        clean_env[drive.IDENTITY_MAP_ENV] = str(self.id_map)
        clean_env["BURNDVD_CLAIM_DIR"] = str(self.claim_dir)
        self._env_patch = mock.patch.dict(os.environ, clean_env, clear=True)
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_bsd_reenumeration_disk6_to_disk7_resolves_live_node_by_serial_and_ejects(
        self,
    ):
        """Reproduces Spider-Man: Far From Home (`disk6 -> disk7`) while USB/optical serial stays constant."""
        calls: list[list[str]] = []
        ejected = {"drive3": False}
        ioreg_bytes = _ioreg_plist(
            [
                ("0025084C01A9", "disk5"),  # Warrior (drive 1)
                ("00260349086C", "disk7"),  # Far From Home re-enumerated disk6 -> disk7 (drive 3)
            ]
        )

        def _runner(cmd, *args, **kwargs):
            calls.append(list(cmd))
            if cmd[:2] == ["ioreg", "-r"]:
                return SimpleNamespace(returncode=0, stdout=ioreg_bytes, stderr=b"")
            if cmd == [drive.DRUTIL_BIN, "list"]:
                return SimpleNamespace(
                    returncode=0,
                    stdout=(
                        "   Vendor   Product           Rev   Bus       SupportLevel\n"
                        "1  HL-DT-ST BD-RE BU40N       1.03  USB       Unsupported\n"
                        "2  HL-DT-ST BD-RE BU40N       1.03  USB       Unsupported\n"
                        "3  HL-DT-ST BD-RE BU40N       1.03  USB       Unsupported\n"
                    ),
                    stderr="",
                )
            if cmd == [drive.DRUTIL_BIN, "status", "-drive", "1"]:
                return SimpleNamespace(returncode=0, stdout=_status_loaded("/dev/disk5"), stderr="")
            if cmd == [drive.DRUTIL_BIN, "status", "-drive", "2"]:
                return SimpleNamespace(returncode=0, stdout=_status_empty(), stderr="")
            if cmd == [drive.DRUTIL_BIN, "status", "-drive", "3"]:
                out = _status_empty() if ejected["drive3"] else _status_loaded("/dev/disk7")
                return SimpleNamespace(returncode=0, stdout=out, stderr="")
            if cmd == [drive.DRUTIL_BIN, "-drive", "3", "eject"]:
                ejected["drive3"] = True
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        args = SimpleNamespace(
            device="disc:2",
            expected_volume="SPIDER-MAN_FAR_FROM_HOME",
        )
        buf = io.StringIO()
        with mock.patch.dict(
            os.environ,
            {
                drive.DRUTIL_DRIVE_ENV: "3",
                drive.DRIVE_DEVICE_ENV: "/dev/disk6",  # stale pre-rip BSD node
                drive.DRIVE_SERIAL_ENV: "00260349086C",
            },
        ), mock.patch.object(drive.subprocess, "run", side_effect=_runner), mock.patch(
            "sys.stdout", buf
        ):
            ok = drive.eject_disc(args)

        self.assertTrue(ok)
        self.assertIn(drive.DISC_EJECTED_MARKER, buf.getvalue())
        self.assertIn([drive.DRUTIL_BIN, "-drive", "3", "eject"], calls)
        self.assertNotIn([drive.DRUTIL_BIN, "-drive", "1", "eject"], calls)
        # Identity map should now reflect live /dev/disk7
        entries = drive.load_drive_identity_map(self.id_map)
        self.assertTrue(
            any(e.get("usb_serial") == "00260349086C" and e.get("device_node") == "/dev/disk7" for e in entries)
        )

    def test_makemkv_slot_and_drutil_index_drift_still_ejects_exact_physical_serial(
        self,
    ):
        """When MakeMKV slot shifts (`disc:2` -> `disc:0`) and drutil index shifts, optical serial targets exact drive."""
        calls: list[list[str]] = []
        ejected = {"drive1": False}
        mkv_out = (
            'DRV:0,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MO8Q4283637","SPIDER-MAN_FAR_FROM_HOME","/dev/rdisk7"\n'
            'DRV:1,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOBP8JD4640","WARRIOR","/dev/rdisk5"\n'
        )

        def _runner(cmd, *args, **kwargs):
            calls.append(list(cmd))
            if cmd[:2] == ["ioreg", "-r"]:
                # Simulate empty ioreg so MakeMKV DRV: optical-serial lookup is exercised
                return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
            if cmd[1:] == ["-r", "info", "list"]:
                return SimpleNamespace(returncode=0, stdout=mkv_out, stderr="")
            if cmd == [drive.DRUTIL_BIN, "list"]:
                return SimpleNamespace(
                    returncode=0,
                    stdout=(
                        "1  HL-DT-ST BD-RE BU40N  1.03  USB  Unsupported\n"
                        "2  HL-DT-ST BD-RE BU40N  1.03  USB  Unsupported\n"
                    ),
                    stderr="",
                )
            if cmd == [drive.DRUTIL_BIN, "status", "-drive", "1"]:
                out = _status_empty() if ejected["drive1"] else _status_loaded("/dev/disk7")
                return SimpleNamespace(returncode=0, stdout=out, stderr="")
            if cmd == [drive.DRUTIL_BIN, "status", "-drive", "2"]:
                return SimpleNamespace(returncode=0, stdout=_status_loaded("/dev/disk5"), stderr="")
            if cmd == [drive.DRUTIL_BIN, "-drive", "1", "eject"]:
                ejected["drive1"] = True
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        # Caller originally launched with disc:2, drutil_drive=3, /dev/disk6,
        # and captured optical serial MO8Q4283637 during probe/rip.
        args = SimpleNamespace(
            device="disc:2",
            expected_volume="SPIDER-MAN_FAR_FROM_HOME",
            _resolved_drive_serial="MO8Q4283637",
        )
        with mock.patch.dict(
            os.environ,
            {
                drive.DRUTIL_DRIVE_ENV: "3",
                drive.DRIVE_DEVICE_ENV: "/dev/disk6",
            },
        ), mock.patch.object(drive.subprocess, "run", side_effect=_runner):
            ok = drive.eject_disc(args)

        self.assertTrue(ok)
        self.assertIn([drive.DRUTIL_BIN, "-drive", "1", "eject"], calls)
        self.assertNotIn([drive.DRUTIL_BIN, "-drive", "2", "eject"], calls)

    def test_busy_volume_unmount_force_and_retry_fallback_succeeds_with_verification(
        self,
    ):
        """First eject fails with Resource busy; unmountDisk force + retry succeeds and verifies media absent."""
        calls: list[list[str]] = []
        state = {"unmounted": False, "ejected": False}
        ioreg_bytes = _ioreg_plist([("00260349086C", "disk7")])

        def _runner(cmd, *args, **kwargs):
            calls.append(list(cmd))
            if cmd[:2] == ["ioreg", "-r"]:
                return SimpleNamespace(returncode=0, stdout=ioreg_bytes, stderr=b"")
            if cmd == [drive.DRUTIL_BIN, "status", "-drive", "2"]:
                out = _status_empty() if state["ejected"] else _status_loaded("/dev/disk7")
                return SimpleNamespace(returncode=0, stdout=out, stderr="")
            if cmd == [drive.DISKUTIL_BIN, "unmountDisk", "force", "/dev/disk7"]:
                state["unmounted"] = True
                return SimpleNamespace(returncode=0, stdout="Forced unmount", stderr="")
            if cmd == [drive.DRUTIL_BIN, "-drive", "2", "eject"]:
                if not state["unmounted"]:
                    return SimpleNamespace(returncode=1, stdout="", stderr="Resource busy")
                state["ejected"] = True
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if cmd == [drive.DRUTIL_BIN, "-drive", "2", "tray", "open"]:
                return SimpleNamespace(returncode=1, stdout="", stderr="Resource busy")
            if cmd == [drive.DRUTIL_BIN, "-drive", "2", "tray", "eject"]:
                return SimpleNamespace(returncode=1, stdout="", stderr="Resource busy")
            if cmd == [drive.DISKUTIL_BIN, "eject", "force", "/dev/disk7"]:
                return SimpleNamespace(returncode=1, stdout="", stderr="busy")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        args = SimpleNamespace(device="disc:1")
        buf = io.StringIO()
        with mock.patch.dict(
            os.environ,
            {
                drive.DRUTIL_DRIVE_ENV: "2",
                drive.DRIVE_DEVICE_ENV: "/dev/disk7",
                drive.DRIVE_SERIAL_ENV: "00260349086C",
            },
        ), mock.patch.object(drive.subprocess, "run", side_effect=_runner), mock.patch.object(
            drive.time, "sleep"
        ), mock.patch("sys.stdout", buf):
            ok = drive.eject_disc(args)

        self.assertTrue(ok)
        self.assertIn([drive.DISKUTIL_BIN, "unmountDisk", "force", "/dev/disk7"], calls)
        self.assertGreaterEqual(calls.count([drive.DRUTIL_BIN, "-drive", "2", "eject"]), 2)
        self.assertIn(drive.DISC_EJECTED_MARKER, buf.getvalue())
        self.assertNotIn(drive.DISC_EJECT_FAILED_MARKER, buf.getvalue())

    def test_foreign_physical_serial_refuses_eject_fail_closed(self):
        """Never eject a drive whose live physical serial belongs to a different drive."""
        calls: list[list[str]] = []
        # /dev/disk6 now belongs to a DIFFERENT physical drive (FOREIGN_USB)
        ioreg_bytes = _ioreg_plist([("009999999999", "disk6")])

        def _runner(cmd, *args, **kwargs):
            calls.append(list(cmd))
            if cmd[:2] == ["ioreg", "-r"]:
                return SimpleNamespace(returncode=0, stdout=ioreg_bytes, stderr=b"")
            if cmd == [drive.DRUTIL_BIN, "list"]:
                return SimpleNamespace(
                    returncode=0,
                    stdout="1  HL-DT-ST BD-RE BU40N  1.03  USB  Unsupported\n",
                    stderr="",
                )
            if cmd == [drive.DRUTIL_BIN, "status", "-drive", "1"]:
                return SimpleNamespace(returncode=0, stdout=_status_loaded("/dev/disk6"), stderr="")
            if cmd[1:] == ["-r", "info", "list"]:
                return SimpleNamespace(
                    returncode=0,
                    stdout='DRV:0,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 FOREIGN999","OTHER_DISC","/dev/rdisk6"\n',
                    stderr="",
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        args = SimpleNamespace(device="disc:0")
        buf = io.StringIO()
        with mock.patch.dict(
            os.environ,
            {
                drive.DRUTIL_DRIVE_ENV: "1",
                drive.DRIVE_DEVICE_ENV: "/dev/disk6",
                drive.DRIVE_SERIAL_ENV: "00260349086C",
            },
        ), mock.patch.object(drive.subprocess, "run", side_effect=_runner), mock.patch(
            "sys.stdout", buf
        ):
            ok = drive.eject_disc(args)

        self.assertFalse(ok)
        self.assertIn("Refusing eject", buf.getvalue())
        self.assertEqual(
            [c for c in calls if any(tok in c for tok in ("eject", "open", "unmountDisk"))],
            [],
        )


    def test_auto_unmounted_disc_omitting_drutil_name_still_ejects_when_ioreg_serial_matches(
        self,
    ):
        """Regression: an auto-unmounted disc whose `drutil status` omits `Name: /dev/diskN`
        must still eject when `ioreg` physical serial matches `exp_drive`/`exp_node`."""
        calls: list[list[str]] = []
        ejected = {"drive2": False}
        ioreg_bytes = _ioreg_plist(
            [
                ("0025084C01A9", "disk4"),
                ("00260349086C", "disk5"),
            ]
        )
        status_loaded_no_name = (
            " Vendor   Product           Rev\n"
            " HL-DT-ST BD-RE BU40N       1.03\n\n"
            "           Type: BD-ROM\n"
            "       Sessions: 1                  Tracks: 1\n"
        )

        def _runner(cmd, *args, **kwargs):
            calls.append(list(cmd))
            if cmd[:2] == ["ioreg", "-r"]:
                return SimpleNamespace(returncode=0, stdout=ioreg_bytes, stderr=b"")
            if cmd == [drive.DRUTIL_BIN, "list"]:
                return SimpleNamespace(
                    returncode=0,
                    stdout=(
                        "   Vendor   Product           Rev   Bus       SupportLevel\n"
                        "1  HL-DT-ST BD-RE BU40N       1.03  USB       Unsupported\n"
                        "2  HL-DT-ST BD-RE BU40N       1.03  USB       Unsupported\n"
                    ),
                    stderr="",
                )
            if cmd == [drive.DRUTIL_BIN, "status", "-drive", "1"]:
                return SimpleNamespace(returncode=0, stdout=_status_loaded("/dev/disk4"), stderr="")
            if cmd == [drive.DRUTIL_BIN, "status", "-drive", "2"]:
                out = _status_empty() if ejected["drive2"] else status_loaded_no_name
                return SimpleNamespace(returncode=0, stdout=out, stderr="")
            if cmd == [drive.DRUTIL_BIN, "-drive", "2", "eject"]:
                ejected["drive2"] = True
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        args = SimpleNamespace(device="disc:1")
        buf = io.StringIO()
        with mock.patch.dict(
            os.environ,
            {
                drive.DRUTIL_DRIVE_ENV: "2",
                drive.DRIVE_DEVICE_ENV: "/dev/disk5",
                drive.DRIVE_USB_SERIAL_ENV: "00260349086C",
            },
        ), mock.patch.object(drive.subprocess, "run", side_effect=_runner), mock.patch(
            "sys.stdout", buf
        ):
            ok = drive.eject_disc(args)

        self.assertTrue(ok)
        self.assertIn([drive.DRUTIL_BIN, "-drive", "2", "eject"], calls)
        self.assertIn(drive.DISC_EJECTED_MARKER, buf.getvalue())
        self.assertNotIn("Refusing eject", buf.getvalue())

    def test_auto_unmounted_disc_omitting_drutil_name_refuses_eject_on_foreign_serial(
        self,
    ):
        """Fail-closed: when `drutil status` omits `Name:` AND `ioreg` shows only a foreign serial, refuse eject."""
        calls: list[list[str]] = []
        ioreg_bytes = _ioreg_plist([("009999999999", "disk5")])
        status_loaded_no_name = (
            " Vendor   Product           Rev\n"
            " HL-DT-ST BD-RE BU40N       1.03\n\n"
            "           Type: BD-ROM\n"
        )

        def _runner(cmd, *args, **kwargs):
            calls.append(list(cmd))
            if cmd[:2] == ["ioreg", "-r"]:
                return SimpleNamespace(returncode=0, stdout=ioreg_bytes, stderr=b"")
            if cmd == [drive.DRUTIL_BIN, "list"]:
                return SimpleNamespace(
                    returncode=0,
                    stdout="1  HL-DT-ST BD-RE BU40N  1.03  USB  Unsupported\n",
                    stderr="",
                )
            if cmd == [drive.DRUTIL_BIN, "status", "-drive", "1"]:
                return SimpleNamespace(returncode=0, stdout=status_loaded_no_name, stderr="")
            if cmd[1:] == ["-r", "info", "list"]:
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        args = SimpleNamespace(device="disc:0")
        buf = io.StringIO()
        with mock.patch.dict(
            os.environ,
            {
                drive.DRUTIL_DRIVE_ENV: "1",
                drive.DRIVE_DEVICE_ENV: "/dev/disk5",
                drive.DRIVE_USB_SERIAL_ENV: "00260349086C",
            },
        ), mock.patch.object(drive.subprocess, "run", side_effect=_runner), mock.patch(
            "sys.stdout", buf
        ):
            ok = drive.eject_disc(args)

        self.assertFalse(ok)
        self.assertIn("Refusing eject", buf.getvalue())
        self.assertEqual(
            [c for c in calls if any(tok in c for tok in ("eject", "open", "unmountDisk"))],
            [],
        )


if __name__ == "__main__":
    unittest.main()
