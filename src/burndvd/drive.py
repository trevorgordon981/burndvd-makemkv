"""Optical drive enumeration, slim-tray safety guard, unmount/eject/respin, and key expiry."""

from __future__ import annotations

import contextlib
import contextvars
import fcntl
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from burndvd.config import (
    C,
    DEFAULT_MAKEMKVCON,
    DISKUTIL_BIN,
    DRUTIL_BIN,
    MOUNT_BIN,
    PROBE_COOLDOWN_S,
)

DRUTIL_DRIVE_ENV = "BURNDVD_DRUTIL_DRIVE"
DRIVE_DEVICE_ENV = "BURNDVD_DRIVE_DEVICE"
DRIVE_SERIAL_ENV = "BURNDVD_DRIVE_SERIAL"
DRIVE_USB_SERIAL_ENV = "BURNDVD_USB_SERIAL"
DRIVE_CLAIM_ENV = "BURNDVD_DRIVE_CLAIM"
IDENTITY_MAP_ENV = "BURNDVD_IDENTITY_MAP"
_USB_BRIDGE_SERIAL_RE = re.compile(r"^00[0-9A-Fa-f]{10,14}$")

_SLIM_TRAY_DRIVE_RE = re.compile(
    r"\b(?:BU\d+N|BP\d+NB\d+|WP\d+NB\d+|SLIM)\b", re.IGNORECASE
)
_DEVICE_NODE_RE = re.compile(r"^(?:/dev/)?r?(disk\d+)$")
_DRUTIL_LIST_LINE_RE = re.compile(r"^\s*(\d+)\s+\S")
_RIPQUEUE_PROC_RE = re.compile(r"(?:ripqueue\.py|burndvd-queue)\b")
_DEVICE_ARG_RE = re.compile(r"--device(?:=|\s+)disc:(\d+)\b")
_STATE_ARG_RE = re.compile(r"--state(?:=|\s+)(\S+)")
_MAKEMKV_PROC_RE = re.compile(r"\bmakemkvcon\b")
_MAKEMKV_DISC_RE = re.compile(r"\b(?:info|mkv)\s+disc:(\d+)\b")
_DUMMY_KEYCHECK_DISC_IDX = 9999


class DriveSlotConflictError(RuntimeError):
    """Raised when a MakeMKV `disc:N` slot belongs to another busy/foreign drive."""


class ResolvedMakemkvDevice(str):
    """`str` subclass carrying resolved MakeMKV `DRV:` physical drive identity."""

    device_node: str | None
    serial: str | None
    verified: bool
    requested_device: str | None

    def __new__(
        cls,
        device: str,
        *,
        device_node: str | None = None,
        serial: str | None = None,
        verified: bool = False,
        requested_device: str | None = None,
    ):
        obj = super().__new__(cls, device)
        obj.device_node = _normalize_device_node(device_node)
        obj.serial = _normalize_drive_serial(serial)
        obj.verified = bool(verified)
        obj.requested_device = requested_device if isinstance(requested_device, str) and requested_device else None
        return obj


def _normalize_drive_serial(serial: str | None) -> str | None:
    """Normalize a hardware drive serial to stripped uppercase, or None if blank."""
    if not isinstance(serial, str):
        return None
    cleaned = serial.strip()
    return cleaned.upper() if cleaned else None


def _normalize_volume_label(vol: str | None) -> str:
    """Normalize a disc volume label across macOS/MakeMKV punctuation differences.

    macOS `diskutil` often drops hyphens/punctuation that MakeMKV keeps
    (e.g. ``Naruto Shippuden 159 165`` vs ``Naruto Shippuden 159 - 165``).
    """
    if not isinstance(vol, str):
        return ""
    return re.sub(r"[^a-z0-9]+", " ", vol.casefold()).strip()


def _resolved_device_from_row(
    row: dict,
    *,
    verified: bool = False,
    requested_device: str | None = None,
) -> ResolvedMakemkvDevice:
    """Build a `ResolvedMakemkvDevice` carrying slot, normalized node, and normalized serial."""
    return ResolvedMakemkvDevice(
        f"disc:{row['index']}",
        device_node=row.get("device_node"),
        serial=row.get("serial"),
        verified=verified,
        requested_device=requested_device,
    )


