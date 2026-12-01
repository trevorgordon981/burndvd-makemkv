"""Adversarial 3-drive / N-drive slot & identity tests for auto-ripper.

Covers all 4 root causes:
1. USB bridge serials (002603490860 / 00260349086C / 002603490870) vs internal optical
   BU40N serials (MOEQ41G4438 / MO8Q4283637 / MOBP8JD4640) + shared 0600 drive-identity-map.json.
2. Shuffled/inverted 3-drive topology (drutil 1/2/3 <-> /dev/disk5/6/7 <-> MakeMKV DRV:2/0/1):
   launching Drive 1, then fresh short-lived DriveMonitor() (simulating auto_ripper.py)
   launching Drive 2 and Drive 3 while Drive 1 is actively ripping — ZERO cross-targeting!
3. Active-rip matching via drive-claims/ and live makemkv_device (never trusting stale --device).
4. Fail-closed 409/503 when target slot collides with busy claim/lock or contradicts DRV: volume/disk.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from drive_monitor import DriveMonitor, RipperError, parse_makemkv_drv_rows


THREE_DRIVE_SPUSB = """USB:
  USB 3.1 Bus:
    Verbatim BD RW:
      Location ID: 0x01100000
      Manufacturer: Verbatim
      Serial Number: 002603490860
      Link Speed: 5 Gb/s
      USB Vendor ID: 0x18a5
      USB Product ID: 0x0427
  USB 3.1 Bus:
    Verbatim BD RW:
      Location ID: 0x02100000
      Manufacturer: Verbatim
      Serial Number: 00260349086C
      Link Speed: 5 Gb/s
      USB Vendor ID: 0x18a5
      USB Product ID: 0x0427
  USB 3.1 Bus:
    Verbatim BD RW:
      Location ID: 0x03100000
      Manufacturer: Verbatim
      Serial Number: 002603490870
      Link Speed: 5 Gb/s
      USB Vendor ID: 0x18a5
      USB Product ID: 0x0427
"""

THREE_DRIVE_IOREG = """+-o Verbatim BD RW@01100000  <class IOUSBHostDevice>
  |   "locationID" = 17825792
  |   "USB Product Name" = "Verbatim BD RW"
  |   "Device Speed" = 3
  |   "USB Serial Number" = "002603490860"
  | +-o IOMedia
  |     "BSD Name" = "disk5"
+-o Verbatim BD RW@02100000  <class IOUSBHostDevice>
  |   "locationID" = 34603008
  |   "USB Product Name" = "Verbatim BD RW"
  |   "Device Speed" = 3
  |   "USB Serial Number" = "00260349086C"
  | +-o IOMedia
  |     "BSD Name" = "disk6"
+-o Verbatim BD RW@03100000  <class IOUSBHostDevice>
  |   "locationID" = 51380224
  |   "USB Product Name" = "Verbatim BD RW"
  |   "Device Speed" = 3
  |   "USB Serial Number" = "002603490870"
  | +-o IOMedia
  |     "BSD Name" = "disk7"
"""

THREE_DRIVE_DRUTIL_LIST = (
    "   Vendor   Product           Rev   Bus       SupportLevel\n"
    "1  HL-DT-ST BD-RE BU40N       1.03  USB       Unsupported\n"
    "2  HL-DT-ST BD-RE BU40N       1.03  USB       Unsupported\n"
    "3  HL-DT-ST BD-RE BU40N       1.03  USB       Unsupported\n"
)

THREE_DRIVE_DISKUTIL_PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict><key>AllDisksAndPartitions</key><array>
  <dict><key>DeviceIdentifier</key><string>disk5</string><key>VolumeName</key><string>DOCTOR_STRANGE</string><key>Size</key><integer>58090000000</integer></dict>
  <dict><key>DeviceIdentifier</key><string>disk6</string><key>VolumeName</key><string>TOP_GUN_MAVERICK</string><key>Size</key><integer>66000000000</integer></dict>
  <dict><key>DeviceIdentifier</key><string>disk7</string><key>VolumeName</key><string>DUNE_PART_TWO</string><key>Size</key><integer>82000000000</integer></dict>
</array></dict></plist>"""

# Shuffled/inverted MakeMKV DRV topology:
# drutil 1 = disk5 (USB 002603490860, optical MOEQ41G4438, DOCTOR_STRANGE)   -> DRV:2 (disc:2)
# drutil 2 = disk6 (USB 00260349086C, optical MO8Q4283637, TOP_GUN_MAVERICK) -> DRV:0 (disc:0)
# drutil 3 = disk7 (USB 002603490870, optical MOBP8JD4640, DUNE_PART_TWO)    -> DRV:1 (disc:1)
SHUFFLED_FULL_DRV = (
    'DRV:0,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MO8Q4283637","TOP_GUN_MAVERICK","/dev/rdisk6"\n'
    'DRV:1,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOBP8JD4640","DUNE_PART_TWO","/dev/rdisk7"\n'
    'DRV:2,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOEQ41G4438","DOCTOR_STRANGE","/dev/rdisk5"\n'
    'DRV:3,256,999,0,"","",""\n'
)

