"""Comprehensive pytest suite for Zero-Touch Optical Disc Auto-Ripper."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from auto_ripper import (
    DEFAULT_DEBOUNCE_SECONDS,
    AutoRipper,
    check_nas_duplicate,
    inspect_volume_optical,
    main,
    normalize_volume_metadata,
    parse_mount_table,
    title_match_keys,
)
from catalog_matcher import CatalogStore


DISKUTIL_BD_UHD = """
   Device Identifier:         disk6
   Device Node:               /dev/disk6
   Whole:                     Yes
   Device / Media Name:       HL-DT-ST BD-RE BU40N
   Volume Name:               The_Silence_of_the_Lambs_UHD
   Mounted:                   Yes
   Mount Point:               /Volumes/The_Silence_of_the_Lambs_UHD
   File System Personality:   UDF
   Type (Bundle):             udf
   Protocol:                  USB
   Disk Size:                 88.8 GB (88828280832 Bytes)
   Media Read-Only:           Yes
   Volume Read-Only:          Yes (read-only mount flag set)
   Virtual:                   No
   Optical Drive Type:        CD-ROM, DVD-ROM, BD-ROM, BD-R, BD-RE
   Optical Media Type:        BD-ROM
   Optical Media Erasable:    No
"""

DISKUTIL_DVD = """
   Device Identifier:         disk7
   Device Node:               /dev/disk7
   Whole:                     Yes
   Device / Media Name:       HL-DT-ST BD-RE BU40N
   Volume Name:               COWBOY_BEBOP_D1
   Mounted:                   Yes
   File System Personality:   UDF
   Type (Bundle):             udf
   Protocol:                  USB
   Disk Size:                 7.8 GB (7800000000 Bytes)
   Media Read-Only:           Yes
   Volume Read-Only:          Yes
   Virtual:                   No
   Optical Drive Type:        CD-ROM, DVD-ROM, BD-ROM
   Optical Media Type:        DVD-ROM
"""

DISKUTIL_USB_FLASH = """
   Device Identifier:         disk8s1
   Device Node:               /dev/disk8s1
   Whole:                     No
   Device / Media Name:       SanDisk Ultra USB 3.0
   Volume Name:               SANDISK_USB
   Mounted:                   Yes
   File System Personality:   ExFAT
   Type (Bundle):             exfat
   Protocol:                  USB
   Disk Size:                 64.0 GB (64000000000 Bytes)
   Media Read-Only:           No
   Volume Read-Only:          No
   Virtual:                   No
"""

DISKUTIL_DMG = """
   Device Identifier:         disk4s2
   Device Node:               /dev/disk4s2
   Whole:                     No
   Volume Name:               IB Gateway 10.52
   Mounted:                   Yes
   File System Personality:   HFS+
   Type (Bundle):             hfs
   Protocol:                  Disk Image
   Disk Size:                 314.8 MB (314847232 Bytes)
   Media Read-Only:           Yes
   Volume Read-Only:          Yes
   Virtual:                   Yes