def _disc_lock_dir(lock_dir: Path | None = None) -> Path:
    if lock_dir is not None:
        return Path(lock_dir)
    env_dir = os.environ.get("BURNDVD_LOCK_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".cache" / "burndvd" / "locks"


_HELD_SLOT_LOCKS_VAR: contextvars.ContextVar[dict[Path, list] | None] = (
    contextvars.ContextVar("burndvd_held_slot_locks", default=None)
)
_SESSION_DRIVE_CACHE_VAR: contextvars.ContextVar[dict[tuple, dict] | None] = (
    contextvars.ContextVar("burndvd_session_drive_cache", default=None)
)


@contextlib.contextmanager
def slot_lock_scope():
    """Isolate re-entrant `disc_slot_lock` ownership and verified binding cache to a session."""
    lock_token = _HELD_SLOT_LOCKS_VAR.set({})
    cache_token = _SESSION_DRIVE_CACHE_VAR.set({})
    try:
        yield
    finally:
        _SESSION_DRIVE_CACHE_VAR.reset(cache_token)
        _HELD_SLOT_LOCKS_VAR.reset(lock_token)


def invalidate_resolved_device_cache(
    *,
    slot: str | None = None,
    lock_keys: set[Path] | frozenset[Path] | list[Path] | tuple[Path, ...] | None = None,
    device_node: str | None = None,
    drive_serial: str | None = None,
) -> None:
    """Invalidate cached verified MakeMKV drive bindings in the current lock scope."""
    cache = _SESSION_DRIVE_CACHE_VAR.get()
    if not cache:
        return
    if (
        slot is None
        and lock_keys is None
        and device_node is None
        and drive_serial is None
    ):
        cache.clear()
        return

    norm_node = _normalize_device_node(device_node)
    norm_serial = _normalize_drive_serial(drive_serial)
    key_set = {Path(k).resolve() for k in lock_keys} if lock_keys is not None else None
    to_remove = []
    for cache_key, entry in list(cache.items()):
        resolved = entry.get("resolved")
        entry_locks = entry.get("lock_keys") or frozenset()
        matched = False
        if slot is not None and (
            str(resolved) == slot or entry.get("requested_device") == slot
        ):
            matched = True
        if key_set is not None and bool(entry_locks & key_set):
            matched = True
        if norm_node is not None and (
            entry.get("exp_node") == norm_node
            or getattr(resolved, "device_node", None) == norm_node
        ):
            matched = True
        if norm_serial is not None and (
            entry.get("exp_serial") == norm_serial
            or getattr(resolved, "serial", None) == norm_serial
        ):
            matched = True
        if matched:
            to_remove.append(cache_key)
    for cache_key in to_remove:
        cache.pop(cache_key, None)


def _required_held_lock_keys(
    resolved: ResolvedMakemkvDevice,
    *,
    exp_node: str | None,
    exp_serial: str | None,
    lock_dir: Path,
) -> frozenset[Path] | None:
    """Return canonical lock paths that must be held to trust/cache `resolved`, or None."""
    idx = _disc_selector_index(str(resolved))
    if idx is None:
        return None
    keys: set[Path] = {(lock_dir / f"disc-{idx}.lock").resolve()}
    if exp_node:
        dev_slug = exp_node.removeprefix("/dev/")
        keys.add((lock_dir / f"dev-{dev_slug}.lock").resolve())
        if resolved.device_node and resolved.device_node != exp_node:
            res_slug = resolved.device_node.removeprefix("/dev/")
            keys.add((lock_dir / f"dev-{res_slug}.lock").resolve())
    if exp_serial:
        serial_slug = _sanitize_lock_slug(exp_serial)
        if serial_slug:
            keys.add((lock_dir / f"serial-{serial_slug}.lock").resolve())
    return frozenset(keys)


def _lock_keys_actively_held(lock_keys: frozenset[Path]) -> bool:
    """Return True iff every lock path in `lock_keys` is currently held in this scope."""
    if not lock_keys:
        return False
    held = _HELD_SLOT_LOCKS_VAR.get()
    if not held:
        return False
    for key in lock_keys:
        entry = held.get(key)
        if entry is None or entry[1] <= 0:
            return False
    return True


def _store_cached_resolved_device(
    cache_key: tuple,
    resolved: ResolvedMakemkvDevice,
    *,
    requested_device: str,
    exp_node: str | None,
    exp_serial: str | None,
    lock_dir: Path,
    lock_keys: frozenset[Path] | None = None,
    preserve_existing_locks: bool = False,
) -> bool:
    """Cache a positively verified `ResolvedMakemkvDevice` when its lock is actively held."""
    if not isinstance(resolved, ResolvedMakemkvDevice) or not resolved.verified:
        return False
    cache = _SESSION_DRIVE_CACHE_VAR.get()
    if cache is None:
        return False
    required = _required_held_lock_keys(
        resolved, exp_node=exp_node, exp_serial=exp_serial, lock_dir=lock_dir
    )
    if required is None:
        return False
    effective_keys = frozenset(lock_keys | required) if lock_keys else required
    if not _lock_keys_actively_held(effective_keys):
        return False
    if preserve_existing_locks:
        existing = cache.get(cache_key)
        if (
            existing is not None
            and existing.get("resolved") == resolved
            and getattr(existing.get("resolved"), "device_node", None) == resolved.device_node
            and getattr(existing.get("resolved"), "serial", None) == resolved.serial
            and _lock_keys_actively_held(existing.get("lock_keys") or frozenset())
        ):
            return True
    cache[cache_key] = {
        "requested_device": requested_device,
        "exp_node": exp_node,
        "exp_serial": exp_serial,
        "resolved": resolved,
        "lock_keys": effective_keys,
    }
    return True


def _drive_claims_dir(claim_dir: Path | None = None) -> Path:
    if claim_dir is not None:
        return Path(claim_dir)
    env_dir = os.environ.get("BURNDVD_CLAIM_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".cache" / "burndvd" / "drive-claims"


def drive_identity_map_path(map_path: str | Path | None = None) -> Path:
    if map_path is not None:
        return Path(map_path)
    env_path = os.environ.get(IDENTITY_MAP_ENV, "").strip()
    if env_path:
        return Path(env_path)
    return Path.home() / ".cache" / "burndvd" / "drive-identity-map.json"


def _looks_like_usb_bridge_serial(serial: str | None) -> bool:
    if not isinstance(serial, str):
        return False
    return bool(_USB_BRIDGE_SERIAL_RE.fullmatch(serial.strip()))


def load_drive_identity_map(map_path: str | Path | None = None) -> list[dict[str, object]]:
    """Load persisted drive identity entries `{optical_serial, usb_serial, bsd_name, makemkv_slot, ...}`."""
    path = drive_identity_map_path(map_path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return []
    if isinstance(raw, dict):
        entries = raw.get("entries")
        if isinstance(entries, list):
            return [dict(e) for e in entries if isinstance(e, dict)]
    elif isinstance(raw, list):
        return [dict(e) for e in raw if isinstance(e, dict)]
    return []


def update_drive_identity_map(
    updates: list[dict[str, object]],
    *,
    map_path: str | Path | None = None,
) -> list[dict[str, object]]:
    """Atomically merge-update `~/.cache/burndvd/drive-identity-map.json` with mode 0600."""
    if not updates:
        return load_drive_identity_map(map_path)
    path = drive_identity_map_path(map_path)
    existing = load_drive_identity_map(path)
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    for upd in updates:
        if not isinstance(upd, dict):
            continue
        opt_ser = _normalize_drive_serial(str(upd.get("optical_serial") or ""))
        usb_ser = _normalize_drive_serial(str(upd.get("usb_serial") or ""))
        raw_bsd = str(upd.get("bsd_name") or upd.get("device_node") or "").strip()
        norm_dev = _normalize_device_node(raw_bsd)
        bsd_name = norm_dev.removeprefix("/dev/") if norm_dev else None
        slot_raw = str(upd.get("makemkv_slot") or "").strip()
        slot_idx = _disc_selector_index(slot_raw) if slot_raw else None
        slot = f"disc:{slot_idx}" if slot_idx is not None else None
        vol = str(upd.get("volume") or "").strip() or None

        if not (opt_ser or usb_ser or bsd_name):
            continue

        matched_entry = None
        if opt_ser:
            for e in existing:
                if _normalize_drive_serial(str(e.get("optical_serial") or "")) == opt_ser:
                    matched_entry = e
                    break
        if matched_entry is None and usb_ser:
            for e in existing:
                if _normalize_drive_serial(str(e.get("usb_serial") or "")) == usb_ser:
                    e_opt = _normalize_drive_serial(str(e.get("optical_serial") or ""))
                    if not (opt_ser and e_opt and e_opt != opt_ser):
                        matched_entry = e
                        break
        if matched_entry is None and bsd_name:
            for e in existing:
                if str(e.get("bsd_name") or "").strip() == bsd_name:
                    e_opt = _normalize_drive_serial(str(e.get("optical_serial") or ""))
                    e_usb = _normalize_drive_serial(str(e.get("usb_serial") or ""))
                    if not (opt_ser and e_opt and e_opt != opt_ser) and not (usb_ser and e_usb and e_usb != usb_ser):
                        matched_entry = e
                        break

        if matched_entry is None:
            matched_entry = {}
            existing.append(matched_entry)

        if opt_ser:
            matched_entry["optical_serial"] = opt_ser
        if usb_ser:
            matched_entry["usb_serial"] = usb_ser
        if bsd_name:
            for other in existing:
                if other is not matched_entry and other.get("bsd_name") == bsd_name:
                    other["bsd_name"] = None
                    other["device_node"] = None
            matched_entry["bsd_name"] = bsd_name
            matched_entry["device_node"] = f"/dev/{bsd_name}"
        if slot:
            for other in existing:
                if other is not matched_entry and other.get("makemkv_slot") == slot:
                    other["makemkv_slot"] = None
            matched_entry["makemkv_slot"] = slot
        if vol:
            matched_entry["volume"] = vol
        matched_entry["updated_at"] = str(upd.get("updated_at") or now_iso)

    payload = {
        "version": 1,
        "updated_at": now_iso,
        "entries": existing,
    }
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return existing


def _lookup_optical_serial_from_identity_map(
    *,
    usb_serial: str | None = None,
    device_node: str | None = None,
    map_path: str | Path | None = None,
) -> str | None:
    entries = load_drive_identity_map(map_path)
    if not entries:
        return None
    norm_usb = _normalize_drive_serial(usb_serial)
    norm_dev = _normalize_device_node(device_node)
    bsd_name = norm_dev.removeprefix("/dev/") if norm_dev else None
    if norm_usb:
        for e in entries:
            if _normalize_drive_serial(str(e.get("usb_serial") or "")) == norm_usb:
                opt = _normalize_drive_serial(str(e.get("optical_serial") or ""))
                if opt:
                    return opt
    if bsd_name:
        for e in entries:
            if str(e.get("bsd_name") or "").strip() == bsd_name:
                opt = _normalize_drive_serial(str(e.get("optical_serial") or ""))
                if opt:
                    return opt
    return None


def _write_0600_text(path: Path, text: str) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (text.rstrip("\n") + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


@contextlib.contextmanager
def pid_drive_claim(
    device_spec: str,
    *,
    target=None,
    claim_dir: Path | None = None,
    device_node: str | None = None,
    drive_serial: str | None = None,
    usb_serial: str | None = None,
    volume: str | None = None,
    state_path: str | Path | None = None,
):
    """Maintain a live 0600 `pid-<pid>.claim/` directory under `~/.cache/burndvd/drive-claims/`.

    Ensures `--internal-pty-run` launches (which bypass the interactive wrapper claim)
    still publish live claim metadata containing the ACTUAL resolved `disc:K`, `/dev/diskN`,
    optical serial, USB serial, volume, and state path, and clean it up automatically.
    """
    idx = _disc_selector_index(str(device_spec))
    if idx is None:
        yield None
        return
    cdir = _drive_claims_dir(claim_dir)
    cpath = cdir / f"pid-{os.getpid()}.claim"
    _, exp_dev = _explicit_drive_target(target, device_node=device_node)
    res_dev = _normalize_device_node(getattr(device_spec, "device_node", None)) or exp_dev
    res_ser = _normalize_drive_serial(
        getattr(device_spec, "serial", None) or _explicit_drive_serial(target, drive_serial=drive_serial)
    )
    res_usb = _normalize_drive_serial(_explicit_usb_serial(target, usb_serial=usb_serial))
    if res_ser and _looks_like_usb_bridge_serial(res_ser) and not res_usb:
        res_usb = res_ser
        res_ser = _lookup_optical_serial_from_identity_map(usb_serial=res_usb, device_node=res_dev)
    res_vol = (
        str(volume).strip()
        if volume
        else (
            str(getattr(target, "expected_volume", "") or "").strip()
            if target is not None and not isinstance(target, str)
            else ""
        )
    )
    res_state = (
        str(state_path).strip()
        if state_path
        else (
            str(getattr(target, "state", "") or "").strip()
            if target is not None and not isinstance(target, str)
            else ""
        )
    )
    try:
        cdir.mkdir(parents=True, exist_ok=True)
        cpath.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(cpath, 0o700)
        except OSError:
            pass
        _write_0600_text(cpath / "pid", str(os.getpid()))
        _write_0600_text(cpath / "disc", str(idx))
        if res_dev:
            _write_0600_text(cpath / "dev", res_dev)
        if res_ser:
            _write_0600_text(cpath / "serial", res_ser)
        if res_usb:
            _write_0600_text(cpath / "usb_serial", res_usb)
        if res_vol:
            _write_0600_text(cpath / "volume", res_vol)
        if res_state:
            _write_0600_text(cpath / "state", res_state)
    except OSError:
        pass
    try:
        yield cpath
    finally:
        shutil.rmtree(cpath, ignore_errors=True)


def _has_foreign_slot_claim(
    slot_idx: int,
    *,
    exclude_device_node: str | None = None,
    exclude_serial: str | None = None,
    exclude_usb_serial: str | None = None,
    exclude_state: str | None = None,
    exclude_pid: int | None = None,
    claim_dir: Path | None = None,
) -> bool:
    """Fast filesystem-only check for a live foreign drive-claim conflicting with `slot_idx`."""
    cdir = _drive_claims_dir(claim_dir)
    if not cdir.is_dir():
        return False
    norm_excl_node = _normalize_device_node(exclude_device_node)
    excl_serial_cf = (exclude_serial or "").strip().casefold() or None
    excl_usb_cf = (exclude_usb_serial or "").strip().casefold() or None
    norm_excl_state = os.path.normpath(exclude_state) if exclude_state else None
    self_pids = {os.getpid()}
    ppid = os.getppid()
    if ppid > 1:
        self_pids.add(ppid)
    if exclude_pid is not None:
        self_pids.add(exclude_pid)

    try:
        entries = sorted(cdir.iterdir(), key=lambda p: p.name)
    except OSError:
        return False
    for entry in entries:
        if not entry.is_dir() or not entry.name.endswith(".claim"):
            continue
        pid_txt = _read_claim_text(entry / "pid")
        c_pid = int(pid_txt) if pid_txt.isdigit() else None
        if c_pid is None or not _pid_is_alive(c_pid):
            continue
        c_state = _read_claim_text(entry / "state")
        if c_state and is_state_drive_released(c_state):
            continue
        c_dev = _normalize_device_node(_read_claim_text(entry / "dev"))
        c_serial = _read_claim_text(entry / "serial")
        c_disc = _parse_disc_idx_text(_read_claim_text(entry / "disc"))

        stem = entry.name[: -len(".claim")]
        if stem.startswith("dev-") and c_dev is None:
            c_dev = _normalize_device_node(stem[len("dev-") :])
        elif stem.startswith("serial-") and not c_serial:
            c_serial = stem[len("serial-") :].strip()
        elif stem.startswith("disc-") and c_disc is None:
            c_disc = _parse_disc_idx_text(stem[len("disc-") :])

        is_self = False
        if (
            norm_excl_state
            and c_state
            and os.path.normpath(c_state) == norm_excl_state
        ):
            is_self = True
        if c_pid in self_pids:
            is_self = True
        if norm_excl_node and c_dev and c_dev == norm_excl_node:
            is_self = True
        c_usb_serial = _read_claim_text(entry / "usb_serial")
        if excl_serial_cf and c_serial and c_serial.casefold() == excl_serial_cf:
            is_self = True
        if excl_usb_cf and c_usb_serial and c_usb_serial.casefold() == excl_usb_cf:
            is_self = True
        if is_self:
            continue

        if c_disc == slot_idx and c_disc != _DUMMY_KEYCHECK_DISC_IDX:
            return True
    return False


def _lookup_cached_resolved_device(
    args,
    cache_key: tuple,
    *,
    exp_node: str | None,
    exp_serial: str | None,
    lock_dir: Path,
) -> ResolvedMakemkvDevice | None:
    """Return a cached verified `ResolvedMakemkvDevice` iff locks are held and conflict-free."""
    cache = _SESSION_DRIVE_CACHE_VAR.get()
    if not cache:
        return None
    entry = cache.get(cache_key)
    if entry is None:
        return None
    resolved = entry.get("resolved")
    if not isinstance(resolved, ResolvedMakemkvDevice) or not resolved.verified:
        cache.pop(cache_key, None)
        return None
    resolved_idx = _disc_selector_index(str(resolved))
    if resolved_idx is None:
        cache.pop(cache_key, None)
        return None
    required = _required_held_lock_keys(
        resolved, exp_node=exp_node, exp_serial=exp_serial, lock_dir=lock_dir
    )
    entry_locks = entry.get("lock_keys") or frozenset()
    if (
        required is None
        or not _lock_keys_actively_held(required)
        or not _lock_keys_actively_held(entry_locks)
    ):
        cache.pop(cache_key, None)
        return None
    if _has_foreign_slot_claim(
        resolved_idx,
        exclude_device_node=exp_node or resolved.device_node,
        exclude_serial=exp_serial or resolved.serial,
        exclude_state=getattr(args, "state", None) if not isinstance(args, str) else None,
        exclude_pid=os.getpid(),
    ):
        cache.pop(cache_key, None)
        return None
    return resolved


def _sanitize_lock_slug(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", (raw or "").strip()).strip("._-")


@contextlib.contextmanager
def disc_slot_lock(
    device_spec: str,
    *,
    lock_dir: Path | None = None,
    target=None,
    drive_device: str | None = None,
    drive_serial: str | None = None,
    resolved_device_node: str | None = None,
    resolved_serial: str | None = None,
):
    """Acquire exclusive non-blocking OS flocks for a MakeMKV `disc:N` slot and physical drive.

    Prevents concurrent `ripqueue` / `burndvd` sessions from targeting the same
    optical drive slot or physical drive simultaneously. Derives canonical lock
    keys from the resolved slot plus ALL known physical identity attributes
    (explicitly pinned and `DRV:`-resolved normalized device nodes and
    case-folded serials), acquired in deterministic sorted path order.
    Re-entrant within the same logical lock scope for already-held lock paths so
    nested `probe_disc` and `rip_disc` calls on the already-locked slot succeed
    without self-deadlock, while any other process, scope, or remapped slot
    locked by another opener raises `DriveSlotConflictError` immediately via
    `LOCK_EX | LOCK_NB`. Non-`disc:N` selectors (such as `iso:` or `file:`) are
    no-ops.
    """
    idx = _disc_selector_index(device_spec)
    if idx is None:
        yield None
        return
    base = _disc_lock_dir(lock_dir)
    base.mkdir(parents=True, exist_ok=True)
    slot_lock_path = base / f"disc-{idx}.lock"

    _, exp_dev = _explicit_drive_target(target, device_node=drive_device)
    exp_serial = _normalize_drive_serial(
        _explicit_drive_serial(target, drive_serial=drive_serial)
    )
    res_dev = _normalize_device_node(
        resolved_device_node or getattr(device_spec, "device_node", None)
    )
    res_serial = _normalize_drive_serial(
        resolved_serial or getattr(device_spec, "serial", None)
    )

    device_nodes = sorted({d for d in (exp_dev, res_dev) if d})
    serials = sorted({s for s in (exp_serial, res_serial) if s})

    lock_specs: list[tuple[str, Path]] = [(f"MakeMKV slot {device_spec}", slot_lock_path)]
    for dev in device_nodes:
        dev_slug = dev.removeprefix("/dev/")
        lock_specs.append((f"physical drive {dev}", base / f"dev-{dev_slug}.lock"))
    for ser in serials:
        serial_slug = _sanitize_lock_slug(ser)
        if serial_slug:
            lock_specs.append(
                (f"drive serial {ser}", base / f"serial-{serial_slug}.lock")
            )

    meta = f"pid={os.getpid()} slot={device_spec}"
    if device_nodes:
        meta += f" dev={','.join(device_nodes)}"
    if serials:
        meta += f" serial={','.join(serials)}"

    held = _HELD_SLOT_LOCKS_VAR.get()
    if held is None:
        held = {}
        _HELD_SLOT_LOCKS_VAR.set(held)
    cache = _SESSION_DRIVE_CACHE_VAR.get()
    if cache is None:
        cache = {}
        _SESSION_DRIVE_CACHE_VAR.set(cache)

    seen_keys: set[Path] = set()
    ordered_specs: list[tuple[Path, str, Path]] = []
    for label, path in sorted(lock_specs, key=lambda item: str(item[1].resolve())):
        key = path.resolve()
        if key in seen_keys:
            continue
        seen_keys.add(key)
        ordered_specs.append((key, label, path))

    acquired: list[Path] = []
    try:
        for key, label, lock_path in ordered_specs:
            entry = held.get(key)
            if entry is not None:
                entry[1] += 1
                acquired.append(key)
                continue
            fh = open(lock_path, "a+", encoding="utf-8")
            locked = False
            try:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                except BlockingIOError as exc:
                    invalidate_resolved_device_cache(
                        slot=str(device_spec),
                        lock_keys=[k for k, _, _ in ordered_specs],
                    )
                    fh.seek(0)
                    holder = fh.read().strip() or "another active rip process"
                    raise DriveSlotConflictError(
                        f"{label} is already locked ({holder})"
                    ) from exc
                fh.seek(0)
                fh.truncate()
                fh.write(meta + "\n")
                fh.flush()
            except BaseException:
                if locked:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                fh.close()
                raise
            held[key] = [fh, 1]
            acquired.append(key)
        if (
            isinstance(device_spec, ResolvedMakemkvDevice)
            and device_spec.verified
            and (exp_dev is not None or exp_serial is not None)
            and not (exp_serial and res_serial and exp_serial != res_serial and not _looks_like_usb_bridge_serial(exp_serial))
        ):
            makemkvcon = (
                getattr(target, "makemkvcon", None)
                if target is not None and not isinstance(target, str)
                else None
            ) or DEFAULT_MAKEMKVCON
            exp_vol = (
                _normalize_volume_label(getattr(target, "expected_volume", None))
                if target is not None and not isinstance(target, str)
                else ""
            )
            resolved_lock_dir = base.resolve()
            acquired_keys = frozenset(key for key, _, _ in ordered_specs)
            seed_devices = [str(device_spec)]
            target_dev = _extract_device_spec(target)
            if (
                device_spec.requested_device
                and device_spec.requested_device not in seed_devices
                and (not target_dev or target_dev == device_spec.requested_device)
            ):
                seed_devices.append(device_spec.requested_device)
            for req_dev in seed_devices:
                cache_key = (
                    req_dev,
                    exp_dev,
                    exp_serial,
                    exp_vol,
                    makemkvcon,
                    resolved_lock_dir,
                )
                _store_cached_resolved_device(
                    cache_key,
                    device_spec,
                    requested_device=req_dev,
                    exp_node=exp_dev,
                    exp_serial=exp_serial,
                    lock_dir=resolved_lock_dir,
                    lock_keys=acquired_keys,
                    preserve_existing_locks=True,
                )
        yield slot_lock_path
    finally:
        released_keys: list[Path] = []
        for key in reversed(acquired):
            entry = held.get(key)
            if entry is None:
                continue
            entry[1] -= 1
            if entry[1] <= 0:
                held.pop(key, None)
                released_keys.append(key)
                fh = entry[0]
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    fh.close()
                except OSError:
                    pass
        if released_keys:
            invalidate_resolved_device_cache(lock_keys=released_keys)


def append_log(args, line: str) -> None:
    """Append a timestamped audit line next to `--state`."""
    state_path = getattr(args, "state", None)
    if not state_path:
        return
    log = Path(state_path).with_suffix(".log")
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(f"{datetime.now().isoformat(timespec='seconds')}  {line}\n")


def _parse_positive_int(value: int | str | None) -> int | None:
    """Return a positive integer (>= 1) or None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 1 else None
    if isinstance(value, str):
        s = value.strip()
        if re.fullmatch(r"\d+", s):
            n = int(s)
            return n if n >= 1 else None
    return None


def _normalize_device_node(device_node: str | None) -> str | None:
    """Normalize `diskN`, `/dev/diskN`, or `/dev/rdiskN` to `/dev/diskN`."""
    if not isinstance(device_node, str):
        return None
    m = _DEVICE_NODE_RE.match(device_node.strip())
    return f"/dev/{m.group(1)}" if m else None


def _extract_device_spec(target) -> str:
    """Return the MakeMKV device string from a string or args-like namespace."""
    if target is None:
        return ""
    if isinstance(target, str):
        return target
    return getattr(target, "device", "") or ""


def _disc_selector_index(device: str) -> int | None:
    """Extract the 0-based `disc:N` MakeMKV selector index, or None."""
    m = re.match(r"disc:(\d+)$", device or "")
    return int(m.group(1)) if m else None


def _explicit_drive_target(
    target=None,
    *,
    drutil_drive: int | None = None,
    device_node: str | None = None,
) -> tuple[int | None, str | None]:
    """Return explicit `(1-based drutil drive, /dev/diskN)` from kwargs, args, or env."""
    device_spec = _extract_device_spec(target)
    disc_idx = _disc_selector_index(device_spec)
    is_non_disc = bool(device_spec) and disc_idx is None

    if drutil_drive is None and target is not None and not isinstance(target, str):
        drutil_drive = getattr(target, "drutil_drive", None)
    if drutil_drive is None and not is_non_disc:
        drutil_drive = os.environ.get(DRUTIL_DRIVE_ENV)

    if device_node is None and target is not None and not isinstance(target, str):
        device_node = getattr(target, "drive_device", None) or getattr(
            target, "device_node", None
        )
    if device_node is None and not is_non_disc:
        device_node = os.environ.get(DRIVE_DEVICE_ENV)

    return _parse_positive_int(drutil_drive), _normalize_device_node(device_node)


def _explicit_drive_serial(
    target=None,
    *,
    drive_serial: str | None = None,
) -> str | None:
    """Return explicit hardware serial from kwargs, args, or `BURNDVD_DRIVE_SERIAL`."""
    device_spec = _extract_device_spec(target)
    disc_idx = _disc_selector_index(device_spec)
    is_non_disc = bool(device_spec) and disc_idx is None

    if drive_serial is None and target is not None and not isinstance(target, str):
        drive_serial = getattr(target, "drive_serial", None)
    if drive_serial is None and not is_non_disc:
        drive_serial = os.environ.get(DRIVE_SERIAL_ENV)
    if isinstance(drive_serial, str):
        cleaned = drive_serial.strip()
        return cleaned or None
    return None


def _explicit_usb_serial(
    target=None,
    *,
    usb_serial: str | None = None,
) -> str | None:
    """Return explicit USB bridge serial from kwargs, args, or `BURNDVD_USB_SERIAL`."""
    device_spec = _extract_device_spec(target)
    disc_idx = _disc_selector_index(device_spec)
    is_non_disc = bool(device_spec) and disc_idx is None

    if usb_serial is None and target is not None and not isinstance(target, str):
        usb_serial = getattr(target, "usb_serial", None)
    if usb_serial is None and not is_non_disc:
        usb_serial = os.environ.get(DRIVE_USB_SERIAL_ENV)
    if isinstance(usb_serial, str):
        cleaned = usb_serial.strip()
        return cleaned or None
    return None


def parse_makemkv_drives(output: str) -> list[dict]:
    """Parse `DRV:` lines from `makemkvcon -r info list` output."""
    drives: list[dict] = []
    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("DRV:"):
            continue
        tag, fields = _parse_msg_fields(line)
        if tag != "DRV" or not fields or len(fields) < 7:
            continue
        try:
            idx = int(fields[0])
            state = int(fields[1])
            flags = int(fields[2])
            disc_flags = int(fields[3])
        except ValueError:
            continue
        drive_desc = fields[4].strip()
        volume = fields[5].strip()
        raw_dev = fields[6].strip()
        device_node = _normalize_device_node(raw_dev)
        tokens = drive_desc.split()
        last_tok = tokens[-1] if tokens else ""
        serial = last_tok if (len(last_tok) >= 6 and last_tok.isalnum()) else ""
        drives.append(
            {
                "index": idx,
                "state": state,
                "flags": flags,
                "disc_flags": disc_flags,
                "drive_desc": drive_desc,
                "serial": serial,
                "volume": volume,
                "raw_device": raw_dev,
                "device_node": device_node,
                "has_media": state == 2,
            }
        )
    return drives


def _pid_is_alive(pid: int) -> bool:
    """Return True if process `pid` currently exists."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _self_and_ancestor_pids() -> set[int]:
    """Return current PID plus its live parent/ancestor chain (excluding PID 1)."""
    pids = {os.getpid()}
    ppid = os.getppid()
    if ppid > 1:
        pids.add(ppid)
    try:
        r = subprocess.run(
            ["ps", "-axo", "pid=,ppid="],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r.returncode == 0:
            parent_of: dict[int, int] = {}
            for line in (r.stdout or "").splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    parent_of[int(parts[0])] = int(parts[1])
            cur = ppid
            while cur > 1 and len(pids) < 32:
                pids.add(cur)
                nxt = parent_of.get(cur, 0)
                if nxt <= 1 or nxt in pids:
                    break
                cur = nxt
    except (subprocess.TimeoutExpired, OSError):
        pass
    return pids


def _self_family_pids(exclude_pid: int | None = None) -> set[int]:
    """Return current PID plus live ancestors AND live child/descendant PIDs."""
    my_pid = os.getpid()
    pids = _self_and_ancestor_pids()
    if exclude_pid is not None and exclude_pid > 0:
        pids.add(exclude_pid)
    try:
        r = subprocess.run(
            ["ps", "-axo", "pid=,ppid="],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if r.returncode == 0:
            children_of: dict[int, list[int]] = {}
            for line in (r.stdout or "").splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                    p, pp = int(parts[0]), int(parts[1])
                    children_of.setdefault(pp, []).append(p)
            frontier = [my_pid]
            if exclude_pid is not None and exclude_pid > 0 and exclude_pid not in frontier:
                frontier.append(exclude_pid)
            while frontier and len(pids) < 128:
                cur = frontier.pop()
                for child in children_of.get(cur, ()):
                    if child not in pids:
                        pids.add(child)
                        frontier.append(child)
    except (subprocess.TimeoutExpired, OSError):
        pass
    return pids


def _active_process_lines() -> list[tuple[int, str]]:
    """Return `[(pid, cmdline), ...]` from `ps -Ao pid=,args=` (best-effort)."""
    try:
        r = subprocess.run(
            ["ps", "-Ao", "pid=,args="],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (subprocess.TimeoutExpired, OSError):
        return []
    if r.returncode != 0:
        return []
    out: list[tuple[int, str]] = []
    for line in (r.stdout or "").splitlines():
        m = re.match(r"^\s*(\d+)\s+(.+)$", line)
        if m:
            out.append((int(m.group(1)), m.group(2).strip()))
    return out


def _active_makemkv_by_parent_pid() -> dict[int, int]:
    """Map parent ripqueue PID -> active makemkvcon disc index (ignoring `info list`)."""
    try:
        r = subprocess.run(
            ["ps", "-Ao", "pid=,ppid=,args="],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (subprocess.TimeoutExpired, OSError):
        return {}
    if r.returncode != 0:
        return {}
    out: dict[int, int] = {}
    for line in (r.stdout or "").splitlines():
        m = re.match(r"^\s*(\d+)\s+(\d+)\s+(.+)$", line)
        if not m:
            continue
        _pid, ppid, cmd = int(m.group(1)), int(m.group(2)), m.group(3).strip()
        if _MAKEMKV_PROC_RE.search(cmd) and not re.search(r"\binfo\s+list\b", cmd):
            dm = _MAKEMKV_DISC_RE.search(cmd)
            if dm:
                k = int(dm.group(1))
                if k != _DUMMY_KEYCHECK_DISC_IDX:
                    out[ppid] = k
    return out


def _read_claim_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _parse_disc_idx_text(raw: str) -> int | None:
    s = (raw or "").strip()
    if s.startswith("disc:"):
        s = s[5:]
    return int(s) if re.fullmatch(r"\d+", s) else None


def drive_released_marker_path(state_path: str | Path | None) -> Path | None:
    """Return `<state>.drive_released` path for a ripqueue state file, or None."""
    if not state_path:
        return None
    raw = str(state_path).strip()
    return Path(f"{raw}.drive_released") if raw else None


def is_state_drive_released(state_path: str | Path | None) -> bool:
    """Return True if the ripqueue run for `state_path` already released its optical drive."""
    marker = drive_released_marker_path(state_path)
    if marker is None:
        return False
    try:
        return marker.is_file()
    except OSError:
        return False


def mark_drive_released(
    state_path: str | Path | None,
    *,
    device: str = "",
    ejected: bool = False,
    claim_path: str | Path | None = None,
) -> Path | None:
    """Record that optical reads are done and clear our own wrapper drive claim.

    Called right before releasing `disc_slot_lock` so new `burndvd` runs can
    immediately use the physical drive while local post-processing, `ffmpeg
    --verify`, and NAS transfer finish in the background. `ejected` must
    reflect the actual confirmed eject result (`True` only when eject
    succeeded, `False` when eject failed or `--no-eject` was set). Only
    removes `claim_path` (or `BURNDVD_DRIVE_CLAIM`) when its `state` file
    matches `state_path` (or `state_path` is unset).
    """
    invalidate_resolved_device_cache()
    marker = drive_released_marker_path(state_path)
    if marker is not None:
        payload = json.dumps(
            {
                "pid": os.getpid(),
                "device": str(device or ""),
                "ejected": bool(ejected),
                "ts": time.time(),
            }
        )
        tmp = marker.with_name(f".{marker.name}.{os.getpid()}.tmp")
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(payload + "\n", encoding="utf-8")
            os.replace(tmp, marker)
        except OSError:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    raw_claim = str(claim_path or os.environ.get(DRIVE_CLAIM_ENV, "")).strip()
    if raw_claim:
        cpath = Path(raw_claim)
        if cpath.is_dir() and cpath.name.endswith(".claim"):
            should_remove = True
            if state_path:
                claim_state = _read_claim_text(cpath / "state")
                if claim_state and os.path.normpath(claim_state) != os.path.normpath(
                    str(state_path)
                ):
                    should_remove = False
            if should_remove:
                shutil.rmtree(cpath, ignore_errors=True)
    pid_claim = _drive_claims_dir() / f"pid-{os.getpid()}.claim"
    if pid_claim.is_dir():
        should_remove_pid = True
        if state_path:
            claim_state = _read_claim_text(pid_claim / "state")
            if claim_state and os.path.normpath(claim_state) != os.path.normpath(str(state_path)):
                should_remove_pid = False
        if should_remove_pid:
            shutil.rmtree(pid_claim, ignore_errors=True)
    return marker


def _state_from_cmd(cmd: str) -> str:
    m = _STATE_ARG_RE.search(cmd or "")
    return m.group(1).strip("'\"") if m else ""


def active_busy_disc_claims(
    *,
    exclude_device_node: str | None = None,
    exclude_serial: str | None = None,
    exclude_usb_serial: str | None = None,
    exclude_state: str | None = None,
    exclude_pid: int | None = None,
    claim_dir: Path | None = None,
) -> dict[int, dict[str, str]]:
    """Return `{disc_index: metadata}` for MakeMKV slots claimed by OTHER active rips.

    Combines live `drive-claims/*.claim` directories (pruning stale dead `pid-*.claim`
    entries) with running `ripqueue.py` / `makemkvcon` processes, while strictly
    excluding self (current PID, ancestors, descendants, matching state/node/serial).
    """
    busy: dict[int, dict[str, str]] = {}
    cdir = _drive_claims_dir(claim_dir)
    norm_excl_node = _normalize_device_node(exclude_device_node)
    excl_serial_cf = (exclude_serial or "").strip().casefold() or None
    excl_usb_cf = (exclude_usb_serial or "").strip().casefold() or None
    norm_excl_state = os.path.normpath(exclude_state) if exclude_state else None

    procs = _active_process_lines()
    self_states: set[str] = set()
    if exclude_state:
        self_states.add(exclude_state)
    self_pids: set[int] = _self_family_pids(exclude_pid=exclude_pid)
    self_discs: set[int] = set()

    if cdir.is_dir():
        try:
            entries = sorted(cdir.iterdir(), key=lambda p: p.name)
        except OSError:
            entries = []
        for entry in entries:
            if not entry.is_dir() or not entry.name.endswith(".claim"):
                continue
            pid_txt = _read_claim_text(entry / "pid")
            c_pid = int(pid_txt) if pid_txt.isdigit() else None
            c_state = _read_claim_text(entry / "state")
            c_dev = _normalize_device_node(_read_claim_text(entry / "dev"))
            c_serial = _read_claim_text(entry / "serial")
            c_usb_serial = _read_claim_text(entry / "usb_serial")
            c_volume = _read_claim_text(entry / "volume")
            c_disc = _parse_disc_idx_text(_read_claim_text(entry / "disc"))

            stem = entry.name[: -len(".claim")]
            if stem.startswith("dev-") and c_dev is None:
                c_dev = _normalize_device_node(stem[len("dev-") :])
            elif stem.startswith("serial-") and not c_serial:
                c_serial = stem[len("serial-") :].strip()
            elif stem.startswith("disc-") and c_disc is None:
                c_disc = _parse_disc_idx_text(stem[len("disc-") :])

            matching_proc_cmd: str | None = None
            if c_state:
                for _ppid, cmd in procs:
                    if _RIPQUEUE_PROC_RE.search(cmd) and c_state in cmd:
                        matching_proc_cmd = cmd
                        break

            is_active = (c_pid is not None and _pid_is_alive(c_pid)) or (
                matching_proc_cmd is not None
            )
            if not is_active:
                if stem.startswith("pid-"):
                    shutil.rmtree(entry, ignore_errors=True)
                continue
            if c_state and is_state_drive_released(c_state):
                if stem.startswith("pid-"):
                    shutil.rmtree(entry, ignore_errors=True)
                continue

            if c_disc is None and matching_proc_cmd is not None:
                dm = _DEVICE_ARG_RE.search(matching_proc_cmd)
                if dm:
                    c_disc = int(dm.group(1))

            is_self = False
            if (
                norm_excl_state
                and c_state
                and os.path.normpath(c_state) == norm_excl_state
            ):
                is_self = True
            if c_pid is not None and c_pid in self_pids:
                is_self = True
            if norm_excl_node and c_dev and c_dev == norm_excl_node:
                is_self = True
            if excl_serial_cf and c_serial and c_serial.casefold() == excl_serial_cf:
                is_self = True
            if excl_usb_cf and c_usb_serial and c_usb_serial.casefold() == excl_usb_cf:
                is_self = True

            if is_self:
                if c_state:
                    self_states.add(c_state)
                if c_pid is not None:
                    self_pids.add(c_pid)
                if c_disc is not None:
                    self_discs.add(c_disc)
                continue

            if c_disc is not None and c_disc != _DUMMY_KEYCHECK_DISC_IDX:
                busy[c_disc] = {
                    "dev": c_dev or "",
                    "serial": c_serial or "",
                    "usb_serial": c_usb_serial or "",
                    "volume": c_volume or "",
                    "state": c_state,
                    "pid": str(c_pid) if c_pid is not None else "",
                    "source": "claim",
                }

    my_pid = os.getpid()
    mkv_by_parent = _active_makemkv_by_parent_pid()
    mkv_by_state: dict[str, int] = {}
    for ppid, cmd in procs:
        if ppid in mkv_by_parent and _RIPQUEUE_PROC_RE.search(cmd):
            st_p = _state_from_cmd(cmd)
            if st_p:
                mkv_by_state[st_p] = mkv_by_parent[ppid]

    for ppid, cmd in procs:
        if ppid == my_pid or ppid in self_pids:
            continue
        if any(s and s in cmd for s in self_states):
            continue
        if _RIPQUEUE_PROC_RE.search(cmd):
            proc_state = _state_from_cmd(cmd)
            if proc_state and norm_excl_state and os.path.normpath(proc_state) == norm_excl_state:
                continue
            if proc_state and is_state_drive_released(proc_state):
                continue
            resolved_k = mkv_by_parent.get(ppid)
            if resolved_k is None and proc_state:
                resolved_k = mkv_by_state.get(proc_state)
            if resolved_k is not None:
                k = resolved_k
            else:
                dm = _DEVICE_ARG_RE.search(cmd)
                k = int(dm.group(1)) if dm else None
            if k is not None and k != _DUMMY_KEYCHECK_DISC_IDX and k not in self_discs:
                busy.setdefault(
                    k,
                    {
                        "dev": "",
                        "serial": "",
                        "state": proc_state or "",
                        "source": "ripqueue",
                        "pid": str(ppid),
                    },
                )
        elif _MAKEMKV_PROC_RE.search(cmd) and not re.search(r"\binfo\s+list\b", cmd):
            dm = _MAKEMKV_DISC_RE.search(cmd)
            if dm:
                k = int(dm.group(1))
                if k != _DUMMY_KEYCHECK_DISC_IDX and k not in self_discs:
                    busy.setdefault(
                        k,
                        {
                            "dev": "",
                            "serial": "",
                            "state": "",
                            "source": "makemkvcon",
                            "pid": str(ppid),
                        },
                    )

    return busy

def resolve_makemkv_device(args, *, force_refresh: bool = False) -> str:
    """Resolve a `disc:N` selector to the current MakeMKV index for a pinned physical drive.

    Handles:
    - USB bridge serial vs optical mechanism serial distinction (`BURNDVD_USB_SERIAL` +
      shared `~/.cache/burndvd/drive-identity-map.json` + optical serial verification).
    - Reverse / arbitrary N-drive BSD-to-MakeMKV slot ordering directly from MakeMKV `DRV:` rows.
    - Fast `--noscan info list` fallback when full `info list` times out while another drive rips.
    - Hard fail-closed invariant: NEVER returns a `disc:K` claimed by another active rip,
      or contradicting `expected_volume` or `device_node` — raises `DriveSlotConflictError`.
    """
    device = _extract_device_spec(args)
    orig_idx = _disc_selector_index(device)
    if orig_idx is None:
        return device

    _, exp_node = _explicit_drive_target(args)
    raw_exp_serial = _normalize_drive_serial(_explicit_drive_serial(args))
    exp_usb_serial = _normalize_drive_serial(_explicit_usb_serial(args))
    exp_vol = (
        _normalize_volume_label(getattr(args, "expected_volume", None))
        if not isinstance(args, str)
        else ""
    )
    if exp_node is None and raw_exp_serial is None and exp_usb_serial is None and not exp_vol:
        return device

    # Translate USB bridge serial -> known optical mechanism serial via shared identity map
    exp_serial = raw_exp_serial
    mapped_optical_serial: str | None = None
    if raw_exp_serial is not None:
        mapped_from_raw = _lookup_optical_serial_from_identity_map(usb_serial=raw_exp_serial)
        if mapped_from_raw:
            mapped_optical_serial = mapped_from_raw
            if exp_usb_serial is None:
                exp_usb_serial = raw_exp_serial
            exp_serial = mapped_from_raw
        elif _looks_like_usb_bridge_serial(raw_exp_serial):
            if exp_usb_serial is None:
                exp_usb_serial = raw_exp_serial
    if exp_usb_serial is not None and mapped_optical_serial is None:
        mapped_optical_serial = _lookup_optical_serial_from_identity_map(
            usb_serial=exp_usb_serial, device_node=exp_node
        )
    if exp_serial is None and mapped_optical_serial is not None:
        exp_serial = mapped_optical_serial

    makemkvcon = getattr(args, "makemkvcon", None) or DEFAULT_MAKEMKVCON
    lock_dir = _disc_lock_dir().resolve()
    cache_key = (device, exp_node, raw_exp_serial, exp_vol, makemkvcon, lock_dir)

    if force_refresh:
        invalidate_resolved_device_cache(
            slot=device,
            device_node=exp_node,
            drive_serial=raw_exp_serial,
        )
    else:
        cached = _lookup_cached_resolved_device(
            args,
            cache_key,
            exp_node=exp_node,
            exp_serial=raw_exp_serial,
            lock_dir=lock_dir,
        )
        if cached is not None:
            return cached

    drives: list[dict] = []
    used_noscan_fallback = False
    try:
        r = subprocess.run(
            [makemkvcon, "-r", "info", "list"],
            capture_output=True,
            text=True,
            timeout=45,
        )
        if r.returncode == 0 or (r.stdout or "").strip():
            drives = parse_makemkv_drives(r.stdout or "")
    except (subprocess.TimeoutExpired, OSError):
        drives = []

    if not drives:
        try:
            r_ns = subprocess.run(
                [makemkvcon, "-r", "--noscan", "info", "list"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if r_ns.returncode == 0 or (r_ns.stdout or "").strip():
                ns_drives = parse_makemkv_drives(r_ns.stdout or "")
                if ns_drives:
                    drives = ns_drives
                    used_noscan_fallback = True
        except (subprocess.TimeoutExpired, OSError):
            pass

    if drives:
        id_updates: list[dict[str, object]] = []
        for d in drives:
            if d["state"] == 256:
                continue
            if not (d.get("serial") or d.get("device_node")):
                continue
            upd: dict[str, object] = {
                "optical_serial": d.get("serial") or None,
                "device_node": d.get("device_node") or None,
                "makemkv_slot": f"disc:{d['index']}",
                "volume": d.get("volume") or None,
            }
            if exp_node and d.get("device_node") == exp_node and exp_usb_serial:
                upd["usb_serial"] = exp_usb_serial
            id_updates.append(upd)
        if id_updates:
            update_drive_identity_map(id_updates)

    excl_state_val = getattr(args, "state", None) if not isinstance(args, str) else None

    def _slot_has_foreign_claim(slot_idx: int) -> bool:
        return _has_foreign_slot_claim(
            slot_idx,
            exclude_device_node=exp_node,
            exclude_serial=exp_serial or raw_exp_serial,
            exclude_usb_serial=exp_usb_serial,
            exclude_state=excl_state_val,
            exclude_pid=os.getpid(),
        )

    all_row_serials_cf = {
        d["serial"].casefold() for d in drives if d.get("serial")
    }

    vol_matches = (
        [
            d
            for d in drives
            if d["has_media"]
            and _normalize_volume_label(d.get("volume")) == exp_vol
            and not _slot_has_foreign_claim(d["index"])
        ]
        if (drives and exp_vol)
        else []
    )

    def _contradicts_expected_volume(row: dict) -> bool:
        if not exp_vol:
            return False
        row_vol = _normalize_volume_label(row.get("volume"))
        return bool(row_vol) and row_vol != exp_vol

    def _contradicts_expected_node(row: dict) -> bool:
        return bool(exp_node is not None and row.get("device_node") and row["device_node"] != exp_node)

    def _is_usb_bridge_mismatch_benign(row: dict, candidate_serial: str | None) -> bool:
        if not candidate_serial or not row.get("serial"):
            return True
        if row["serial"].casefold() == candidate_serial.casefold():
            return True
        # Never ignore a serial that belongs to another optical drive in DRV: rows
        if candidate_serial.casefold() in all_row_serials_cf:
            return False
        if exp_usb_serial and candidate_serial.casefold() == exp_usb_serial.casefold():
            return True
        if _looks_like_usb_bridge_serial(candidate_serial):
            return True
        row_vol = _normalize_volume_label(row.get("volume"))
        if (
            exp_node is not None
            and row.get("device_node") == exp_node
            and exp_vol
            and row_vol == exp_vol
        ):
            return True
        return False

    if drives and exp_node is not None:
        node_matches = [
            d
            for d in drives
            if d["device_node"] == exp_node and not _slot_has_foreign_claim(d["index"])
        ]
        if node_matches:
            if exp_serial is not None:
                exact = [
                    d
                    for d in node_matches
                    if d["serial"]
                    and d["serial"].casefold() == exp_serial.casefold()
                ]
                if exact and not _contradicts_expected_volume(exact[0]):
                    chosen = exact[0]
                    resolved = _resolved_device_from_row(
                        chosen,
                        verified=bool(chosen.get("has_media")),
                        requested_device=device,
                    )
                    if resolved.verified:
                        _store_cached_resolved_device(
                            cache_key,
                            resolved,
                            requested_device=device,
                            exp_node=exp_node,
                            exp_serial=raw_exp_serial,
                            lock_dir=lock_dir,
                        )
                    else:
                        invalidate_resolved_device_cache(
                            slot=device,
                            device_node=exp_node,
                            drive_serial=raw_exp_serial,
                        )
                    return resolved
            loaded = [d for d in node_matches if d["has_media"] and not _contradicts_expected_volume(d)]
            non_conflicting = [d for d in node_matches if not _contradicts_expected_volume(d)]
            chosen = loaded[0] if loaded else (non_conflicting[0] if non_conflicting else None)
            if chosen is not None:
                serial_ok = _is_usb_bridge_mismatch_benign(chosen, exp_serial)
                resolved = _resolved_device_from_row(
                    chosen,
                    verified=bool(chosen.get("has_media") and serial_ok),
                    requested_device=device,
                )
                if resolved.verified:
                    _store_cached_resolved_device(
                        cache_key,
                        resolved,
                        requested_device=device,
                        exp_node=exp_node,
                        exp_serial=raw_exp_serial,
                        lock_dir=lock_dir,
                    )
                else:
                    invalidate_resolved_device_cache(
                        slot=device,
                        device_node=exp_node,
                        drive_serial=raw_exp_serial,
                    )
                return resolved

    if drives and exp_serial is not None:
        serial_matches = [
            d
            for d in drives
            if d["serial"]
            and d["serial"].casefold() == exp_serial.casefold()
            and not _slot_has_foreign_claim(d["index"])
            and not _contradicts_expected_volume(d)
        ]
        loaded_serial_matches = [d for d in serial_matches if d["has_media"]]
        if loaded_serial_matches:
            resolved = _resolved_device_from_row(
                loaded_serial_matches[0],
                verified=True,
                requested_device=device,
            )
            _store_cached_resolved_device(
                cache_key,
                resolved,
                requested_device=device,
                exp_node=exp_node,
                exp_serial=raw_exp_serial,
                lock_dir=lock_dir,
            )
            return resolved
        if used_noscan_fallback and len(serial_matches) == 1:
            return _resolved_device_from_row(
                serial_matches[0],
                verified=False,
                requested_device=device,
            )

    if len(vol_matches) == 1:
        chosen_vol = vol_matches[0]
        resolved = _resolved_device_from_row(
            chosen_vol,
            verified=True,
            requested_device=device,
        )
        _store_cached_resolved_device(
            cache_key,
            resolved,
            requested_device=device,
            exp_node=exp_node,
            exp_serial=raw_exp_serial,
            lock_dir=lock_dir,
        )
        return resolved

    # Fallback safety: NEVER cache unverified/fallback resolutions.
    invalidate_resolved_device_cache(
        slot=device,
        device_node=exp_node,
        drive_serial=raw_exp_serial,
    )
    present_drives = [
        d
        for d in drives
        if d["state"] != 256
        and (d["drive_desc"] or d["device_node"] or d["has_media"])
    ]
    # Fast fail-closed: if live DRV: rows exist and EVERY present drive contradicts
    # expected_volume / expected_node / optical serial, refuse immediately without polling ps.
    if present_drives:
        non_contradicting = [
            d
            for d in present_drives
            if not _contradicts_expected_volume(d)
            and not _contradicts_expected_node(d)
            and not (
                exp_serial is not None
                and d["serial"]
                and not _is_usb_bridge_mismatch_benign(d, exp_serial)
            )
            and not _slot_has_foreign_claim(d["index"])
        ]
        if not non_contradicting:
            target_desc = exp_node or exp_serial or exp_vol or "pinned drive"
            raise DriveSlotConflictError(
                f"refusing to assign contradicting/foreign MakeMKV slot {device} to {target_desc}"
            )
    busy = active_busy_disc_claims(
        exclude_device_node=exp_node,
        exclude_serial=exp_serial or raw_exp_serial,
        exclude_usb_serial=exp_usb_serial,
        exclude_state=excl_state_val,
        exclude_pid=os.getpid(),
    )
    foreign_indices: set[int] = set(busy.keys())
    for d in present_drives:
        if _contradicts_expected_node(d):
            foreign_indices.add(d["index"])
        if _contradicts_expected_volume(d):
            foreign_indices.add(d["index"])
        if (
            exp_serial is not None
            and d["serial"]
            and not _is_usb_bridge_mismatch_benign(d, exp_serial)
        ):
            foreign_indices.add(d["index"])

    if orig_idx not in foreign_indices:
        matching_orig = next(
            (d for d in present_drives if d["index"] == orig_idx),
            None,
        )
        if matching_orig is not None:
            if not _contradicts_expected_volume(matching_orig) and not _contradicts_expected_node(matching_orig):
                return _resolved_device_from_row(matching_orig, verified=False)
        else:
            return device

    if present_drives:
        candidates = [
            d
            for d in present_drives
            if d["index"] not in foreign_indices
            and not _contradicts_expected_volume(d)
            and not _contradicts_expected_node(d)
        ]
        loaded_candidates = [d for d in candidates if d["has_media"]]
        if len(loaded_candidates) == 1:
            return _resolved_device_from_row(loaded_candidates[0], verified=False)
        if len(candidates) == 1 and (exp_node is not None or exp_serial is not None):
            return _resolved_device_from_row(candidates[0], verified=False)
    else:
        drutil_drives = _drutil_list_drives()
        total_slots = max(
            len(drutil_drives),
            (max(busy) + 1) if busy else 0,
        )
        if total_slots >= 2:
            free_slots = [k for k in range(total_slots) if k not in foreign_indices]
            if len(free_slots) == 1:
                return f"disc:{free_slots[0]}"

    holder = busy.get(orig_idx, {})
    holder_desc = (
        holder.get("dev")
        or holder.get("serial")
        or holder.get("volume")
        or holder.get("source")
        or "another drive"
    )
    target_desc = exp_node or exp_serial or exp_vol or "pinned drive"
    invalidate_resolved_device_cache(
        slot=device,
        device_node=exp_node,
        drive_serial=raw_exp_serial,
    )
    raise DriveSlotConflictError(
        f"refusing to assign busy/foreign MakeMKV slot {device} "
        f"(owned by {holder_desc}) to {target_desc}"
    )

def _drutil_status_output(drutil_drive: int | None = None) -> str | None:
    """Run `drutil status [-drive N]` and return stdout, or None on error."""
    cmd = [DRUTIL_BIN, "status"]
    if drutil_drive is not None:
        cmd += ["-drive", str(drutil_drive)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except (subprocess.TimeoutExpired, OSError):
        return None
    return r.stdout or ""


def _parse_disk_node_from_status(status_text: str | None) -> str | None:
    """Extract `/dev/diskN` from `drutil status` output."""
    m = re.search(r"Name:\s+(/dev/disk\d+)", status_text or "")
    return m.group(1) if m else None


def _parse_media_type_from_status(status_text: str | None) -> str | None:
    """Extract the `Type:` value from `drutil status` output."""
    m = re.search(r"Type:\s*(.+)", status_text or "")
    return m.group(1).strip() if m else None


def _status_has_media(status_text: str | None) -> bool:
    """Return True if `drutil status` output indicates inserted optical media."""
    media_type = _parse_media_type_from_status(status_text)
    return bool(media_type) and "no media" not in media_type.lower()


def _drutil_list_drives() -> list[int]:
    """Return 1-based drive indices reported by `drutil list`."""
    try:
        r = subprocess.run(
            [DRUTIL_BIN, "list"], capture_output=True, text=True, timeout=10
        )
    except (subprocess.TimeoutExpired, OSError):
        return []
    drives: list[int] = []
    for line in (r.stdout or "").splitlines():
        m = _DRUTIL_LIST_LINE_RE.match(line)
        if m:
            idx = int(m.group(1))
            if idx >= 1 and idx not in drives:
                drives.append(idx)
    return drives


def _find_drive_by_device_node(
    device_node: str,
) -> tuple[int | None, str | None, str | None]:
    """Find the 1-based drutil drive currently holding `device_node`."""
    for drv in _drutil_list_drives():
        out = _drutil_status_output(drv)
        if out is None:
            continue
        node = _parse_disk_node_from_status(out)
        if node == device_node:
            return drv, node, out
    return None, None, None


def _resolve_disc_selector_from_drutil(
    disc_index: int,
) -> tuple[int | None, str | None, str | None]:
    """Map a 0-based MakeMKV `disc:N` selector onto loaded physical `drutil` drives.

    Matches the wrapper's disk-number ordering so an empty drive 1 does not
    cause `disc:0` to target drive 1 when drive 2 holds the inserted disc.
    """
    drives = _drutil_list_drives()
    if not drives:
        return None, None, None

    loaded: list[tuple[int, int, str | None, str]] = []
    for drv in drives:
        out = _drutil_status_output(drv)
        if out is None or not _status_has_media(out):
            continue
        node = _parse_disk_node_from_status(out)
        if node:
            disk_num = int(node.rsplit("disk", 1)[1])
        else:
            disk_num = 10**9 + drv
        loaded.append((disk_num, drv, node, out))

    loaded.sort(key=lambda entry: (entry[0], entry[1]))
    if 0 <= disc_index < len(loaded):
        _, drv, node, out = loaded[disc_index]
        return drv, node, out
    return None, None, None


def _resolve_drive_target(
    target=None,
    *,
    drutil_drive: int | None = None,
    device_node: str | None = None,
    probe: bool = True,
) -> tuple[int | None, str | None, str | None]:
    """Resolve `(1-based drutil drive, /dev/diskN, cached drutil status output)`.

    Resolution order:
      1. Explicit verified `drutil_drive` (kwarg, args attr, or `BURNDVD_DRUTIL_DRIVE`),
         cross-checked against `device_node` / `BURNDVD_DRIVE_DEVICE` when both are set.
      2. Explicit `device_node` / `BURNDVD_DRIVE_DEVICE` matched via `drutil list/status`.
      3. For `disc:N`, probe `drutil list/status` to map the Nth inserted disc to its
         actual physical drive index, falling back to `N + 1` when `drutil list` yields
         no drives (e.g., mocked or unavailable enumeration).
    """
    device_spec = _extract_device_spec(target)
    disc_idx = _disc_selector_index(device_spec)
    exp_drive, exp_node = _explicit_drive_target(
        target, drutil_drive=drutil_drive, device_node=device_node
    )

    if device_spec and disc_idx is None and exp_drive is None and exp_node is None:
        return None, None, None

    if exp_drive is not None:
        if exp_node is None or not probe:
            return exp_drive, exp_node, None
        status_out = _drutil_status_output(exp_drive)
        actual_node = _parse_disk_node_from_status(status_out)
        if actual_node == exp_node:
            return exp_drive, actual_node, status_out
        if actual_node is not None and actual_node != exp_node:
            # Explicit drive holds a different disk node than verified; search for exp_node.
            return _find_drive_by_device_node(exp_node)
        if status_out and "no media" in status_out.lower():
            matched = _find_drive_by_device_node(exp_node)
            if matched[0] is not None:
                return matched
            return exp_drive, None, status_out
        return exp_drive, exp_node, status_out

    if exp_node is not None:
        if probe:
            return _find_drive_by_device_node(exp_node)
        return None, exp_node, None

    if disc_idx is not None:
        if probe:
            resolved = _resolve_disc_selector_from_drutil(disc_idx)
            if resolved[0] is not None:
                return resolved
        return disc_idx + 1, None, None

    return None, None, None


def drutil_drive_index(
    device=None,
    *,
    drutil_drive: int | None = None,
    device_node: str | None = None,
    probe: bool = True,
) -> int | None:
    """Resolve the 1-based `drutil -drive N` index for a device or args namespace."""
    resolved, _, _ = _resolve_drive_target(
        device, drutil_drive=drutil_drive, device_node=device_node, probe=probe
    )
    return resolved


def _drive_idx_from_args(args, *, probe: bool = False) -> int | None:
    """Return the 0-based physical optical drive index for `args`, or None.

    Honors explicit `BURNDVD_DRUTIL_DRIVE` / `BURNDVD_DRIVE_DEVICE` (and matching
    attributes on `args`). When neither is set and `probe=False`, falls back directly
    to parsing `disc:N` without spawning `drutil`.
    """
    exp_drive, exp_node = _explicit_drive_target(args)
    should_probe = probe or (exp_node is not None)
    resolved = drutil_drive_index(args, probe=should_probe)
    return (resolved - 1) if resolved is not None else None


def _drive_identity(drive_idx: int) -> str | None:
    """Return `Vendor Product Rev` string for the optical drive at 0-based `drive_idx`.

    Retries transient empty USB `drutil status` reads before concluding the drive
    is absent.
    """
    for attempt in range(6):
        try:
            r = subprocess.run(
                [DRUTIL_BIN, "status", "-drive", str(drive_idx + 1)],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (subprocess.TimeoutExpired, OSError):
            r = None
        if r is not None:
            for line in (r.stdout or "").splitlines():
                s = line.strip()
                if not s or s.lower().startswith(
                    (
                        "vendor",
                        "type:",
                        "name:",
                        "sessions:",
                        "tracks:",
                        "overwritable:",
                        "space ",
                        "writability:",
                        "book ",
                    )
                ):
                    continue
                return s
        if attempt < 5:
            time.sleep(1.5)
    return None


def _drutil_disk_node(
    drive_idx: int | None = None, *, drutil_drive: int | None = None
) -> str | None:
    """Return `/dev/diskN` for 0-based `drive_idx` or 1-based `drutil_drive`."""
    resolved_drive = (
        _parse_positive_int(drutil_drive)
        if drutil_drive is not None
        else (drive_idx + 1 if drive_idx is not None else None)
    )
    out = _drutil_status_output(resolved_drive)
    return _parse_disk_node_from_status(out)


def _optical_disk_node() -> str | None:
    """Legacy single-drive helper returning `/dev/diskN` of the first optical drive."""
    return _drutil_disk_node(None)


def _optical_mounts() -> list[str]:
    """Return mounted `/dev/diskN` nodes carrying optical filesystems (`udf`/`cd9660`)."""
    try:
        out = subprocess.run(
            [MOUNT_BIN], capture_output=True, text=True, timeout=10
        ).stdout
    except (subprocess.TimeoutExpired, OSError):
        return []
    return re.findall(r"^(/dev/disk\d+)\b.*\((?:udf|cd9660)\b", out, re.MULTILINE)


def optical_mount_point(disk_node: str | None) -> Path | None:
    """Return the current mount point for `disk_node` (e.g. `/dev/disk5`), or None."""
    if not disk_node:
        return None
    try:
        out = subprocess.run(
            [MOUNT_BIN], capture_output=True, text=True, timeout=10
        ).stdout
    except (subprocess.TimeoutExpired, OSError):
        return None
    m = re.search(
        rf"^{re.escape(disk_node)}\s+on\s+(.+?)\s+\(", out, re.MULTILINE
    )
    return Path(m.group(1)) if m else None


def mount_optical_readonly(disk_node: str) -> Path | None:
    """Mount `disk_node` read-only via `diskutil mount readOnly` and return its mount path."""
    existing = optical_mount_point(disk_node)
    if existing is not None:
        return existing
    try:
        r = subprocess.run(
            [DISKUTIL_BIN, "mount", "readOnly", disk_node],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if r.returncode != 0:
        return None
    return optical_mount_point(disk_node)


def unmount_blocking_volume(
    rdisk_path: str | None,
    drive_idx: int | None = None,
    *,
    drutil_drive: int | None = None,
    device_node: str | None = None,
) -> bool:
    """Unmount an auto-mounted optical volume so MakeMKV can open raw blocks.

    When `drive_idx`, `drutil_drive`, or `device_node` is given, strictly targets
    that drive so concurrent rips on other optical drives are never disturbed.
    """
    try:
        subprocess.run(["pkill", "-x", "DVD Player"], capture_output=True, timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        pass

    candidates: list[str] = []
    norm_rdisk = _normalize_device_node(rdisk_path)
    if norm_rdisk:
        candidates.append(norm_rdisk)

    norm_node = _normalize_device_node(device_node)
    if norm_node and norm_node not in candidates:
        candidates.append(norm_node)

    resolved_drive = _parse_positive_int(drutil_drive)
    if resolved_drive is not None:
        drutil_node = _drutil_disk_node(drutil_drive=resolved_drive)
        if drutil_node and drutil_node not in candidates:
            candidates.append(drutil_node)
    elif drive_idx is not None:
        drutil_node = _drutil_disk_node(drive_idx)
        if drutil_node and drutil_node not in candidates:
            candidates.append(drutil_node)
    elif not candidates:
        env_drive, env_node = _explicit_drive_target(None)
        if env_node and env_node not in candidates:
            candidates.append(env_node)
        if env_drive is not None:
            drutil_node = _drutil_disk_node(drutil_drive=env_drive)
            if drutil_node and drutil_node not in candidates:
                candidates.append(drutil_node)
        else:
            drutil_node = _optical_disk_node()
            if drutil_node and drutil_node not in candidates:
                candidates.append(drutil_node)
            for stale in _optical_mounts():
                if stale not in candidates:
                    candidates.append(stale)

    try:
        mounts = subprocess.run(
            [MOUNT_BIN], capture_output=True, text=True, timeout=10
        ).stdout
    except (subprocess.TimeoutExpired, OSError):
        mounts = ""

    unmounted = False
    for disk in candidates:
        if not re.search(rf"^{re.escape(disk)}\b", mounts, re.MULTILINE):
            continue
        last_err = "timed out"
        for cmd in (
            [DISKUTIL_BIN, "unmount", disk],
            [DISKUTIL_BIN, "unmount", "force", disk],
        ):
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            except subprocess.TimeoutExpired:
                last_err = "timed out"
                continue
            except OSError as exc:
                last_err = str(exc)
                continue
            if r.returncode == 0:
                print(
                    f"  {C.D}auto-unmounted {disk} so makemkvcon can open the disc{C.R}"
                )
                unmounted = True
                break
            last_err = r.stderr.strip() or r.stdout.strip() or f"exit {r.returncode}"
        else:
            print(f"  {C.YLW}diskutil unmount {disk} failed: {last_err}{C.R}")
    return unmounted


def drive_status(
    device=None,
    *,
    drutil_drive: int | None = None,
    device_node: str | None = None,
) -> dict[str, object]:
    """Query `drutil status` for the verified physical drive and return parsed details."""
    exp_drive, exp_node = _explicit_drive_target(
        device, drutil_drive=drutil_drive, device_node=device_node
    )
    resolved_drive, resolved_node, cached_out = _resolve_drive_target(
        device, drutil_drive=drutil_drive, device_node=device_node, probe=True
    )
    if resolved_drive is None and (exp_drive is not None or exp_node is not None):
        return {
            "drutil_drive": None,
            "device_node": None,
            "media_present": False,
            "media_type": None,
            "raw": "",
        }
    out = cached_out if cached_out is not None else _drutil_status_output(resolved_drive)
    disk_node = _parse_disk_node_from_status(out) or resolved_node
    return {
        "drutil_drive": resolved_drive,
        "device_node": disk_node,
        "media_present": _status_has_media(out),
        "media_type": _parse_media_type_from_status(out),
        "raw": out or "",
    }


def disc_present(
    args=None,
    *,
    drutil_drive: int | None = None,
    device_node: str | None = None,
) -> bool:
    """Return True if optical media is loaded in the targeted drive."""
    status = drive_status(args, drutil_drive=drutil_drive, device_node=device_node)
    return bool(status["media_present"])


def _is_slim_tray_drive(drive_id: str | None) -> bool:
    """Return True for slim/laptop optical drives whose spring tray cannot auto-close."""
    return bool(drive_id and _SLIM_TRAY_DRIVE_RE.search(drive_id))


def respin_drive(
    args=None,
    *,
    drutil_drive: int | None = None,
    device_node: str | None = None,
) -> bool:
    """Reset a hung LibreDrive handshake via tray cycle (motorized) or cooldown (slim).

    Slim non-motorized drives (e.g. LG BU40N) cannot auto-close their spring
    tray via `drutil tray close`; on those drives we unmount and cool down only
    without ejecting. Returns True if a tray cycle ran, False if cooldown-only.
    """
    invalidate_resolved_device_cache()
    exp_drive, exp_node = _explicit_drive_target(
        args, drutil_drive=drutil_drive, device_node=device_node
    )
    if exp_drive is not None or exp_node is not None:
        resolved_drive = drutil_drive_index(
            args,
            drutil_drive=drutil_drive,
            device_node=device_node,
            probe=(exp_node is not None),
        )
        drive_idx = (resolved_drive - 1) if resolved_drive is not None else None
    else:
        drive_idx = _drive_idx_from_args(args) if args is not None else None

    if exp_node is not None:
        unmount_blocking_volume(None, drive_idx=drive_idx, device_node=exp_node)
    else:
        unmount_blocking_volume(None, drive_idx=drive_idx)
    drive_id = getattr(args, "_drive_identity", None) if args is not None else None
    if drive_id is None:
        drive_id = _drive_identity(drive_idx if drive_idx is not None else 0)
    if _is_slim_tray_drive(drive_id):
        print(
            f"  {C.YLW}drive handshake stuck on slim-tray drive ({drive_id}) — "
            f"skipping tray eject (non-motorized tray cannot auto-close); "
            f"unmounted + cooling down {PROBE_COOLDOWN_S}s{C.R}",
            flush=True,
        )
        time.sleep(PROBE_COOLDOWN_S)
        return False
    print(
        f"  {C.YLW}drive handshake stuck — re-spinning the disc "
        f"(tray eject + reclose, disc stays in){C.R}",
        flush=True,
    )
    drive_args = ["-drive", str(drive_idx + 1)] if drive_idx is not None else []
    for sub_cmd in (["tray", "eject"], ["tray", "close"]):
        try:
            subprocess.run(
                [DRUTIL_BIN] + drive_args + sub_cmd,
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (subprocess.TimeoutExpired, OSError):
            pass
        if sub_cmd[-1] == "eject":
            time.sleep(3)
    time.sleep(20)
    return True


def scan_for_key_expiry(msgs: list[str]) -> int | None:
    """Return days remaining for a MakeMKV evaluation key, or None if permanent/unknown."""
    for m in msgs:
        if re.search(r"evaluat", m, re.IGNORECASE):
            match = re.search(r"(\d+)\s+day", m)
            if match:
                return int(match.group(1))
    return None


def _stream_reader(stream, q: queue.Queue) -> None:
    try:
        for line in stream:
            q.put(("line", line))
    finally:
        q.put(("eof", None))


def _parse_msg_fields(line: str) -> tuple[str | None, list[str] | None]:
    if ":" not in line:
        return None, None
    tag, rest = line.split(":", 1)
    out, cur, in_q, i = [], "", False, 0
    while i < len(rest):
        c = rest[i]
        if c == '"':
            if in_q and i + 1 < len(rest) and rest[i + 1] == '"':
                cur += '"'
                i += 2
                continue
            in_q = not in_q
        elif c == "," and not in_q:
            out.append(cur)
            cur = ""
        else:
            cur += c
        i += 1
    out.append(cur)
    return tag, out


def check_key_expiry(args) -> int | None:
    """Query MakeMKV against nonexistent `disc:9999` to surface beta-key expiry
    without touching or resetting any live optical drive."""
    try:
        proc = subprocess.Popen(
            [args.makemkvcon, "-r", "--cache=128", "info", "disc:9999"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except OSError:
        return None

    qq: queue.Queue = queue.Queue()
    threading.Thread(target=_stream_reader, args=(proc.stdout, qq), daemon=True).start()
    lines: list[str] = []
    last_t = time.time()
    start = time.time()
    while True:
        now = time.time()
        if now - start > 20 or now - last_t > 5:
            proc.kill()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
            break
        try:
            kind, payload = qq.get(timeout=1)
        except queue.Empty:
            continue
        if kind == "eof":
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
            break
        if kind == "line":
            lines.append(payload.rstrip())
            last_t = now

    msgs: list[str] = []
    for line in lines:
        tag, f = _parse_msg_fields(line)
        if tag == "MSG" and f and len(f) >= 4:
            msgs.append(f[3])
    days = scan_for_key_expiry(msgs)
    if days is None:
        return None
    if days <= 14:
        print(f"{C.YLW}MakeMKV beta key expires in {days} day(s).{C.R}")
        print(f"{C.YLW}  Consider buying a permanent license or refreshing the beta key:{C.R}")
        print(f"{C.YLW}  https://forum.makemkv.com/forum/viewtopic.php?t=1053{C.R}")
    else:
        print(f"{C.D}MakeMKV evaluation key: {days} days remaining.{C.R}")
    return days


DISC_EJECTED_MARKER = "Disc ejected cleanly"
DISC_EJECT_FAILED_MARKER = "WARNING: disc eject failed — disc still in drive"
POST_EJECT_NOTIFY_DISABLE_ENV = "BURNDVD_NO_NOTIFY_KICK"
POST_EJECT_NOTIFY_COMMANDS_ENV = "BURNDVD_POST_EJECT_HOOKS"
POST_EJECT_NOTIFY_COMMANDS: tuple[tuple[str, ...], ...] = ()


def _is_under_pytest() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST")) or ("pytest" in sys.modules)


def _resolve_post_eject_notify_commands() -> tuple[tuple[str, ...], ...]:
    """Return configured post-eject hook commands (built-in tuple + BURNDVD_POST_EJECT_HOOKS JSON)."""
    cmds: list[tuple[str, ...]] = list(POST_EJECT_NOTIFY_COMMANDS)
    raw = os.environ.get(POST_EJECT_NOTIFY_COMMANDS_ENV, "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, list):
            for entry in parsed:
                if (
                    isinstance(entry, list)
                    and len(entry) >= 1
                    and all(isinstance(tok, str) and tok for tok in entry)
                ):
                    cmds.append(tuple(entry))
    return tuple(cmds)


def _trigger_post_eject_notifications() -> int:
    """Kick optional post-eject notification hooks in detached subprocesses."""
    disable = os.environ.get(POST_EJECT_NOTIFY_DISABLE_ENV, "").strip().lower()
    if disable in ("1", "true", "yes"):
        return 0
    if _is_under_pytest():
        return 0

    launched = 0
    for cmd in _resolve_post_eject_notify_commands():
        exe = cmd[0]
        if not os.path.isfile(exe):
            continue
        if len(cmd) >= 2 and (cmd[1].startswith("/") or cmd[1].endswith(".py")):
            if not os.path.isfile(cmd[1]):
                continue
        try:
            subprocess.Popen(
                list(cmd),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            launched += 1
        except OSError:
            pass
    return launched


def _verify_drive_empty(
    drutil_drive: int | None,
    *,
    attempts: int = 3,
    settle_s: float = 0.25,
) -> bool | None:
    """Verify via `drutil status` that no media remains in the target optical drive.

    Returns True when confirmed empty, False when media is still present,
    or None when status cannot be determined.
    """
    last_known: bool | None = None
    for idx in range(max(1, attempts)):
        status_out = _drutil_status_output(drutil_drive)
        if status_out is None:
            return None
        if not _status_has_media(status_out):
            return True
        last_known = False
        if idx + 1 < attempts and settle_s > 0:
            time.sleep(settle_s)
    return last_known


def eject_disc(
    args=None,
    *,
    device: str | None = None,
    drutil_drive: int | None = None,
    device_node: str | None = None,
) -> bool:
    """Eject and physically open the verified target drive tray, confirming media is gone."""
    if args is not None and getattr(args, "no_eject", False):
        return False

    invalidate_resolved_device_cache()
    target = device if device is not None else args
    exp_drive, exp_node = _explicit_drive_target(
        target, drutil_drive=drutil_drive, device_node=device_node
    )
    resolved_drive, resolved_node, cached_out = _resolve_drive_target(
        target, drutil_drive=drutil_drive, device_node=device_node, probe=True
    )

    if resolved_drive is None and (exp_drive is not None or exp_node is not None):
        print(
            f"{C.YLW}Refusing eject: verified drive target did not match an active drive.{C.R}"
        )
        append_log(
            args,
            "WARN  eject skipped (verified physical drive target mismatch)",
        )
        return False

    disk_node = resolved_node
    if disk_node is None and cached_out is None:
        disk_node = _drutil_disk_node(drutil_drive=resolved_drive)

    candidates: list[tuple[list[str], list[str] | None]] = []
    if resolved_drive is not None:
        candidates.append(([DRUTIL_BIN, "-drive", str(resolved_drive), "eject"], None))
        candidates.append(([DRUTIL_BIN, "-drive", str(resolved_drive), "tray", "open"], None))
        candidates.append(([DRUTIL_BIN, "-drive", str(resolved_drive), "tray", "eject"], None))
    else:
        candidates.append(([DRUTIL_BIN, "eject", "external"], None))
        candidates.append(([DRUTIL_BIN, "tray", "open"], None))
        candidates.append(([DRUTIL_BIN, "tray", "eject"], None))
    if disk_node:
        tray_open_cmd = (
            [DRUTIL_BIN, "-drive", str(resolved_drive), "tray", "open"]
            if resolved_drive is not None
            else [DRUTIL_BIN, "tray", "open"]
        )
        candidates.append(([DISKUTIL_BIN, "eject", "force", disk_node], tray_open_cmd))

    for cmd, followup_cmd in candidates:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        except (subprocess.TimeoutExpired, OSError):
            continue
        if r.returncode != 0:
            continue
        if followup_cmd is not None:
            try:
                subprocess.run(followup_cmd, capture_output=True, text=True, timeout=15)
            except (subprocess.TimeoutExpired, OSError):
                pass
        verified_empty = _verify_drive_empty(resolved_drive)
        if verified_empty is True or (verified_empty is None and resolved_drive is None):
            print(DISC_EJECTED_MARKER, flush=True)
            sys.stdout.flush()
            append_log(args, f"OK    {DISC_EJECTED_MARKER}")
            _trigger_post_eject_notifications()
            return True

    print(f"{C.YLW}{DISC_EJECT_FAILED_MARKER}{C.R}", flush=True)
    sys.stdout.flush()
    append_log(args, f"WARN  {DISC_EJECT_FAILED_MARKER}")
    _trigger_post_eject_notifications()
    return False


def eject(
    args,
    *,
    drutil_drive: int | None = None,
    device_node: str | None = None,
) -> bool:
    """Eject the disc in the targeted drive and return True only when confirmed."""
    return bool(eject_disc(args, drutil_drive=drutil_drive, device_node=device_node))


def beep(args, ok: bool) -> None:
    """Play a non-blocking macOS system sound unless `--no-sound` is set."""
    if getattr(args, "no_sound", False):
        return
    sound = (
        "/System/Library/Sounds/Glass.aiff"
        if ok
        else "/System/Library/Sounds/Sosumi.aiff"
    )
    try:
        subprocess.Popen(
            ["afplay", sound], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
    except OSError:
        pass
