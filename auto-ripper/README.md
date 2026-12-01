# `auto-ripper` — Zero-Touch Optical Disc Auto-Ripper Daemon

`auto-ripper` is a pure-stdlib Python daemon designed to run under macOS `launchd` (`WatchPaths` on `/Volumes` + periodic fallback scan) and turn a multi-drive Mac into a zero-touch optical disc ripping station backed by `burndvd`.

## What It Does

- **Strict physical optical verification:** Distinguishes real physical UHD / Blu-ray / DVD video mounts (`BDMV`, `VIDEO_TS`, `HVDVD_TS`, UDF/ISO9660) from SMB/NFS network shares, local APFS/HFS/exFAT volumes, and non-video data discs.
- **Fast mount-settle debounce & flock safety:** Polls until a newly inserted disc settles, then guards every scan and per-disc launch with non-blocking OS `flock` lockfiles so simultaneous `WatchPaths` bursts never double-launch a drive.
- **Stable N-drive slot identity (`drive_monitor.py`):** Tracks physical optical serials and USB bridge serials separately (`BURNDVD_DRIVE_SERIAL` + `BURNDVD_USB_SERIAL`) and maintains a `0600` slot identity map so 2, 3, or N identical optical drives (e.g., Verbatim BU40N) never collide or misattribute active rips when `makemkvcon` shifts `disc:N` indices.
- **Simultaneous dual-drive TV-DVD awareness:** Recognizes TV show seasons and disc numbers across volume labels, coordinates against live `burndvd` TV episode slot reservations, and prevents concurrent Disc 1 + Disc 2 rips from claiming overlapping episode numbers.
- **Optional catalog matching & non-destructive tracker sync (`catalog_matcher.py`):** Fuzzy-matches noisy studio disc volume labels (`THE_SILENCE_OF_THE_LAMBS_UHD`, `MULHOLLAND_DR`, `GODFATHER_CODA_UHD_WW`, etc.) against a cached `0600` reference catalog + persistent `disc_aliases.json` (and optional Google Sheets sync via `gws`). Refuses to guess on generic studio labels (`BDROM`, `DVDVIDEO`) or close ties.
- **Duplicate skip & persistent bad-disc cooldown:** Skips discs already present in the target media library or actively ripping, and puts defective/failing discs on a persistent `0600` cooldown so a scratched disc never triggers an infinite rip loop.

## Modules

- `auto_ripper.py` — CLI & daemon (`scan`, `status`, `dry-run`, `alias`, `cooldown`, `sync-catalog`)
- `drive_monitor.py` — Read-only hardware/process monitor (never invokes `makemkvcon`), N-drive slot identity resolver, NAS library scanner, and detached `burndvd` job launcher
- `catalog_matcher.py` — Local `0600` reference catalog cache, studio-label normalizer, fuzzy matcher, alias store, rip ledger, and optional non-destructive Google Sheets sync
- `com.burndvd.auto-ripper.plist.example` — Ready-to-customize macOS `launchd` LaunchAgent template

## Configuration (Environment Variables)

| Variable | Default | Purpose |
| --- | --- | --- |
| `BURNDVD_ROOT` | Parent `burndvd-makemkv` repo | Path to `burndvd` checkout (`bin/burndvd`, `src/`) |
| `BURNDVD_MEDIA_ROOT` | `/private/nas/media` | Target library root (`Movies/`, `Movies 4K/`, `TV Shows/`, etc.) |
| `BURNDVD_LOGS_DIR` | `~/logs` | Directory for per-rip `burndvd-*.log` files |
| `BURNDVD_CACHE_DIR` | `~/.cache/burndvd` | Shared `burndvd` state, lock, and slot-reservation cache |
| `BURNDVD_PYTHON_BIN` | Current `sys.executable` | Python 3.11+ interpreter used for detached `burndvd` launches |
| `BURNDVD_TRACKER_SHEET_ID` | *(unset)* | Optional Google Sheet ID for catalog matching & non-destructive sync |
| `BURNDVD_GWS_BIN` | `gws` on `PATH` | Optional `gws` CLI binary for Google Sheets sync |
| `BURNDVD_GWS_CONFIG_DIR` | `~/.config/gws` | Optional `gws` config directory |

## Quickstart

```bash
# Dry-run scan without launching rips or modifying state
python3 auto-ripper/auto_ripper.py scan --dry-run

# Inspect drive status, active rips, unmatched volumes, and cooldowns
python3 auto-ripper/auto_ripper.py status

# Bind a generic/unmatched disc volume label to a canonical title
python3 auto-ripper/auto_ripper.py alias BDROM "Heat (1995)"

# Install as a macOS LaunchAgent (edit paths first)
cp auto-ripper/com.burndvd.auto-ripper.plist.example ~/Library/LaunchAgents/com.burndvd.auto-ripper.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.burndvd.auto-ripper.plist
```

## Running Tests

```bash
pytest auto-ripper/tests
```