"""


class FakeMonitor:
    def __init__(
        self,
        *,
        drives: Optional[list[dict[str, Any]]] = None,
        active_rips: Optional[list[dict[str, Any]]] = None,
        locked_slots: Optional[set[str]] = None,
        drutil_bus_busy: bool = False,
    ) -> None:
        self.drives = drives or []
        self.active_rips = active_rips or []
        self.locked_slots = locked_slots or set()
        self.drutil_bus_busy = drutil_bus_busy
        self.started: list[dict[str, Any]] = []
        self._next_pid = 91000
        self.snapshot_calls = 0

    def get_drives_snapshot(self, *, force_usb_refresh: bool = False) -> dict[str, Any]:
        self.snapshot_calls += 1
        return {
            "as_of": "2026-12-01T10:50:00Z",
            "drutil_bus_busy": self.drutil_bus_busy,
            "drives_count": len(self.drives),
            "active_rips_count": len(self.active_rips),
            "drives": self.drives,
            "active_rips": self.active_rips,
            "unassigned_rips": [],
        }

    def _locked_disc_slots(self) -> set[str]:
        return set(self.locked_slots)

    def preview_start(self, *, drive_num: Any) -> dict[str, Any]:
        return {"season": 1, "episode_start": 1}

    def start_rip(self, **kwargs: Any) -> dict[str, Any]:
        pid = self._next_pid
        self._next_pid += 1
        self.started.append({"pid": pid, **kwargs})
        vol = kwargs["expected_volume"]
        return {
            "ok": True,
            "pid": pid,
            "drive_num": kwargs["drive_num"],
            "device": f"disc:{kwargs['drive_num'] - 1}",
            "title": kwargs["title"],
            "target_root": kwargs["target_root"],
            "log_file": f"/tmp/burndvd-{vol}.log",
            "state_file": f"/tmp/state-{vol}.json",
            "queue_file": f"/tmp/queue-{vol}.csv",
        }


# ---------------------------------------------------------------------------
# 1. Optical vs SMB / Time Machine / USB Flash / DMG / Blank CD Filtering
# ---------------------------------------------------------------------------


def test_optical_filter_accepts_uhd_bd_and_dvd(tmp_path: Path) -> None:
    vol_uhd = tmp_path / "The_Silence_of_the_Lambs_UHD"
    (vol_uhd / "BDMV").mkdir(parents=True)
    vol_dvd = tmp_path / "COWBOY_BEBOP_D1"
    (vol_dvd / "VIDEO_TS").mkdir(parents=True)

    def fake_cmd(cmd: list[str], timeout: float) -> tuple[int, str, str]:
        target = cmd[-1]
        if target.endswith("The_Silence_of_the_Lambs_UHD"):
            return 0, DISKUTIL_BD_UHD, ""
        if target.endswith("COWBOY_BEBOP_D1"):
            return 0, DISKUTIL_DVD, ""
        return 1, "", "Could not find disk"

    r1 = inspect_volume_optical(vol_uhd, run_cmd=fake_cmd)
    assert r1.is_optical is True
    assert r1.disk_id == "disk6"
    assert r1.optical_media_type == "BD-ROM"
    assert "BDMV" in r1.structure_markers

    r2 = inspect_volume_optical(vol_dvd, run_cmd=fake_cmd)
    assert r2.is_optical is True
    assert r2.disk_id == "disk7"
    assert r2.optical_media_type == "DVD-ROM"
    assert "VIDEO_TS" in r2.structure_markers


def test_optical_filter_rejects_smb_timemachine_usb_dmg_symlink_and_data_disc(tmp_path: Path) -> None:
    smb = tmp_path / "Media"
    smb.mkdir()
    tm_dot = tmp_path / ".timemachine"
    tm_dot.mkdir()
    tm_snap = tmp_path / "com.apple.TimeMachine.localsnapshots"
    tm_snap.mkdir()
    mac_hd = tmp_path / "Macintosh HD"
    mac_hd.symlink_to(tmp_path)
    # USB flash drive even if someone copied a BDMV folder onto it!
    usb = tmp_path / "SANDISK_USB"
    (usb / "BDMV").mkdir(parents=True)
    # DMG even if it has VIDEO_TS inside!
    dmg = tmp_path / "IB Gateway 10.52"
    (dmg / "VIDEO_TS").mkdir(parents=True)
    # Blank/data optical disc with no BDMV/VIDEO_TS
    data_bd = tmp_path / "DATA_BACKUP_BD"
    (data_bd / "docs").mkdir(parents=True)

    def fake_cmd(cmd: list[str], timeout: float) -> tuple[int, str, str]:
        target = cmd[-1]
        if target.endswith("Media"):
            return 1, "", "Could not find disk: /Volumes/Media"
        if target.endswith("SANDISK_USB"):
            return 0, DISKUTIL_USB_FLASH, ""
        if target.endswith("IB Gateway 10.52"):
            return 0, DISKUTIL_DMG, ""
        if target.endswith("DATA_BACKUP_BD"):
            return 0, DISKUTIL_BD_UHD, ""
        return 1, "", "not found"

    assert inspect_volume_optical(smb, run_cmd=fake_cmd).is_optical is False
    assert inspect_volume_optical(smb, run_cmd=fake_cmd).reason == "non_block_or_network_share"
    assert inspect_volume_optical(tm_dot, run_cmd=fake_cmd).reason == "ignored_system_or_timemachine"
    assert inspect_volume_optical(tm_snap, run_cmd=fake_cmd).reason == "ignored_system_or_timemachine"
    assert inspect_volume_optical(mac_hd, run_cmd=fake_cmd).reason == "ignored_symlink"
    assert inspect_volume_optical(usb, run_cmd=fake_cmd).reason == "rejected_non_optical_hardware"
    assert inspect_volume_optical(dmg, run_cmd=fake_cmd).reason == "rejected_disk_image_or_virtual"
    assert inspect_volume_optical(data_bd, run_cmd=fake_cmd).reason == "rejected_optical_no_video_structure"


# ---------------------------------------------------------------------------
# 2. Title Normalization & Smart NAS Duplicate Detection
# ---------------------------------------------------------------------------


def test_title_normalization_and_sequel_safety(tmp_path: Path) -> None:
    meta = normalize_volume_metadata(
        "THE_SILENCE_OF_THE_LAMBS_UHD",
        optical_media_type="BD-ROM",
        structure_markers=["BDMV"],
        nas_root=tmp_path,
    )
    assert meta["title"] == "The Silence of the Lambs"
    assert meta["media_type"] == "movie"
    assert meta["disc_format"] == "4K"
    assert meta["target_root"] == str(tmp_path / "Movies 4K")

    nobody2 = normalize_volume_metadata("Nobody2_UPK75", optical_media_type="BD-ROM", nas_root=tmp_path)
    assert nobody2["title"] == "Nobody 2"
    assert not (title_match_keys("Nobody (2021).mkv") & title_match_keys(nobody2["title"]))
    assert title_match_keys("Nobody 2 (2025).mkv") & title_match_keys(nobody2["title"])

    gf2 = normalize_volume_metadata("THE_GODFATHER_PARTII", optical_media_type="BD-ROM", nas_root=tmp_path)
    assert not (title_match_keys("The Godfather (1972).mkv") & title_match_keys(gf2["title"]))
    assert title_match_keys("The Godfather Part II (1974).mkv") & title_match_keys(gf2["title"])
    assert title_match_keys("The Godfather Part 2 (1974).mkv") & title_match_keys(gf2["title"])


def test_nas_duplicate_detection_movies_and_tv(tmp_path: Path) -> None:
    m4k = tmp_path / "Movies 4K"
    m1080 = tmp_path / "Movies"
    tv = tmp_path / "TV Shows" / "Naruto Shippuden" / "Season 01"
    m4k.mkdir(parents=True)
    m1080.mkdir(parents=True)
    tv.mkdir(parents=True)

    # Real movie file in Movies 4K
    (m4k / "The Silence of the Lambs (1991).mkv").write_bytes(b"fake-mkv-data")
    # Folder-based movie in Movies
    (m1080 / "Blade Runner 2049 (2017)").mkdir()
    (m1080 / "Blade Runner 2049 (2017)" / "Blade Runner 2049 (2017).mkv").write_bytes(b"data")
    # Partial / empty / subtitle-only entries MUST NOT count as duplicates
    (m4k / "_partial").mkdir()
    (m4k / "_partial" / "Heat (1995).mkv").write_bytes(b"partial")
    (m4k / "Alien (1979).en.srt").write_text("subtitles only")
    (m4k / "Jaws (1975).mkv").write_bytes(b"")  # 0-byte empty file

    # TV episodes 298..300 exist, 301..304 missing
    for ep in (298, 299, 300):
        (tv / f"Naruto Shippuden - S01E{ep}.mkv").write_bytes(b"ep")

    assert check_nas_duplicate(
        normalize_volume_metadata("THE_SILENCE_OF_THE_LAMBS_UHD", nas_root=tmp_path), nas_root=tmp_path
    ) is not None
    assert check_nas_duplicate(
        normalize_volume_metadata("BLADE_RUNNER_2049_BD", nas_root=tmp_path), nas_root=tmp_path
    ) is not None
    assert check_nas_duplicate(
        normalize_volume_metadata("HEAT_UHD", nas_root=tmp_path), nas_root=tmp_path
    ) is None
    assert check_nas_duplicate(
        normalize_volume_metadata("ALIEN_UHD", nas_root=tmp_path), nas_root=tmp_path
    ) is None
    assert check_nas_duplicate(
        normalize_volume_metadata("JAWS_UHD", nas_root=tmp_path), nas_root=tmp_path
    ) is None

    # TV range partially present -> NOT duplicate
    tv_partial = normalize_volume_metadata("NARUTO_SHIPPUDEN_298_304", nas_root=tmp_path)
    assert check_nas_duplicate(tv_partial, nas_root=tmp_path) is None

    # TV range fully present -> duplicate
    tv_full = normalize_volume_metadata("NARUTO_SHIPPUDEN_298_300", nas_root=tmp_path)
    assert check_nas_duplicate(tv_full, nas_root=tmp_path) is not None


# ---------------------------------------------------------------------------
# 3. Active Rip Guard + Global & Per-Disc Lockfiles
# ---------------------------------------------------------------------------


def _offline_catalog(tmp_path: Path) -> CatalogStore:
    return CatalogStore(
        catalog_path=tmp_path / "data" / "catalog_cache.json",
        aliases_path=tmp_path / "data" / "disc_aliases.json",
        ledger_path=tmp_path / "data" / "rip_ledger.json",
        gws_runner=lambda cmd, env, t: (1, "", "offline in unit test"),
    )


def test_active_rip_guard_skips_duplicate_launch(tmp_path: Path) -> None:
    vols = tmp_path / "Volumes"
    nas = tmp_path / "nas"
    (nas / "Movies 4K").mkdir(parents=True)
    disc_vol = vols / "The_Silence_of_the_Lambs_UHD"
    (disc_vol / "BDMV").mkdir(parents=True)

    monitor = FakeMonitor(
        drives=[
            {
                "drive_num": 2,
                "disk_id": "disk6",
                "device": "disc:0",
                "volume_name": "The_Silence_of_the_Lambs_UHD",
                "optical_free": False,
                "active_rip": {
                    "pid": 47187,
                    "device": "disc:0",
                    "disk_id": "disk6",
                    "expected_volume": "The_Silence_of_the_Lambs_UHD",
                    "queue_title": "The Silence of the Lambs (1991)",
                    "stage": "ripping",
                },
            }
        ],
        active_rips=[
            {
                "pid": 47187,
                "device": "disc:0",
                "disk_id": "disk6",
                "expected_volume": "The_Silence_of_the_Lambs_UHD",
                "queue_title": "The Silence of the Lambs (1991)",
                "stage": "ripping",
            }
        ],
    )

    ripper = AutoRipper(
        volumes_dir=vols,
        nas_root=nas,
        cache_dir=tmp_path / "cache",
        logs_dir=tmp_path / "logs",
        state_path=tmp_path / "data" / "state.json",
        global_lock_path=tmp_path / "data" / "global.lock",
        locks_dir=tmp_path / "data" / "locks",
        monitor=monitor,  # type: ignore[arg-type]
        catalog_store=_offline_catalog(tmp_path),
        run_cmd=lambda cmd, t: (0, DISKUTIL_BD_UHD, ""),
        sleep_fn=lambda _: None,
    )

    res = ripper.scan_once(dry_run=False, debounce_seconds=0)
    assert monitor.started == []
    assert any("actively_ripping" in d["reason"] for d in res["decisions"])


def test_global_lock_prevents_concurrent_scans(tmp_path: Path) -> None:
    lock_path = tmp_path / "data" / "global.lock"
    lock_path.parent.mkdir(parents=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        ripper = AutoRipper(
            volumes_dir=tmp_path / "Volumes",
            nas_root=tmp_path / "nas",
            state_path=tmp_path / "data" / "state.json",
            global_lock_path=lock_path,
            locks_dir=tmp_path / "data" / "locks",
            monitor=FakeMonitor(),  # type: ignore[arg-type]
        )
        res = ripper.scan_once(dry_run=False, debounce_seconds=0)
        assert res["skipped_reason"] == "global_lock_busy"
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


# ---------------------------------------------------------------------------
# 4. Bad-Disc Cooldown (0600 State File, Auto-Detect Failure, Expiry & Clear)
# ---------------------------------------------------------------------------


def test_bad_disc_cooldown_prevents_infinite_loop_and_enforces_0600(tmp_path: Path) -> None:
    vols = tmp_path / "Volumes"
    nas = tmp_path / "nas"
    cache = tmp_path / "cache"
    (nas / "Movies 4K").mkdir(parents=True)
    cache.mkdir(parents=True)
    disc_vol = vols / "Nobody2_UPK75"
    (disc_vol / "BDMV").mkdir(parents=True)

    # Simulate a recent failed burndvd state file (exact structure from real Nobody 2 failure!)
    st_file = cache / "state-nobody2-upk75-20261130T192312-e2bf84.json"
    st_file.write_text(
        json.dumps(
            {
                "version": 3,
                "queue": [
                    {
                        "title": "Nobody 2 (2025)",
                        "type": "movie",
                        "notes": "launched from auto-ripper (Nobody2_UPK75)",
                    }
                ],
                "completed": [],
                "failed_finalize": [],
                "failure_retry_counts": {"Nobody 2 (2025)||disc1": 1},
            }
        )
    )
    exit_file = Path(f"{st_file}.exit")
    exit_file.write_text(json.dumps({"exit_code": 0, "reason": "queue_complete", "ts": 1796098053}))
    now_ts = exit_file.stat().st_mtime + 60.0

    monitor = FakeMonitor(
        drives=[
            {
                "drive_num": 1,
                "disk_id": "disk6",
                "device": "disc:1",
                "volume_name": "Nobody2_UPK75",
                "optical_free": True,
                "active_rip": None,
            }
        ]
    )
    state_path = tmp_path / "data" / "auto_ripper_state.json"
    ripper = AutoRipper(
        volumes_dir=vols,
        nas_root=nas,
        cache_dir=cache,
        logs_dir=tmp_path / "logs",
        state_path=state_path,
        global_lock_path=tmp_path / "data" / "global.lock",
        locks_dir=tmp_path / "data" / "locks",
        monitor=monitor,  # type: ignore[arg-type]
        catalog_store=_offline_catalog(tmp_path),
        run_cmd=lambda cmd, t: (0, DISKUTIL_BD_UHD, ""),
        sleep_fn=lambda _: None,
        now_fn=lambda: now_ts,
    )

    res = ripper.scan_once(dry_run=False, debounce_seconds=0)
    assert monitor.started == []
    assert any(d["reason"].startswith("bad_disc_cooldown_until:") for d in res["decisions"])

    # Verify strict 0600 permissions on state file
    mode = stat.S_IMODE(state_path.stat().st_mode)
    assert mode == 0o600

    # After clear-cooldown, the disc becomes eligible again
    ripper.clear_cooldown("Nobody2_UPK75")
    res2 = ripper.scan_once(dry_run=False, debounce_seconds=0)
    assert len(monitor.started) == 1
    assert monitor.started[0]["expected_volume"] == "Nobody2_UPK75"


# ---------------------------------------------------------------------------
# 5. Dual-Drive Parallel Launch + Debounce + Dry-Run + Enable/Disable
# ---------------------------------------------------------------------------


def test_dual_drive_parallel_launch_and_batch_debounce(tmp_path: Path) -> None:
    vols = tmp_path / "Volumes"
    nas = tmp_path / "nas"
    (nas / "Movies 4K").mkdir(parents=True)
    v1 = vols / "HEAT_UHD"
    v2 = vols / "ALIEN_UHD"
    (v1 / "BDMV").mkdir(parents=True)
    (v2 / "BDMV").mkdir(parents=True)

    diskutil_d1 = DISKUTIL_BD_UHD.replace("disk6", "disk5").replace("The_Silence_of_the_Lambs_UHD", "HEAT_UHD")
    diskutil_d2 = DISKUTIL_BD_UHD.replace("The_Silence_of_the_Lambs_UHD", "ALIEN_UHD")

    def fake_cmd(cmd: list[str], t: float) -> tuple[int, str, str]:
        if cmd[-1].endswith("HEAT_UHD"):
            return 0, diskutil_d1, ""
        if cmd[-1].endswith("ALIEN_UHD"):
            return 0, diskutil_d2, ""
        return 1, "", "not found"

    monitor = FakeMonitor(
        drives=[
            {
                "drive_num": 1,
                "disk_id": "disk5",
                "device": "disc:0",
                "volume_name": "HEAT_UHD",
                "optical_free": True,
                "active_rip": None,
            },
            {
                "drive_num": 2,
                "disk_id": "disk6",
                "device": "disc:1",
                "volume_name": "ALIEN_UHD",
                "optical_free": True,
                "active_rip": None,
            },
        ]
    )
    sleeps: list[float] = []
    state_path = tmp_path / "data" / "state.json"

    offline_catalog = CatalogStore(
        catalog_path=tmp_path / "data" / "catalog_cache.json",
        aliases_path=tmp_path / "data" / "disc_aliases.json",
        ledger_path=tmp_path / "data" / "rip_ledger.json",
        gws_runner=lambda cmd, env, t: (1, "", "offline in unit test"),
    )
    ripper = AutoRipper(
        volumes_dir=vols,
        nas_root=nas,
        cache_dir=tmp_path / "cache",
        logs_dir=tmp_path / "logs",
        state_path=state_path,
        global_lock_path=tmp_path / "data" / "global.lock",
        locks_dir=tmp_path / "data" / "locks",
        monitor=monitor,  # type: ignore[arg-type]
        catalog_store=offline_catalog,
        run_cmd=fake_cmd,
        sleep_fn=lambda s: sleeps.append(s),
    )

    # First: dry-run makes zero changes, zero sleeps, zero launches, reports 2 would_launch
    dry = ripper.scan_once(dry_run=True)
    assert dry["dry_run"] is True
    assert sleeps == []
    assert monitor.started == []
    assert not state_path.exists()
    would = [d for d in dry["decisions"] if d["action"] == "would_launch"]
    assert len(would) == 2

    # Second: real scan sleeps ONCE for debounce and launches BOTH drives in parallel
    real = ripper.scan_once(dry_run=False, debounce_seconds=9.0)
    assert sleeps == [9.0]
    assert len(monitor.started) == 2
    assert {s["drive_num"] for s in monitor.started} == {1, 2}
    assert {s["title"] for s in monitor.started} == {"Heat", "Alien"}
    launched = [d for d in real["decisions"] if d["action"] == "launched"]
    assert len(launched) == 2


def test_disable_prevents_launches_and_enable_restores(tmp_path: Path) -> None:
    vols = tmp_path / "Volumes"
    nas = tmp_path / "nas"
    (nas / "Movies 4K").mkdir(parents=True)
    (vols / "HEAT_UHD" / "BDMV").mkdir(parents=True)

    monitor = FakeMonitor(
        drives=[
            {
                "drive_num": 1,
                "disk_id": "disk6",
                "device": "disc:0",
                "volume_name": "HEAT_UHD",
                "optical_free": True,
                "active_rip": None,
            }
        ]
    )
    ripper = AutoRipper(
        volumes_dir=vols,
        nas_root=nas,
        cache_dir=tmp_path / "cache",
        logs_dir=tmp_path / "logs",
        state_path=tmp_path / "data" / "state.json",
        global_lock_path=tmp_path / "data" / "global.lock",
        locks_dir=tmp_path / "data" / "locks",
        monitor=monitor,  # type: ignore[arg-type]
        catalog_store=_offline_catalog(tmp_path),
        run_cmd=lambda cmd, t: (0, DISKUTIL_BD_UHD, ""),
        sleep_fn=lambda _: None,
    )

    ripper.set_enabled(False)
    res_disabled = ripper.scan_once(dry_run=False, debounce_seconds=0)
    assert monitor.started == []
    assert any(d["reason"] == "auto_ripper_disabled" for d in res_disabled["decisions"])

    ripper.set_enabled(True)
    res_enabled = ripper.scan_once(dry_run=False, debounce_seconds=0)
    assert len(monitor.started) == 1
    assert any(d["action"] == "launched" for d in res_enabled["decisions"])


def test_auto_unmounted_active_rip_and_same_title_dual_drive_dedupe(tmp_path: Path) -> None:
    """Dry-run sees auto-unmounted active rip (e.g. Silence of the Lambs) and skips duplicate title."""
    vols = tmp_path / "Volumes"
    nas = tmp_path / "nas"
    (nas / "Movies 4K").mkdir(parents=True)
    # Drive 2 is ripping Silence of the Lambs (auto-unmounted from /Volumes); Drive 1 has duplicate copy mounted
    (vols / "THE_SILENCE_OF_THE_LAMBS_UHD" / "BDMV").mkdir(parents=True)

    diskutil_d1 = DISKUTIL_BD_UHD.replace("disk6", "disk5").replace(
        "The_Silence_of_the_Lambs_UHD", "THE_SILENCE_OF_THE_LAMBS_UHD"
    )
    monitor = FakeMonitor(
        drives=[
            {
                "drive_num": 1,
                "disk_id": "disk5",
                "device": "disc:1",
                "volume_name": "THE_SILENCE_OF_THE_LAMBS_UHD",
                "optical_free": True,
                "active_rip": None,
            },
            {
                "drive_num": 2,
                "disk_id": "disk6",
                "device": "disc:0",
                "volume_name": None,
                "optical_free": False,
                "active_rip": {
                    "pid": 47187,
                    "device": "disc:0",
                    "disk_id": "disk6",
                    "expected_volume": "The_Silence_of_the_Lambs_UHD",
                    "queue_title": "The Silence of the Lambs (1991)",
                    "stage": "ripping",
                    "log_file": "/tmp/logs/burndvd-the-silence-of-the-lambs-uhd.log",
                },
            },
        ],
        active_rips=[
            {
                "pid": 47187,
                "device": "disc:0",
                "disk_id": "disk6",
                "expected_volume": "The_Silence_of_the_Lambs_UHD",
                "queue_title": "The Silence of the Lambs (1991)",
                "stage": "ripping",
            }
        ],
    )
    ripper = AutoRipper(
        volumes_dir=vols,
        nas_root=nas,
        cache_dir=tmp_path / "cache",
        logs_dir=tmp_path / "logs",
        state_path=tmp_path / "data" / "state.json",
        global_lock_path=tmp_path / "data" / "global.lock",
        locks_dir=tmp_path / "data" / "locks",
        monitor=monitor,  # type: ignore[arg-type]
        run_cmd=lambda cmd, t: (0, diskutil_d1, ""),
        sleep_fn=lambda _: None,
    )
    dry = ripper.scan_once(dry_run=True)
    assert any(d["target"] == "drive:2" and d["reason"].startswith("active_rip:") for d in dry["decisions"])
    assert any(
        d["volume_name"] == "THE_SILENCE_OF_THE_LAMBS_UHD"
        and d["action"] == "skipped"
        and "active_rip_same_volume" in d["reason"]
        for d in dry["decisions"]
    )


def test_disappearing_disc_during_debounce_does_not_launch(tmp_path: Path) -> None:
    vols = tmp_path / "Volumes"
    nas = tmp_path / "nas"
    (nas / "Movies 4K").mkdir(parents=True)
    disc_vol = vols / "HEAT_UHD"
    (disc_vol / "BDMV").mkdir(parents=True)

    monitor = FakeMonitor(
        drives=[
            {
                "drive_num": 1,
                "disk_id": "disk6",
                "device": "disc:0",
                "volume_name": "HEAT_UHD",
                "optical_free": True,
                "active_rip": None,
            }
        ]
    )

    def eject_during_sleep(_: float) -> None:
        (disc_vol / "BDMV").rmdir()
        disc_vol.rmdir()

    ripper = AutoRipper(
        volumes_dir=vols,
        nas_root=nas,
        cache_dir=tmp_path / "cache",
        logs_dir=tmp_path / "logs",
        state_path=tmp_path / "data" / "state.json",
        global_lock_path=tmp_path / "data" / "global.lock",
        locks_dir=tmp_path / "data" / "locks",
        monitor=monitor,  # type: ignore[arg-type]
        catalog_store=_offline_catalog(tmp_path),
        run_cmd=lambda cmd, t: (0, DISKUTIL_BD_UHD, ""),
        sleep_fn=eject_during_sleep,
    )
    res = ripper.scan_once(dry_run=False, debounce_seconds=9.0)
    assert monitor.started == []
    assert any(d["reason"].startswith("disappeared_during_debounce:") for d in res["decisions"])


def test_cli_enable_disable_clear_cooldown(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state_path = tmp_path / "state.json"
    assert main(["--state", str(state_path), "disable", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["enabled"] is False

    assert main(["--state", str(state_path), "enable", "--json"]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["enabled"] is True

    assert main(["--state", str(state_path), "clear-cooldown", "Nobody2_UPK75", "--json"]) == 0
    out3 = json.loads(capsys.readouterr().out)
    assert out3["ok"] is True


# ---------------------------------------------------------------------------
# 6. Disc-to-Tracker Reference Catalog, Fuzzy Matching, Aliases & Sheet Sync
# ---------------------------------------------------------------------------


SAMPLE_MOVIES_ROWS = [
    ["Title", "Year", "Director", "Owned", "Watched", "Rating (1–10)", "Notes", "Resale Value"],
    ["The Godfather", "1972", "Francis Ford Coppola", "Yes", "", "", "", "$13"],
    ["The Godfather Part II", "1974", "Francis Ford Coppola", "Yes", "", "", "", "$13"],
    ["The Godfather Part III", "1990", "Francis Ford Coppola", "Yes", "", "", "", "$9"],
    ["The Silence of the Lambs", "1991", "Jonathan Demme", "Yes", "", "", "", "$9"],
    ["Mulholland Drive", "2001", "David Lynch", "Yes", "", "", "", "$28"],
    ["Mr. Nobody", "2009", "Jaco Van Dormael", "Yes", "", "", "", "$10"],
    ["Nobody", "2021", "Ilya Naishuller", "Yes", "", "", "", "$16"],
    ["Everything Everywhere All at Once", "2022", "Daniels", "Yes", "", "", "", "$16"],
    ["Nobody 2", "2025", "Timo Tjahjanto", "", "", "", "", "$16"],
    ["Heat", "1995", "Michael Mann", "Yes", "", "", "Steelbook", "$18"],
]

SAMPLE_TV_ROWS = [
    ["Title", "Years", "Creator", "Owned", "Watched", "Rating (1–10)", "Notes", "Resale Value"],
    ["Naruto Shippuden", "2007–2017", "Masashi Kishimoto", "Yes", "", "", "", "$120"],
    ["The Simpsons", "1989–", "Matt Groening", "S1–10", "", "", "", "$30"],
    ["Twin Peaks", "1990–1991, 2017", "Lynch & Frost", "Yes", "", "", "", "$30"],
]


def _make_fake_gws_runner(
    movies_rows: list[list[str]] = SAMPLE_MOVIES_ROWS,
    tv_rows: list[list[str]] = SAMPLE_TV_ROWS,
    updates: Optional[list[tuple[str, Any]]] = None,
    fail_api: bool = False,
):
    def runner(cmd: list[str], env: dict[str, str], timeout: float) -> tuple[int, str, str]:
        if fail_api:
            return 1, "", "network unreachable"
        action = cmd[4]  # get | update
        params_idx = cmd.index("--params") + 1
        params = json.loads(cmd[params_idx])
        rng = params["range"]
        if action == "get":
            if rng == "Movies!A:H":
                return 0, json.dumps({"values": movies_rows}), ""
            if rng == "TV Shows!A:H":
                return 0, json.dumps({"values": tv_rows}), ""
            # Single-row lookup e.g. Movies!A10:H10
            tab, cells = rng.split("!", 1)
            row_num = int(cells.split(":")[0][1:])
            src = movies_rows if tab == "Movies" else tv_rows
            if 1 <= row_num <= len(src):
                return 0, json.dumps({"values": [src[row_num - 1]]}), ""
            return 0, json.dumps({"values": []}), ""
        if action == "update":
            body_idx = cmd.index("--json") + 1
            body = json.loads(cmd[body_idx])
            if updates is not None:
                updates.append((rng, body["values"]))
            return 0, json.dumps({"updatedRange": rng, "updatedCells": 1}), ""
        return 1, "", f"unsupported gws action {action}"

    return runner


def test_catalog_sync_0600_and_offline_cache_fallback(tmp_path: Path) -> None:
    cat_path = tmp_path / "catalog_cache.json"
    store = CatalogStore(
        catalog_path=cat_path,
        aliases_path=tmp_path / "disc_aliases.json",
        ledger_path=tmp_path / "rip_ledger.json",
        gws_runner=_make_fake_gws_runner(),
        now_fn=lambda: 1000.0,
    )
    synced = store.sync_catalog()
    assert synced["movies_count"] == len(SAMPLE_MOVIES_ROWS) - 1
    assert synced["tv_shows_count"] == len(SAMPLE_TV_ROWS) - 1
    assert stat.S_IMODE(cat_path.stat().st_mode) == 0o600

    # Offline fallback when cache is stale (>6h) and Google API fails
    offline_store = CatalogStore(
        catalog_path=cat_path,
        aliases_path=tmp_path / "disc_aliases.json",
        ledger_path=tmp_path / "rip_ledger.json",
        gws_runner=_make_fake_gws_runner(fail_api=True),
        now_fn=lambda: 1000.0 + 7 * 3600.0,
    )
    loaded = offline_store.load_catalog(auto_refresh=True)
    assert loaded["movies_count"] == len(SAMPLE_MOVIES_ROWS) - 1


def test_fuzzy_disc_matching_real_world_labels(tmp_path: Path) -> None:
    store = CatalogStore(
        catalog_path=tmp_path / "catalog_cache.json",
        aliases_path=tmp_path / "disc_aliases.json",
        ledger_path=tmp_path / "rip_ledger.json",
        gws_runner=_make_fake_gws_runner(),
    )
    store.sync_catalog()

    m1 = store.match_disc_to_catalog("THE_SILENCE_OF_THE_LAMBS_UHD", persist_learned=True)
    assert m1.matched is True
    assert m1.canonical_title == "The Silence of the Lambs (1991)"
    assert m1.tab == "Movies" and m1.row == 5
    assert m1.confidence >= 0.95

    m2 = store.match_disc_to_catalog("GODFATHER_CODA_UHD_WW", persist_learned=True)
    assert m2.matched is True
    assert m2.canonical_title == "The Godfather Part III (1990)"
    assert m2.row == 4

    m3 = store.match_disc_to_catalog("MULHOLLAND_DR", persist_learned=True)
    assert m3.matched is True
    assert m3.canonical_title == "Mulholland Drive (2001)"
    assert m3.row == 6

    m4 = store.match_disc_to_catalog("NOBODY2_UPK75", persist_learned=True)
    assert m4.matched is True
    assert m4.canonical_title == "Nobody 2 (2025)"
    assert m4.row == 10

    m5 = store.match_disc_to_catalog("EVERYTHINGEVERYWHEREALLATONCE", persist_learned=True)
    assert m5.matched is True
    assert m5.canonical_title == "Everything Everywhere All at Once (2022)"

    # Verify learned aliases persisted with 0600 perms and serve instant repeat lookup
    assert stat.S_IMODE((tmp_path / "disc_aliases.json").stat().st_mode) == 0o600
    m1_again = store.match_disc_to_catalog("THE_SILENCE_OF_THE_LAMBS_UHD")
    assert m1_again.source == "learned_alias"
    assert m1_again.canonical_title == "The Silence of the Lambs (1991)"


def test_ambiguous_generic_disc_fallback_and_user_alias_override(tmp_path: Path) -> None:
    store = CatalogStore(
        catalog_path=tmp_path / "catalog_cache.json",
        aliases_path=tmp_path / "disc_aliases.json",
        ledger_path=tmp_path / "rip_ledger.json",
        gws_runner=_make_fake_gws_runner(),
    )
    store.sync_catalog()

    # Generic studio label MUST NOT guess
    generic = store.match_disc_to_catalog("BDROM")
    assert generic.matched is False
    assert generic.reason == "ambiguous_generic_label"
    assert generic.confidence == 0.0

    # Unrelated unknown disc code below threshold MUST NOT guess
    unknown = store.match_disc_to_catalog("XZ9981_STUDIO_MASTER")
    assert unknown.matched is False

    # User binds alias once -> future match resolves with confidence 1.0
    rec = store.set_user_alias("BDROM", "Heat (1995)")
    assert rec["canonical_title"] == "Heat (1995)"
    assert rec["row"] == 11
    resolved = store.match_disc_to_catalog("BDROM")
    assert resolved.matched is True
    assert resolved.source == "user_alias"
    assert resolved.confidence == 1.0
    assert resolved.canonical_title == "Heat (1995)"


def test_auto_ripper_uses_canonical_tracker_title_and_non_destructive_sheet_sync(tmp_path: Path) -> None:
    vols = tmp_path / "Volumes"
    nas = tmp_path / "nas"
    cache = tmp_path / "cache"
    (nas / "Movies 4K").mkdir(parents=True)
    cache.mkdir(parents=True)
    (vols / "NOBODY2_UPK75" / "BDMV").mkdir(parents=True)

    updates: list[tuple[str, Any]] = []
    store = CatalogStore(
        catalog_path=tmp_path / "data" / "catalog_cache.json",
        aliases_path=tmp_path / "data" / "disc_aliases.json",
        ledger_path=tmp_path / "data" / "rip_ledger.json",
        gws_runner=_make_fake_gws_runner(updates=updates),
    )
    store.sync_catalog()

    monitor = FakeMonitor(
        drives=[
            {
                "drive_num": 1,
                "disk_id": "disk6",
                "device": "disc:0",
                "volume_name": "NOBODY2_UPK75",
                "optical_free": True,
                "active_rip": None,
            }
        ]
    )
    ripper = AutoRipper(
        volumes_dir=vols,
        nas_root=nas,
        cache_dir=cache,
        logs_dir=tmp_path / "logs",
        state_path=tmp_path / "data" / "state.json",
        global_lock_path=tmp_path / "data" / "global.lock",
        locks_dir=tmp_path / "data" / "locks",
        monitor=monitor,  # type: ignore[arg-type]
        catalog_store=store,
        run_cmd=lambda cmd, t: (0, DISKUTIL_BD_UHD, ""),
        sleep_fn=lambda _: None,
    )

    res = ripper.scan_once(dry_run=False, debounce_seconds=0)
    assert len(monitor.started) == 1
    # Canonical Title (Year) passed directly to burndvd / DriveMonitor.start_rip!
    assert monitor.started[0]["title"] == "Nobody 2 (2025)"
    assert any(d["action"] == "launched" and d["tracker_match"]["matched"] for d in res["decisions"])

    # Test non-destructive row patch rules directly:
    # 1. Blank Owned -> sets "Yes"; blank Notes -> "4K UHD; Ripped 2026-12-01"
    p_blank = store.compute_non_destructive_row_patch(
        current_row=["Nobody 2", "2025", "Timo Tjahjanto", "", "", "", "", "$16"],
        expected_title="Nobody 2",
        disc_format="4K",
        ripped_date_yyyy_mm_dd="2026-12-01",
    )
    assert p_blank["safe"] is True
    assert p_blank["owned_changed"] is True and p_blank["new_owned"] == "Yes"
    assert p_blank["notes_changed"] is True and p_blank["new_notes"] == "4K UHD; Ripped 2026-12-01"

    # 2. Existing Owned ("S1–10") and existing Notes ("Steelbook") preserved non-destructively
    p_preserve = store.compute_non_destructive_row_patch(
        current_row=["Heat", "1995", "Michael Mann", "Yes", "", "", "Steelbook", "$18"],
        expected_title="Heat",
        disc_format="4K",
        ripped_date_yyyy_mm_dd="2026-12-01",
    )
    assert p_preserve["owned_changed"] is False and p_preserve["new_owned"] == "Yes"
    assert p_preserve["new_notes"] == "Steelbook; 4K UHD; Ripped 2026-12-01"

    # 3. Already-noted row -> no duplicate tags written
    p_idem = store.compute_non_destructive_row_patch(
        current_row=["Heat", "1995", "Michael Mann", "Yes", "", "", "4K UHD; Ripped 2026-12-01", "$18"],
        expected_title="Heat",
        disc_format="4K",
        ripped_date_yyyy_mm_dd="2026-12-01",
    )
    assert p_idem["safe"] is True and p_idem["changed"] is False

    # 4. Row-shift protection: if live row Title doesn't match expected title -> REFUSE write!
    p_shift = store.compute_non_destructive_row_patch(
        current_row=["Wrong Movie", "2025", "Someone", "", "", "", "", "$10"],
        expected_title="Nobody 2",
        disc_format="4K",
        ripped_date_yyyy_mm_dd="2026-12-01",
    )
    assert p_shift["safe"] is False and p_shift["changed"] is False

    # 5. End-to-end ledger + dry-run vs live sync-sheet
    store.record_completed_rip(
        entry_id="state-nobody2.json",
        volume_name="NOBODY2_UPK75",
        matched_title="Nobody 2",
        canonical_title="Nobody 2 (2025)",
        year="2025",
        media_type="movie",
        tracker_tab="Movies",
        tracker_row=10,
        match_confidence=0.99,
        disc_format="4K",
        output_path="/private/nas/media/Movies 4K/Nobody 2 (2025).mkv",
        size_gb=55.4,
        completed_at_iso="2026-12-01T11:00:00Z",
    )
    assert stat.S_IMODE((tmp_path / "data" / "rip_ledger.json").stat().st_mode) == 0o600

    dry_sync = store.sync_sheet(dry_run=True)
    assert updates == []
    assert dry_sync["actions"][0]["action"] == "would_update"

    live_sync = store.sync_sheet(dry_run=False)
    assert live_sync["updated_count"] == 1
    assert updates == [
        ("Movies!D10", [["Yes"]]),
        ("Movies!G10", [["4K UHD; Ripped 2026-12-01"]]),
    ]


def test_uhd_detected_by_disc_size_and_tracker_notes(tmp_path):
    # Plain volume label like SHUTTER ISLAND (63.1 GB BD-66) must route to Movies 4K
    meta_66 = normalize_volume_metadata(
        "SHUTTER ISLAND",
        optical_media_type="BD-ROM",
        structure_markers=["BDMV"],
        disk_size_bytes=63_100_000_000,
        nas_root=tmp_path,
    )
    assert meta_66["disc_format"] == "4K"
    assert meta_66["target_root"] == str(tmp_path / "Movies 4K")

    # Standard 1080p BD-50 (48 GB) with plain label stays BD -> Movies
    meta_50 = normalize_volume_metadata(
        "SHUTTER ISLAND",
        optical_media_type="BD-ROM",
        structure_markers=["BDMV"],
        disk_size_bytes=48_000_000_000,
        nas_root=tmp_path,
    )
    assert meta_50["disc_format"] == "BD"
    assert meta_50["target_root"] == str(tmp_path / "Movies")

    # DVD never promoted to 4K even if size were spoofed
    meta_dvd = normalize_volume_metadata(
        "SOME_DVD",
        optical_media_type="DVD-ROM",
        structure_markers=["VIDEO_TS"],
        disk_size_bytes=60_000_000_000,
        nas_root=tmp_path,
    )
    assert meta_dvd["disc_format"] == "DVD"
    assert meta_dvd["target_root"] == str(tmp_path / "Movies")


# ---------------------------------------------------------------------------
# 7. Fast WatchPaths Trigger: Race Polling, Instant SMB Skip, Smart Settling
# ---------------------------------------------------------------------------


def test_watchpaths_half_mounted_race_polls_and_launches(tmp_path: Path) -> None:
    """When WatchPaths fires before diskutil info / BDMV settle, rapid polling catches the disc and launches."""
    vols = tmp_path / "Volumes"
    nas = tmp_path / "nas"
    (nas / "Movies").mkdir(parents=True)
    disc_vol = vols / "THE_MATRIX"
    disc_vol.mkdir(parents=True)  # Empty initially (half-mounted!)

    diskutil_matrix = """
   Device Identifier:         disk6
   Device Node:               /dev/disk6
   Whole:                     Yes
   Device / Media Name:       HL-DT-ST BD-RE BU40N
   Volume Name:               THE_MATRIX
   Mounted:                   Yes
   Mount Point:               {mount}
   File System Personality:   UDF
   Type (Bundle):             udf
   Protocol:                  USB
   Disk Size:                 36.2 GB (36200000000 Bytes)
   Media Read-Only:           Yes
   Volume Read-Only:          Yes
   Virtual:                   No
   Optical Drive Type:        CD-ROM, DVD-ROM, BD-ROM
   Optical Media Type:        BD-ROM