SHUFFLED_NOSCAN_DRV = (
    'DRV:0,0,999,0,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MO8Q4283637","",""\n'
    'DRV:1,0,999,0,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOBP8JD4640","",""\n'
    'DRV:2,0,999,0,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOEQ41G4438","",""\n'
    'DRV:3,256,999,0,"","",""\n'
)


def _make_3drive_runner(ps_state: dict[str, str], *, drv_override: dict[str, str] | None = None):
    def runner(cmd: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
        joined = " ".join(cmd)
        if "system_profiler" in joined:
            return 0, THREE_DRIVE_SPUSB, ""
        if "ioreg" in joined:
            return 0, THREE_DRIVE_IOREG, ""
        if "drutil" in joined and "list" in joined:
            return 0, THREE_DRIVE_DRUTIL_LIST, ""
        if "drutil" in joined and "-drive 1" in joined:
            return 0, "Type: BD-ROM  Name: /dev/disk5\n", ""
        if "drutil" in joined and "-drive 2" in joined:
            return 0, "Type: BD-ROM  Name: /dev/disk6\n", ""
        if "drutil" in joined and "-drive 3" in joined:
            return 0, "Type: BD-ROM  Name: /dev/disk7\n", ""
        if "diskutil" in joined:
            return 0, THREE_DRIVE_DISKUTIL_PLIST, ""
        if "makemkvcon" in joined:
            if drv_override is not None:
                if "--noscan" in cmd and "noscan" in drv_override:
                    return 0, drv_override["noscan"], ""
                if "full" in drv_override:
                    return 0, drv_override["full"], ""
            if "--noscan" in cmd:
                return 0, SHUFFLED_NOSCAN_DRV, ""
            return 0, SHUFFLED_FULL_DRV, ""
        if cmd[0].endswith("ps"):
            return 0, ps_state.get("ps", ""), ""
        return 0, "", ""

    return runner


def test_3drive_shuffled_topology_fresh_autoripper_launches_all_3_without_cross_targeting(tmp_path: Path):
    """Simulate 3-drive shuffled topology (drutil 1/2/3 <-> disk5/6/7 <-> DRV:2/0/1):
    1. Launch Drive 1 (DOCTOR_STRANGE -> disc:2, optical MOEQ41G4438, USB 002603490860).
    2. While Drive 1 is actively ripping (live ps + pid claim on disc:2), a FRESH short-lived
       DriveMonitor() (simulating launchd auto_ripper.py!) launches Drive 2 (TOP_GUN_MAVERICK)
       and Drive 3 (DUNE_PART_TWO).
    3. Verify exact physical slot binding (disc:2, disc:0, disc:1), exact optical serials in
       BURNDVD_DRIVE_SERIAL, USB bridge serials in BURNDVD_USB_SERIAL, and 0600 identity map!
    """
    logs_dir = tmp_path / "logs"
    cache_dir = tmp_path / "cache"
    nas_root = tmp_path / "nas"
    logs_dir.mkdir()
    cache_dir.mkdir()
    (nas_root / "Movies 4K").mkdir(parents=True)

    ps_state = {"ps": ""}
    runner = _make_3drive_runner(ps_state)
    launched: list[tuple[list[str], dict[str, Any]]] = []
    pid_seq = [41001, 41002, 41003]

    def fake_popen(cmd, **kwargs):
        pid = pid_seq.pop(0)
        launched.append((list(cmd), dict(kwargs["env"])))

        class P:
            pass

        p = P()
        p.pid = pid
        return p

    # Step 1: Launch Drive 1 (DOCTOR_STRANGE) from first DriveMonitor instance
    mon1 = DriveMonitor(
        logs_dir=logs_dir,
        cache_dir=cache_dir,
        nas_root=nas_root,
        owner_user="testuser",
        cmd_runner=runner,
        popen_factory=fake_popen,
    )
    res1 = mon1.start_rip(
        drive_num=1,
        title="Doctor Strange (2016)",
        media_type="movie",
        expected_volume="DOCTOR_STRANGE",
        target_root=str(nas_root / "Movies 4K"),
        disc_format="4K",
    )
    assert res1["device"] == "disc:2"
    cmd1, env1 = launched[0]
    assert "--device" in cmd1 and cmd1[cmd1.index("--device") + 1] == "disc:2"
    assert env1["BURNDVD_DRIVE_DEVICE"] == "/dev/disk5"
    assert env1["BURNDVD_DRIVE_SERIAL"] == "MOEQ41G4438"
    assert env1["BURNDVD_USB_SERIAL"] == "002603490860"

    # Verify persistent 0600 drive-identity-map.json was written with all 3 drives
    id_map_path = cache_dir / "drive-identity-map.json"
    assert id_map_path.is_file()
    assert stat.S_IMODE(id_map_path.stat().st_mode) == 0o600
    entries = json.loads(id_map_path.read_text(encoding="utf-8"))["entries"]
    by_opt = {e["optical_serial"]: e for e in entries}
    assert by_opt["MOEQ41G4438"]["usb_serial"] == "002603490860"
    assert by_opt["MO8Q4283637"]["usb_serial"] == "00260349086C"
    assert by_opt["MOBP8JD4640"]["usb_serial"] == "002603490870"

    # Simulate Drive 1 actively ripping on disc:2 (with a stale CLI --device disc:0 hint to test
    # that live makemkvcon + drive-claims override stale CLI --device!)
    claim1 = cache_dir / "drive-claims" / "pid-41001.claim"
    claim1.mkdir(parents=True)
    (claim1 / "pid").write_text("41001\n", encoding="utf-8")
    (claim1 / "disc").write_text("2\n", encoding="utf-8")
    (claim1 / "dev").write_text("/dev/disk5\n", encoding="utf-8")
    (claim1 / "serial").write_text("MOEQ41G4438\n", encoding="utf-8")
    (claim1 / "usb_serial").write_text("002603490860\n", encoding="utf-8")
    (claim1 / "volume").write_text("DOCTOR_STRANGE\n", encoding="utf-8")
    (claim1 / "state").write_text(res1["state"], encoding="utf-8")

    ps_state["ps"] = (
        f"501 testuser 41001 1 00:05:00 python3 ripqueue.py --state {res1['state']} --device disc:0 --expected-volume DOCTOR_STRANGE\n"
        f"501 testuser 41099 41001 00:04:50 /Applications/MakeMKV.app/Contents/MacOS/makemkvcon -r --noscan mkv disc:2 0 /tmp/st-41001\n"
    )

    # Step 2: Fresh short-lived DriveMonitor() (simulating auto_ripper.py) launches Drive 2
    mon2 = DriveMonitor(
        logs_dir=logs_dir,
        cache_dir=cache_dir,
        nas_root=nas_root,
        owner_user="testuser",
        cmd_runner=runner,
        popen_factory=fake_popen,
    )
    res2 = mon2.start_rip(
        drive_num=2,
        title="Top Gun: Maverick (2022)",
        media_type="movie",
        expected_volume="TOP_GUN_MAVERICK",
        target_root=str(nas_root / "Movies 4K"),
        disc_format="4K",
    )
    assert res2["device"] == "disc:0"
    cmd2, env2 = launched[1]
    assert cmd2[cmd2.index("--device") + 1] == "disc:0"
    assert env2["BURNDVD_DRIVE_DEVICE"] == "/dev/disk6"
    assert env2["BURNDVD_DRIVE_SERIAL"] == "MO8Q4283637"
    assert env2["BURNDVD_USB_SERIAL"] == "00260349086C"

    # Simulate Drive 1 + Drive 2 both ripping; fresh DriveMonitor launches Drive 3
    claim2 = cache_dir / "drive-claims" / "pid-41002.claim"
    claim2.mkdir(parents=True)
    (claim2 / "pid").write_text("41002\n", encoding="utf-8")
    (claim2 / "disc").write_text("0\n", encoding="utf-8")
    (claim2 / "dev").write_text("/dev/disk6\n", encoding="utf-8")
    (claim2 / "serial").write_text("MO8Q4283637\n", encoding="utf-8")
    (claim2 / "volume").write_text("TOP_GUN_MAVERICK\n", encoding="utf-8")
    (claim2 / "state").write_text(res2["state"], encoding="utf-8")

    ps_state["ps"] += (
        f"501 testuser 41002 1 00:02:00 python3 ripqueue.py --state {res2['state']} --device disc:0 --expected-volume TOP_GUN_MAVERICK\n"
        f"501 testuser 41199 41002 00:01:55 /Applications/MakeMKV.app/Contents/MacOS/makemkvcon -r --noscan mkv disc:0 0 /tmp/st-41002\n"
    )

    mon3 = DriveMonitor(
        logs_dir=logs_dir,
        cache_dir=cache_dir,
        nas_root=nas_root,
        owner_user="testuser",
        cmd_runner=runner,
        popen_factory=fake_popen,
    )
    res3 = mon3.start_rip(
        drive_num=3,
        title="Dune: Part Two (2024)",
        media_type="movie",
        expected_volume="DUNE_PART_TWO",
        target_root=str(nas_root / "Movies 4K"),
        disc_format="4K",
    )
    assert res3["device"] == "disc:1"
    cmd3, env3 = launched[2]
    assert cmd3[cmd3.index("--device") + 1] == "disc:1"
    assert env3["BURNDVD_DRIVE_DEVICE"] == "/dev/disk7"
    assert env3["BURNDVD_DRIVE_SERIAL"] == "MOBP8JD4640"
    assert env3["BURNDVD_USB_SERIAL"] == "002603490870"

    # Zero slot overlap across all 3 simultaneous launches!
    assert {res1["device"], res2["device"], res3["device"]} == {"disc:0", "disc:1", "disc:2"}


def test_start_rip_fails_closed_when_drv_volume_contradicts_expected_volume(tmp_path: Path):
    """If MakeMKV DRV: on /dev/disk6 reports a DIFFERENT volume than expected_volume,
    start_rip() MUST raise RipperError 409 and NEVER launch ripqueue.py."""
    logs_dir = tmp_path / "logs"
    cache_dir = tmp_path / "cache"
    nas_root = tmp_path / "nas"
    logs_dir.mkdir()
    cache_dir.mkdir()
    (nas_root / "Movies 4K").mkdir(parents=True)

    wrong_drv = (
        'DRV:0,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MO8Q4283637","WRONG_MOVIE","/dev/rdisk6"\n'
        'DRV:1,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOBP8JD4640","DUNE_PART_TWO","/dev/rdisk7"\n'
        'DRV:2,2,999,12,"BD-RE HL-DT-ST BD-RE BU40N 1.03 MOEQ41G4438","DOCTOR_STRANGE","/dev/rdisk5"\n'
    )
    runner = _make_3drive_runner({"ps": ""}, drv_override={"full": wrong_drv})
    launched = []

    mon = DriveMonitor(
        logs_dir=logs_dir,
        cache_dir=cache_dir,
        nas_root=nas_root,
        owner_user="testuser",
        cmd_runner=runner,
        popen_factory=lambda *a, **kw: launched.append((a, kw)),
    )
    with pytest.raises(RipperError) as exc:
        mon.start_rip(
            drive_num=2,
            title="Top Gun: Maverick (2022)",
            media_type="movie",
            expected_volume="TOP_GUN_MAVERICK",
            target_root=str(nas_root / "Movies 4K"),
            disc_format="4K",
        )
    assert exc.value.status == 409
    assert not launched


def test_start_rip_fails_closed_3drive_cold_start_when_ambiguous_and_drv_unavailable(tmp_path: Path):
    """With 3 drives where 1 is ripping and 2 are free, if BOTH drive-identity-map.json and
    makemkvcon DRV: are unavailable, start_rip() MUST fail closed (503) instead of guessing."""
    logs_dir = tmp_path / "logs"
    cache_dir = tmp_path / "cache"
    nas_root = tmp_path / "nas"
    logs_dir.mkdir()
    cache_dir.mkdir()
    (nas_root / "Movies 4K").mkdir(parents=True)

    ps_state = {
        "ps": (
            "501 testuser 42001 1 00:05:00 python3 ripqueue.py --state /tmp/s1.json --device disc:2 --expected-volume DOCTOR_STRANGE\n"
            "501 testuser 42099 42001 00:04:50 /Applications/MakeMKV.app/Contents/MacOS/makemkvcon -r --noscan mkv disc:2 0 /tmp/st-42001\n"
        )
    }
    runner = _make_3drive_runner(ps_state, drv_override={"full": "", "noscan": ""})
    launched = []

    mon = DriveMonitor(
        logs_dir=logs_dir,
        cache_dir=cache_dir,
        nas_root=nas_root,
        owner_user="testuser",
        cmd_runner=runner,
        popen_factory=lambda *a, **kw: launched.append((a, kw)),
    )
    with pytest.raises(RipperError) as exc:
        mon.start_rip(
            drive_num=2,
            title="Top Gun: Maverick (2022)",
            media_type="movie",
            expected_volume="TOP_GUN_MAVERICK",
            target_root=str(nas_root / "Movies 4K"),
            disc_format="4K",
        )
    assert exc.value.status == 503
    assert not launched


def test_parse_makemkv_drv_rows_extracts_optical_serial_node_volume_slot():
    rows = parse_makemkv_drv_rows(SHUFFLED_FULL_DRV)
    assert len(rows) == 4
    assert rows[0]["slot"] == "disc:0"
    assert rows[0]["optical_serial"] == "MO8Q4283637"
    assert rows[0]["disk_id"] == "disk6"
    assert rows[0]["volume"] == "TOP_GUN_MAVERICK"
    assert rows[2]["slot"] == "disc:2"
    assert rows[2]["optical_serial"] == "MOEQ41G4438"
    assert rows[2]["disk_id"] == "disk5"
