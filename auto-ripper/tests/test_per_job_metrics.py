"""Tests for per-job process ownership, staging metrics, rolling MB/s, and stall isolation."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import drive_monitor
from drive_monitor import DriveMonitor, parse_ps_processes


def _write_sized_file(path: Path, size_bytes: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        if size_bytes > 0:
            fh.seek(size_bytes - 1)
            fh.write(b"\0")


def test_parse_ps_never_steals_sibling_makemkv_or_staging_when_cli_device_collides() -> None:
    """Reproduce Deadpool (ffmpeg verify) + Annihilation (makemkvcon) both launched with --device disc:1."""
    ps_out = "\n".join(
        [
            "  501 testuser 7010 1 37:10 /bin/bash /Users/testuser/burndvd-makemkv/bin/burndvd --internal-pty-run /Users/testuser/logs/burndvd-deadpool.log /usr/bin/caffeinate -dimsu /usr/bin/python3 ripqueue.py --state /tmp/state-deadpool.json --device disc:1 --expected-volume DEADPOOL",
            "  501 testuser 7014 7010 37:10 /usr/bin/script -q -F /Users/testuser/logs/burndvd-deadpool.log /usr/bin/caffeinate -dimsu /usr/bin/python3 ripqueue.py --state /tmp/state-deadpool.json --device disc:1 --expected-volume DEADPOOL",
            "  501 testuser 7015 7014 37:07 /usr/bin/python3 /Users/testuser/burndvd-makemkv/src/burndvd/cli/ripqueue.py --queue /tmp/queue-deadpool.csv --state /tmp/state-deadpool.json --device disc:1 --verify --expected-volume DEADPOOL",
            "  501 testuser 41884 7015 05:28 /opt/homebrew/bin/ffmpeg -nostdin -v error -i /tmp/staging/1796074411-7015/Deadpool_t01.mkv -f null -",
            "  501 testuser 54964 1 29:30 /bin/bash /Users/testuser/burndvd-makemkv/bin/burndvd --internal-pty-run /Users/testuser/logs/burndvd-annihilation.log /usr/bin/caffeinate -dimsu /usr/bin/python3 ripqueue.py --state /tmp/state-annihilation.json --device disc:1 --expected-volume ANNIHILATION",
            "  501 testuser 54969 54964 29:30 /usr/bin/script -q -F /Users/testuser/logs/burndvd-annihilation.log /usr/bin/caffeinate -dimsu /usr/bin/python3 ripqueue.py --state /tmp/state-annihilation.json --device disc:1 --expected-volume ANNIHILATION",
            "  501 testuser 54970 54969 29:27 /usr/bin/python3 /Users/testuser/burndvd-makemkv/src/burndvd/cli/ripqueue.py --queue /tmp/queue-annihilation.csv --state /tmp/state-annihilation.json --device disc:1 --verify --expected-volume ANNIHILATION",
            "  501 testuser 78199 54970 26:29 /Applications/MakeMKV.app/Contents/MacOS/makemkvcon -r --progress=-same --noscan --cache=1024 --minlength=120 mkv disc:1 0 /tmp/staging/1796075014-54970",
        ]
    )

    rips = {r["pid"]: r for r in parse_ps_processes(ps_out, target_user="testuser")}
    assert set(rips.keys()) == {7015, 54970}

    deadpool = rips[7015]
    annihilation = rips[54970]

    assert deadpool["makemkv_pid"] is None
    assert deadpool["makemkv_device"] is None
    assert deadpool["post_process"] == "ffmpeg"
    assert deadpool["post_process_pid"] == 41884
    assert deadpool["staging_dir"] == "/tmp/staging/1796074411-7015"
    assert deadpool["log_name"] == "burndvd-deadpool.log"

    assert annihilation["makemkv_pid"] == 78199
    assert annihilation["makemkv_device"] == "disc:1"
    assert annihilation["post_process"] is None
    assert annihilation["staging_dir"] == "/tmp/staging/1796075014-54970"
    assert annihilation["log_name"] == "burndvd-annihilation.log"


def test_parse_ps_script_q_f_isolates_logs_without_state_arg() -> None:
    """Two jobs sharing --device disc:1 without --state must still resolve their own log via script -q -F ancestor."""
    ps_out = "\n".join(
        [
            "  501 testuser 1001 1 10:00 /usr/bin/script -q -F /tmp/logs/burndvd-alpha.log /usr/bin/python3 ripqueue.py --device disc:1",
            "  501 testuser 1002 1001 10:00 /usr/bin/python3 /opt/burndvd/ripqueue.py --device disc:1 --expected-volume ALPHA",
            "  501 testuser 2001 1 08:00 /usr/bin/script -q -F /tmp/logs/burndvd-beta.log /usr/bin/python3 ripqueue.py --device disc:1",
            "  501 testuser 2002 2001 08:00 /usr/bin/python3 /opt/burndvd/ripqueue.py --device disc:1 --expected-volume BETA",
        ]
    )
    rips = {r["pid"]: r for r in parse_ps_processes(ps_out, target_user="testuser")}
    assert rips[1002]["log_path"] == "/tmp/logs/burndvd-alpha.log"
    assert rips[2002]["log_path"] == "/tmp/logs/burndvd-beta.log"


def test_two_concurrent_rips_report_independent_rates_and_stall_times(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two simultaneous rips: Job A grows at 25 MB/s while Job B stalls for 45s then resumes at 12 MB/s."""
    logs_dir = tmp_path / "logs"
    cache_dir = tmp_path / "cache"
    logs_dir.mkdir()
    cache_dir.mkdir()

    stage_a = cache_dir / "staging" / "1796074411-7015"
    stage_b = cache_dir / "staging" / "1796075014-54970"
    stage_a.mkdir(parents=True)
    stage_b.mkdir(parents=True)
    (stage_a / ".ignore").write_text("ignore\n", encoding="utf-8")
    (stage_b / ".ignore").write_text("ignore\n", encoding="utf-8")

    file_a = stage_a / "Deadpool_t01.mkv"
    file_b = stage_b / "Annihilation_t00.mkv"
    _write_sized_file(file_a, 1_000_000_000)  # 1.00 GB
    _write_sized_file(file_b, 2_000_000_000)  # 2.00 GB

    log_a = logs_dir / "burndvd-deadpool-20261130T133257-30584e.log"
    log_b = logs_dir / "burndvd-annihilation-20261130T134037-810a15.log"
    log_a.write_text(
        f"  Disc label: Deadpool\n"
        f"  staging: {stage_a}\n"
        f"[######------------------------]  20.0%  el 05m00s  ETA 20m00s  14:00:00  Saving all titles to MKV files\n",
        encoding="utf-8",
    )
    log_b.write_text(
        f"  Disc label: Annihilation\n"
        f"  staging: {stage_b}\n"
        f"[#########---------------------]  30.0%  el 08m00s  ETA 18m00s  14:00:00  Saving all titles to MKV files\n",
        encoding="utf-8",
    )

    ps_out = "\n".join(
        [
            f"  501 testuser 7014 1 10:00 /usr/bin/script -q -F {log_a} /usr/bin/python3 ripqueue.py",
            f"  501 testuser 7015 7014 10:00 /usr/bin/python3 /opt/burndvd/ripqueue.py --state {cache_dir}/state-a.json --device disc:1 --expected-volume DEADPOOL",
            f"  501 testuser 7100 7015 09:00 /Applications/MakeMKV.app/Contents/MacOS/makemkvcon -r --progress=-same mkv disc:0 1 {stage_a}",
            f"  501 testuser 54969 1 08:00 /usr/bin/script -q -F {log_b} /usr/bin/python3 ripqueue.py",
            f"  501 testuser 54970 54969 08:00 /usr/bin/python3 /opt/burndvd/ripqueue.py --state {cache_dir}/state-b.json --device disc:1 --expected-volume ANNIHILATION",
            f"  501 testuser 78199 54970 07:00 /Applications/MakeMKV.app/Contents/MacOS/makemkvcon -r --progress=-same mkv disc:1 0 {stage_b}",
        ]
    )

    fake_mono = [1000.0]
    monkeypatch.setattr(drive_monitor.time, "monotonic", lambda: fake_mono[0])

    def fake_run(cmd: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
        if cmd and cmd[0] == "/bin/ps":
            return 0, ps_out, ""
        return 0, "", ""

    mon = DriveMonitor(
        logs_dir=logs_dir,
        cache_dir=cache_dir,
        nas_root=tmp_path / "nas",
        burndvd_root=tmp_path / "burndvd",
        cmd_runner=fake_run,
        owner_user="testuser",
    )

    # Poll 1 (t=1000): establishes per-job baseline
    rips_1 = {r["pid"]: r for r in mon.get_active_rips()}
    assert rips_1[7015]["staging_dir"] == str(stage_a)
    assert rips_1[54970]["staging_dir"] == str(stage_b)
    assert rips_1[7015]["progress"]["staging_gb"] == 1.0
    assert rips_1[54970]["progress"]["staging_gb"] == 2.0
    assert rips_1[7015]["progress"]["throughput_mbs"] is None
    assert rips_1[54970]["progress"]["throughput_mbs"] is None
    assert rips_1[7015]["progress"]["stall_seconds"] == 0
    assert rips_1[54970]["progress"]["stall_seconds"] == 0

    # Poll 2 (t=1010, +10s): Job A grows +250 MB (25.0 MB/s), Job B grows +120 MB (12.0 MB/s)
    fake_mono[0] = 1010.0
    _write_sized_file(file_a, 1_250_000_000)
    _write_sized_file(file_b, 2_120_000_000)
    rips_2 = {r["pid"]: r for r in mon.get_active_rips()}
    assert rips_2[7015]["progress"]["throughput_mbs"] == 25.0
    assert rips_2[7015]["progress"]["stall_seconds"] == 0
    assert rips_2[54970]["progress"]["throughput_mbs"] == 12.0
    assert rips_2[54970]["progress"]["stall_seconds"] == 0

    # Poll 3 (t=1055, +45s): Job A keeps growing at 25 MB/s (+1125 MB), Job B stalls completely
    # Even if Job B's log mtime is fresh (heartbeat clock line), byte-stall MUST report 45s!
    fake_mono[0] = 1055.0
    _write_sized_file(file_a, 2_375_000_000)
    os.utime(log_b, None)
    rips_3 = {r["pid"]: r for r in mon.get_active_rips()}
    assert rips_3[7015]["progress"]["throughput_mbs"] == 25.0
    assert rips_3[7015]["progress"]["stall_seconds"] == 0
    assert rips_3[54970]["progress"]["throughput_mbs"] == 0.0
    assert rips_3[54970]["progress"]["stall_seconds"] == 45

    # Poll 4 (t=1065, +10s): Job A slows to 15 MB/s, Job B recovers at 12 MB/s -> stall resets to 0
    fake_mono[0] = 1065.0
    _write_sized_file(file_a, 2_525_000_000)
    _write_sized_file(file_b, 2_240_000_000)
    rips_4 = {r["pid"]: r for r in mon.get_active_rips()}
    assert rips_4[7015]["progress"]["throughput_mbs"] == 15.0
    assert rips_4[7015]["progress"]["stall_seconds"] == 0
    assert rips_4[54970]["progress"]["throughput_mbs"] == 12.0
    assert rips_4[54970]["progress"]["stall_seconds"] == 0


def test_post_optical_verifying_job_keeps_own_staging_gb_and_never_copies_sibling_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When Job A is verifying (ffmpeg, optical_free) and Job B is ripping on the same CLI --device, rates never leak."""
    logs_dir = tmp_path / "logs"
    cache_dir = tmp_path / "cache"
    logs_dir.mkdir()
    cache_dir.mkdir()

    stage_a = cache_dir / "staging" / "1796074411-7015"
    stage_b = cache_dir / "staging" / "1796075014-54970"
    _write_sized_file(stage_a / "Deadpool_t01.mkv", 42_950_000_000)  # sparse 42.95 GB
    _write_sized_file(stage_b / "Annihilation_t00.mkv", 36_000_000_000)  # sparse 36.00 GB

    log_a = logs_dir / "burndvd-deadpool.log"
    log_b = logs_dir / "burndvd-annihilation.log"
    log_a.write_text(
        f"  Disc label: Deadpool\n"
        f"  staging: {stage_a}\n"
        f"[##############################] 100.0%  el 31m40s  ETA 0m00s  14:05:12  Saving all titles to MKV files\n"
        f"  Optical drive ejected & unlocked — ready for the next disc while verify/NAS finishes in background.\n",
        encoding="utf-8",
    )
    log_b.write_text(
        f"  Disc label: Annihilation\n"
        f"  staging: {stage_b}\n"
        f"[######################--------]  74.1%  el 26m29s  ETA 9m16s  14:10:03  Saving all titles to MKV files\n",
        encoding="utf-8",
    )

    ps_out = "\n".join(
        [
            f"  501 testuser 7014 1 37:07 /usr/bin/script -q -F {log_a} /usr/bin/python3 ripqueue.py",
            f"  501 testuser 7015 7014 37:07 /usr/bin/python3 /opt/burndvd/ripqueue.py --state {cache_dir}/state-a.json --device disc:1 --expected-volume DEADPOOL",
            f"  501 testuser 41884 7015 05:28 /opt/homebrew/bin/ffmpeg -nostdin -v error -i {stage_a}/Deadpool_t01.mkv -f null -",
            f"  501 testuser 54969 1 29:27 /usr/bin/script -q -F {log_b} /usr/bin/python3 ripqueue.py",
            f"  501 testuser 54970 54969 29:27 /usr/bin/python3 /opt/burndvd/ripqueue.py --state {cache_dir}/state-b.json --device disc:1 --expected-volume ANNIHILATION",
            f"  501 testuser 78199 54970 26:29 /Applications/MakeMKV.app/Contents/MacOS/makemkvcon -r --progress=-same mkv disc:1 0 {stage_b}",
        ]
    )

    fake_mono = [2000.0]
    monkeypatch.setattr(drive_monitor.time, "monotonic", lambda: fake_mono[0])

    mon = DriveMonitor(
        logs_dir=logs_dir,
        cache_dir=cache_dir,
        nas_root=tmp_path / "nas",
        burndvd_root=tmp_path / "burndvd",
        cmd_runner=lambda cmd, timeout=10.0: (0, ps_out, "") if cmd and cmd[0] == "/bin/ps" else (0, "", ""),
        owner_user="testuser",
    )

    mon.get_active_rips()
    fake_mono[0] = 2010.0
    _write_sized_file(stage_b / "Annihilation_t00.mkv", 36_250_000_000)  # +250 MB in 10s = 25.0 MB/s

    rips = {r["pid"]: r for r in mon.get_active_rips()}
    deadpool = rips[7015]
    annihilation = rips[54970]

    assert deadpool["makemkv_pid"] is None
    assert deadpool["optical_free"] is True
    assert deadpool["staging_dir"] == str(stage_a)
    assert deadpool["progress"]["staging_gb"] == 42.95
    assert deadpool["progress"]["throughput_mbs"] is None
    assert deadpool["progress"]["stall_seconds"] == 0

    assert annihilation["makemkv_pid"] == 78199
    assert annihilation["optical_free"] is False
    assert annihilation["staging_dir"] == str(stage_b)
    assert annihilation["progress"]["staging_gb"] == 36.25
    assert annihilation["progress"]["throughput_mbs"] == 25.0
    assert annihilation["progress"]["stall_seconds"] == 0


def test_staging_metrics_ignores_dotfiles_like_ignore_marker(tmp_path: Path) -> None:
    """A staging dir with only .ignore must report 0 GB and 0s stall (no false stall before MKV creation)."""
    stage = tmp_path / "1796075014-9999"
    stage.mkdir()
    (stage / ".ignore").write_text("20 bytes marker.....", encoding="utf-8")

    mon = DriveMonitor(
        logs_dir=tmp_path / "logs",
        cache_dir=tmp_path / "cache",
        nas_root=tmp_path / "nas",
        burndvd_root=tmp_path / "burndvd",
    )
    gb1, mbs1, stall1 = mon._get_staging_metrics(str(stage), job_key=9999, now_mono=100.0)
    gb2, mbs2, stall2 = mon._get_staging_metrics(str(stage), job_key=9999, now_mono=160.0)
    assert gb1 == 0.0 and gb2 == 0.0
    assert mbs1 is None and mbs2 == 0.0
    assert stall1 == 0 and stall2 == 0