""".format(mount=str(disc_vol))

    attempts = {"diskutil": 0}

    def fake_cmd(cmd: list[str], timeout: float) -> tuple[int, str, str]:
        if cmd[0] == "/sbin/mount":
            if attempts["diskutil"] >= 2:
                return 0, f"/dev/disk6 on {disc_vol} (udf, local, nodev, nosuid, read-only)\n", ""
            return 0, "", ""
        if cmd[0] == "diskutil":
            attempts["diskutil"] += 1
            # Fail on attempts 1 and 2 (exact WatchPaths race observed on 2026-12-01 08:06:14)
            if attempts["diskutil"] <= 2:
                return 1, "", f"Could not find disk: {disc_vol}"
            # On attempt 3, BDMV appears and diskutil info succeeds!
            (disc_vol / "BDMV").mkdir(exist_ok=True)
            return 0, diskutil_matrix, ""
        return 1, "", "unsupported"

    monitor = FakeMonitor(
        drives=[
            {
                "drive_num": 2,
                "disk_id": "disk6",
                "device": "disc:0",
                "volume_name": "THE_MATRIX",
                "optical_free": True,
                "active_rip": None,
            }
        ]
    )
    sleeps: list[float] = []
    ripper = AutoRipper(
        volumes_dir=vols,
        nas_root=nas,
        cache_dir=tmp_path / "cache",
        logs_dir=tmp_path / "logs",
        state_path=tmp_path / "data" / "state.json",
        global_lock_path=tmp_path / "data" / "global.lock",
        locks_dir=tmp_path / "data" / "locks",
        monitor=monitor,  # type: ignore[arg-type]
        catalog_store=_offline_catalog(tmp_path),
        run_cmd=fake_cmd,
        sleep_fn=lambda s: sleeps.append(s),
        settle_poll_seconds=0.5,
        settle_max_seconds=15.0,
    )

    res = ripper.scan_once(dry_run=False)
    assert attempts["diskutil"] >= 3
    # Two 0.5s settle polls (1.0s) + one 2.0s stability check = 3.0s total (no 5-min miss, no 9s stall!)
    assert sleeps == [0.5, 0.5, DEFAULT_DEBOUNCE_SECONDS]
    assert sum(sleeps) <= 3.0
    assert len(monitor.started) == 1
    assert monitor.started[0]["expected_volume"] == "THE_MATRIX"
    assert monitor.started[0]["drive_num"] == 2
    assert monitor.snapshot_calls == 1
    assert any(d["action"] == "launched" for d in res["decisions"])


def test_instant_skip_of_smbfs_and_hfs_mounts_with_zero_retry_and_zero_snapshot(tmp_path: Path) -> None:
    """Known smbfs/afpfs/nfs network mounts and hfs/apfs DMGs skip instantly with 0 diskutil, 0 sleeps, 0 snapshot."""
    vols = tmp_path / "Volumes"
    for name in ("Backups", "Media", "Models", "HF-Cache", "home", "homes", "Nikos Stuff", "Trevs Lake", "IB Gateway 10.52"):
        (vols / name).mkdir(parents=True)

    mount_lines = [
        f"//nasuser@nas.local/{name.replace(' ', '%20')} on {vols / name} (smbfs, nodev, nosuid, mounted by testuser)"
        for name in ("Backups", "Media", "Models", "HF-Cache", "home", "homes", "Nikos Stuff", "Trevs Lake")
    ]
    mount_lines.append(
        f"/dev/disk4s2 on {vols / 'IB Gateway 10.52'} (hfs, local, nodev, nosuid, read-only, noowners, nobrowse)"
    )
    mount_output = "\n".join(mount_lines) + "\n"

    parsed = parse_mount_table(mount_output)
    assert parsed[str(vols / "Nikos Stuff")]["fs_type"] == "smbfs"
    assert parsed[str(vols / "IB Gateway 10.52")]["fs_type"] == "hfs"

    diskutil_calls: list[list[str]] = []

    def fake_cmd(cmd: list[str], timeout: float) -> tuple[int, str, str]:
        if cmd[0] == "/sbin/mount":
            return 0, mount_output, ""
        diskutil_calls.append(cmd)
        return 1, "", "should never be called for smbfs/hfs"

    monitor = FakeMonitor()
    sleeps: list[float] = []
    ripper = AutoRipper(
        volumes_dir=vols,
        nas_root=tmp_path / "nas",
        cache_dir=tmp_path / "cache",
        logs_dir=tmp_path / "logs",
        state_path=tmp_path / "data" / "state.json",
        global_lock_path=tmp_path / "data" / "global.lock",
        locks_dir=tmp_path / "data" / "locks",
        monitor=monitor,  # type: ignore[arg-type]
        catalog_store=_offline_catalog(tmp_path),
        run_cmd=fake_cmd,
        sleep_fn=lambda s: sleeps.append(s),
    )

    res = ripper.scan_once(dry_run=False)
    assert diskutil_calls == []
    assert sleeps == []
    assert monitor.snapshot_calls == 0
    assert monitor.started == []
    assert res["optical_candidates_count"] == 0
    reasons = {d["volume_name"]: d["reason"] for d in res["decisions"]}
    assert reasons["Media"] == "network_share:smbfs"
    assert reasons["Nikos Stuff"] == "network_share:smbfs"
    assert reasons["IB Gateway 10.52"] == "rejected_non_optical_fs:hfs"


def test_fast_readiness_settling_under_3s_and_legacy_debounce_migration(tmp_path: Path) -> None:
    """Already-settled disc launches after smart 2.0s stability check (< 3s) and legacy 9.0s state migrates."""
    vols = tmp_path / "Volumes"
    nas = tmp_path / "nas"
    (nas / "Movies 4K").mkdir(parents=True)
    disc_vol = vols / "HEAT_UHD"
    (disc_vol / "BDMV").mkdir(parents=True)

    # Seed legacy v1 state file with old 9.0s fixed debounce
    state_path = tmp_path / "data" / "state.json"
    state_path.parent.mkdir(parents=True)
    state_path.write_text(json.dumps({"version": 1, "enabled": True, "debounce_seconds": 9.0}), encoding="utf-8")

    monitor = FakeMonitor(
        drives=[
            {
                "drive_num": 1,
                "disk_id": "disk6",
                "device": "disc:0",
                "volume_name": "HEAT_UHD",
                "optical_free": True,
                "active_rip": None,
            }
        ]
    )
    sleeps: list[float] = []
    ripper = AutoRipper(
        volumes_dir=vols,
        nas_root=nas,
        cache_dir=tmp_path / "cache",
        logs_dir=tmp_path / "logs",
        state_path=state_path,
        global_lock_path=tmp_path / "data" / "global.lock",
        locks_dir=tmp_path / "data" / "locks",
        monitor=monitor,  # type: ignore[arg-type]
        catalog_store=_offline_catalog(tmp_path),
        run_cmd=lambda cmd, t: (0, f"/dev/disk6 on {disc_vol} (udf, local, read-only)\n", "")
        if cmd[0] == "/sbin/mount"
        else (0, DISKUTIL_BD_UHD, ""),
        sleep_fn=lambda s: sleeps.append(s),
    )

    res = ripper.scan_once(dry_run=False)
    assert sleeps == [DEFAULT_DEBOUNCE_SECONDS]
    assert sum(sleeps) < 3.0
    assert monitor.snapshot_calls == 1
    assert len(monitor.started) == 1
    assert any(d["action"] == "launched" for d in res["decisions"])

    # Verify migrated state persisted with v2 and 2.0s default
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["version"] == 2
    assert saved["debounce_seconds"] == DEFAULT_DEBOUNCE_SECONDS


def test_unsettled_usb_flash_exits_poll_immediately_without_launching(tmp_path: Path) -> None:
    """If WatchPaths fires for a USB flash drive before mount settles, polling stops as soon as it resolves non-optical."""
    vols = tmp_path / "Volumes"
    usb = vols / "SANDISK_USB"
    usb.mkdir(parents=True)

    calls = {"diskutil": 0}

    def fake_cmd(cmd: list[str], timeout: float) -> tuple[int, str, str]:
        if cmd[0] == "/sbin/mount":
            return 0, "", ""
        if cmd[0] == "diskutil":
            calls["diskutil"] += 1
            if calls["diskutil"] == 1:
                return 1, "", "Could not find disk"
            return 0, DISKUTIL_USB_FLASH, ""
        return 1, "", "unsupported"

    monitor = FakeMonitor()
    sleeps: list[float] = []
    ripper = AutoRipper(
        volumes_dir=vols,
        nas_root=tmp_path / "nas",
        cache_dir=tmp_path / "cache",
        logs_dir=tmp_path / "logs",
        state_path=tmp_path / "data" / "state.json",
        global_lock_path=tmp_path / "data" / "global.lock",
        locks_dir=tmp_path / "data" / "locks",
        monitor=monitor,  # type: ignore[arg-type]
        catalog_store=_offline_catalog(tmp_path),
        run_cmd=fake_cmd,
        sleep_fn=lambda s: sleeps.append(s),
        settle_poll_seconds=0.5,
        settle_max_seconds=15.0,
    )

    res = ripper.scan_once(dry_run=False)
    assert calls["diskutil"] == 2
    assert sleeps == [0.5]
    assert monitor.snapshot_calls == 0
    assert monitor.started == []
    assert any(d["volume_name"] == "SANDISK_USB" and d["reason"] == "rejected_non_optical_hardware" for d in res["decisions"])


