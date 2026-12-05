"""Title selection, play-all detection/corroboration/splitting, and empirical frame verification."""

from __future__ import annotations

import glob
import json
import re
import shutil
import subprocess
from collections.abc import Iterable
from pathlib import Path

from burndvd import metadata as _metadata
from burndvd.config import (
    ALT_DEDUP_DUR_TOL_S,
    ALT_DEDUP_OFFSETS,
    C,
    EP_BONUS_MEDIAN_RATIO,
    EP_BONUS_MIN_COUNT,
    EXTRAS_MIN_DUR_S,
    FFMPEG_BIN,
    MKVMERGE_BIN,
    LOCAL_STAGING_BASE,
    MOVIE_ALT_CUT_MIN_RATIO,
    PARALLEL_RIP_RESERVE_GB,
    PLAY_ALL_BYTE_TOL,
    PLAY_ALL_MIN_PARTS,
    PLAY_ALL_MIN_RATIO,
    PLAY_ALL_SUM_TOL,
    PLAY_ALL_VERIFY_OFFSETS,
    PLAYALL_EP_MAX_S,
    PLAYALL_EP_MIN_S,
    PLAYALL_MAX_STRIDE,
    PLAYALL_MIN_SHAPE_RATIO,
    PLAYALL_MIN_TOTAL_S,
    PLAYALL_SPREAD_TOL_S,
    STAGING_GROWTH_FACTOR,
    STAGING_HEADROOM_GB,
    TV_MIN_DUR_S,
    fmt_dur,
    sanitize,
)
from burndvd.drive import append_log
from burndvd.models import QueueItem
from burndvd.probe import (
    _title_size_bytes,
    disc_label,
    ffprobe_dur_s,
    parse_duration,
    title_num_from_filename,
)


def movie_part_from_notes(notes: str) -> int | None:
    """Extract an explicit PT/PART number from a physical-disc label recorded in notes."""
    match = re.search(
        r"(?:^|[^A-Z0-9])(?:PT|PART)[._ -]*(\d{1,2})(?:$|[^0-9])",
        notes,
        re.IGNORECASE,
    )
    if not match:
        return None
    part_n = int(match.group(1))
    return part_n if part_n > 0 else None


def movie_filename(item: QueueItem, disc_n: int) -> str:
    """Compute canonical Plex/Jellyfin movie filename (preserving PT/PART and multi-disc)."""
    base = sanitize(item.title)
    physical_part = movie_part_from_notes(item.notes)
    if physical_part is not None:
        quality = " - [Bluray-2160p]" if item.format.upper() == "4K" else ""
        return f"{base}{quality} - pt{physical_part}.mkv"
    if item.discs > 1:
        return f"{base} - disc{disc_n}.mkv"
    return f"{base}.mkv"


def disc_n_from_label(info: dict) -> int | None:
    label = disc_label(info)
    m_compact = re.search(
        r"(?<![A-Za-z0-9])(?:season|s)[\s_.:-]*\d{1,2}[\s_.:-]*(?:disc|disk|d)[\s_.:-]*0*(\d{1,2})(?=$|[^0-9])",
        label,
        re.IGNORECASE,
    )
    if m_compact:
        return int(m_compact.group(1))
    m = re.search(
        r"(?<![A-Za-z0-9])(?:disc|disk|d)[\s_.:-]*0*(\d{1,2})(?=$|[^0-9])",
        label,
        re.IGNORECASE,
    )
    return int(m.group(1)) if m else None


def season_n_from_label(info: dict) -> int | None:
    match = re.search(
        r"(?<![A-Za-z0-9])(?:season|s)[\s_.:-]*0*(\d{1,2})(?=$|[^0-9])",
        disc_label(info),
        re.IGNORECASE,
    )
    return int(match.group(1)) if match else None


def bound_physical_disc(item: QueueItem, info: dict, queue_disc_n: int) -> int:
    """Bind contracted TV rows to an independently observed title/season/disc tuple."""
    detected = disc_n_from_label(info)
    if item.type != "tv-season":
        return detected if detected is not None else queue_disc_n
    if item.expected_disc_episodes == 0:
        return detected if detected is not None else queue_disc_n
    label = disc_label(info)
    normalized_label = re.sub(r"[^a-z0-9]+", "", label.casefold())
    normalized_title = re.sub(r"[^a-z0-9]+", "", item.title.casefold())
    if not normalized_title or normalized_title not in normalized_label:
        raise ValueError(
            f"physical TV title mismatch: expected {item.title!r}, label reports {label!r}"
        )
    detected_season = season_n_from_label(info)
    if detected_season is None:
        raise ValueError(
            "cannot verify physical TV season: MakeMKV label has no season number"
        )
    if detected_season != item.season:
        raise ValueError(
            "physical TV season mismatch: "
            f"contract expects season {item.season}, label reports {detected_season}"
        )
    if detected is None:
        raise ValueError(
            "cannot verify physical TV disc: MakeMKV label has no disc number"
        )
    if detected != item.expected_physical_disc:
        raise ValueError(
            "physical TV disc mismatch: "
            f"contract expects disc {item.expected_physical_disc}, "
            f"label reports {detected}"
        )
    return item.expected_physical_disc


def automatic_review_contract_error(item: QueueItem, info: dict) -> str | None:
    """Require an exact built-in metadata registry match for automatic review routing."""
    if item.type != "tv-season":
        return "automatic review is only valid for TV seasons"
    try:
        contract = _metadata.episode_contract(
            item.title, item.season, disc_label(info)
        )
    except (AttributeError, TypeError, ValueError) as exc:
        return f"cannot verify automatic-review metadata contract: {exc}"
    if contract is None:
        return (
            "automatic review requires a registry-recognized physical-disc "
            "metadata contract"
        )
    queued = {
        "disc": item.expected_physical_disc,
        "episode_start": item.episode_start,
        "expected_disc_episodes": item.expected_disc_episodes,
        "expected_episodes": item.expected_episodes,
        "expected_title_ids": list(item.expected_title_ids),
    }
    expected = {
        "disc": int(contract["disc"]),
        "episode_start": int(contract["episode_start"]),
        "expected_disc_episodes": int(contract["expected_disc_episodes"]),
        "expected_episodes": int(contract["expected_episodes"]),
        "expected_title_ids": [int(value) for value in contract["expected_title_ids"]],
    }
    if queued != expected:
        return (
            "automatic-review queue contract does not match the verified "
            f"metadata registry: queued={queued}, expected={expected}"
        )
    return None


def loose_match(label: str, expected: str) -> bool:
    """Fuzzy substring match between disc volume label and expected item title."""
    norm = lambda s: re.sub(r"[^a-z0-9]+", "", s.lower())
    expected_no_year = re.sub(r"\s*\(\d{4}\)\s*$", "", expected or "")
    a = norm(label)
    b = norm(expected)
    b_no_year = norm(expected_no_year)
    if not a or not b:
        return False
    if a == b or (b_no_year and a == b_no_year):
        return True
    if len(a) < 6 or len(b) < 6:
        return False
    return a in b or b in a or (bool(b_no_year) and len(b_no_year) >= 6 and (a in b_no_year or b_no_year in a))


def partition_episode_contract(
    paths: list[Path], item: QueueItem
) -> tuple[list[Path], list[Path], list[int]]:
    """Apply exact physical title-ID contract while preserving disc order."""
    if item.expected_disc_episodes == 0:
        return paths, [], []
    if not item.expected_title_ids:
        selected = paths[: item.expected_disc_episodes]
        return selected, paths[item.expected_disc_episodes :], []
    by_title = {title_num_from_filename(path.name): path for path in paths}
    missing = [
        title_id for title_id in item.expected_title_ids if title_id not in by_title
    ]
    if missing:
        return [], paths, missing
    selected = [by_title[title_id] for title_id in item.expected_title_ids]
    return selected, [path for path in paths if path not in selected], []


def _median(xs: list[float] | list[int]) -> float:
    s = sorted(xs)
    n = len(s)
    if not n:
        return 0
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


TV_OUTLIER_MEDIAN_RATIO = max(EP_BONUS_MEDIAN_RATIO, 0.60)
TV_OUTLIER_MIN_COUNT = max(EP_BONUS_MIN_COUNT, 3)

SEASON_BAND_LOW_RATIO = 0.65
SEASON_BAND_HIGH_RATIO = 1.45
SEASON_PLAYALL_RATIO = 1.85
SEASON_MEDIAN_MIN_S = 600.0
SEASON_MEDIAN_MAX_S = 7200.0
_SEASON_EP_MKV_RE = re.compile(r"S\d+E\d+.*\.mkv$", re.IGNORECASE)


def _season_episode_bounds(season_median_s: float) -> tuple[float, float, float]:
    """Return `(low_s, high_s, playall_s)` anchored on an existing season median."""
    med = float(season_median_s)
    low = med * SEASON_BAND_LOW_RATIO
    if med >= TV_MIN_DUR_S:
        low = max(float(TV_MIN_DUR_S), low)
    high = med * SEASON_BAND_HIGH_RATIO
    playall = med * SEASON_PLAYALL_RATIO
    return low, high, playall


def existing_season_median_dur_s(
    season_dir: Path | str | None,
    *,
    sample_limit: int = 5,
    probe_fn=None,
) -> float | None:
    """Return median duration (s) of existing `SxxEyy` episodes in `season_dir`, or None."""
    if not season_dir or sample_limit <= 0:
        return None
    sdir = Path(season_dir)
    if not sdir.is_dir():
        return None
    candidates: list[Path] = []
    try:
        for entry in sdir.iterdir():
            if not _SEASON_EP_MKV_RE.search(entry.name):
                continue
            try:
                if not entry.is_file() or entry.stat().st_size <= 0:
                    continue
            except OSError:
                continue
            candidates.append(entry)
    except OSError:
        return None
    if len(candidates) < 2:
        return None
    candidates.sort(key=lambda p: p.name.casefold())
    if len(candidates) > sample_limit:
        if sample_limit == 1:
            sampled = [candidates[-1]]
        else:
            n = len(candidates)
            idxs = [
                round(i * (n - 1) / (sample_limit - 1))
                for i in range(sample_limit)
            ]
            sampled = [candidates[idx] for idx in idxs]
    else:
        sampled = candidates
    probe = ffprobe_dur_s if probe_fn is None else probe_fn
    durs: list[float] = []
    for path in sampled:
        try:
            dur = float(probe(str(path)))
        except Exception:
            continue
        if SEASON_MEDIAN_MIN_S <= dur <= SEASON_MEDIAN_MAX_S:
            durs.append(dur)
    if len(durs) < 2:
        return None
    return float(_median(durs))


TV_GROUP_OUTLIER_RATIO = 0.85
TV_TIGHT_CLUSTER_MIN_COUNT = 5
TV_TIGHT_CLUSTER_RATIO = 0.80
_TITLE_GROUP_RE = re.compile(r"^([A-Za-z]+\d+)_t\d+", re.IGNORECASE)


def _title_group_prefix(title_meta: dict) -> str | None:
    """Extract DVD VTS/title-set group prefix (e.g. 'B1', 'E1') from MakeMKV title metadata."""
    if not isinstance(title_meta, dict):
        return None
    for key in (27, 2):
        val = str(title_meta.get(key) or "").strip()
        if not val:
            continue
        m = _TITLE_GROUP_RE.match(val)
        if m:
            return m.group(1).upper()
    return None


def _extract_title_groups(info: dict) -> dict[int, str]:
    groups: dict[int, str] = {}
    for tid, tmeta in (info.get("titles") or {}).items():
        grp = _title_group_prefix(tmeta)
        if grp:
            groups[tid] = grp
    return groups


def episode_bonus_split(
    cand: list[tuple[int, int]],
    *,
    protected_ids: Iterable[int] | None = None,
    ratio: float | None = None,
    season_median_s: float | None = None,
    title_groups: dict[int, str] | None = None,
) -> tuple[list[int], list[int], float | None]:
    """Split episode candidates into `(episode_ids, bonus_ids, threshold_s)`.

    When `season_median_s` is provided, anchors the episode floor on the
    existing season median (`max(TV_MIN_DUR_S, 0.65 * season_median_s)` unless
    `season_median_s < TV_MIN_DUR_S`). Otherwise demotes short duration
    outliers (`duration_s < 0.60 * median`) to Extras once at least 3 episode
    candidates establish a reliable runtime cluster. Additionally, when DVD
    title-group prefixes (`B1_` vs `E1_`) or a tight multi-episode runtime
    cluster (>=5 episodes within +/-10% of median) identify a noticeably shorter
    bonus featurette (e.g. 16m35s featurette alongside 22m sitcom episodes and a
    28m extended pilot), demotes the short outlier while preserving extended
    episodes and any `protected_ids`.
    """
    if not cand:
        return [], [], None
    protected = set(protected_ids or ())
    if season_median_s is not None and season_median_s > 0:
        low, _high, _playall = _season_episode_bounds(season_median_s)
        thr: float | None = low if ratio is None else float(ratio) * float(season_median_s)
        eps = sorted(t for t, d in cand if d >= thr or t in protected)
        bonus = sorted(t for t, d in cand if d < thr and t not in protected)
    elif len(cand) < TV_OUTLIER_MIN_COUNT:
        return sorted(t for t, _ in cand), [], None
    else:
        eff_ratio = TV_OUTLIER_MEDIAN_RATIO if ratio is None else ratio
        thr = eff_ratio * _median([d for _, d in cand])
        eps = sorted(t for t, d in cand if d >= thr or t in protected)
        bonus = sorted(t for t, d in cand if d < thr and t not in protected)

    if ratio is None and len(eps) >= 4:
        dur_by_tid = {t: d for t, d in cand}
        eps_set = set(eps)
        extra_demoted: set[int] = set()

        # Rule A: Dominant DVD VTS/title-group prefix (e.g. 7x B1_ episodes vs 1x shorter E1_ featurette)
        if title_groups:
            group_counts: dict[str, list[int]] = {}
            for t in eps:
                grp = title_groups.get(t)
                if grp:
                    group_counts.setdefault(grp, []).append(t)
            if group_counts:
                dom_grp, dom_tids = max(group_counts.items(), key=lambda kv: len(kv[1]))
                if len(dom_tids) >= 3 and len(dom_tids) * 2 >= len(eps):
                    dom_med = _median([dur_by_tid[t] for t in dom_tids])
                    grp_thr = TV_GROUP_OUTLIER_RATIO * dom_med
                    for t in eps:
                        if t in protected:
                            continue
                        t_grp = title_groups.get(t)
                        if t_grp and t_grp != dom_grp and dur_by_tid[t] < grp_thr:
                            extra_demoted.add(t)

        # Rule B: Tight multi-episode runtime cluster (>=5 tightly-clustered episodes within +/-10%)
        rem_eps = [t for t in eps if t not in extra_demoted]
        if len(rem_eps) >= TV_TIGHT_CLUSTER_MIN_COUNT + 1:
            rem_med = _median([dur_by_tid[t] for t in rem_eps])
            core = [dur_by_tid[t] for t in rem_eps if 0.90 * rem_med <= dur_by_tid[t] <= 1.10 * rem_med]
            if len(core) >= TV_TIGHT_CLUSTER_MIN_COUNT:
                core_med = _median(core)
                tight_thr = TV_TIGHT_CLUSTER_RATIO * core_med
                for t in rem_eps:
                    if t not in protected and dur_by_tid[t] < tight_thr:
                        extra_demoted.add(t)

        if extra_demoted:
            eps = sorted(eps_set - extra_demoted)
            bonus = sorted(set(bonus) | extra_demoted)

    return eps, bonus, thr


PLAYALL_PRIMARY_MIN_RATIO = 2.5


def _standalone_covers_playall(
    pa_dur: float,
    standalone_durs: list[float],
    *,
    expected_disc_episodes: int | None = None,
) -> bool:
    """Return True only when standalone non-play-all titles genuinely cover a Play-All.

    Requires at least `PLAY_ALL_MIN_PARTS` standalone episode titles (and at least
    `expected_disc_episodes` when known) whose combined duration is at least
    `PLAYALL_OTHER_SUM_MIN_RATIO` (75%) of the Play-All title's duration.
    """
    if pa_dur <= 0:
        return False
    if len(standalone_durs) < PLAY_ALL_MIN_PARTS:
        return False
    if expected_disc_episodes is not None and expected_disc_episodes > 0:
        if len(standalone_durs) < int(expected_disc_episodes):
            return False
    return sum(standalone_durs) >= PLAYALL_OTHER_SUM_MIN_RATIO * float(pa_dur)


def _primary_playall_title_id(
    info: dict,
    *,
    season_median_s: float | None = None,
    protected_ids: Iterable[int] | None = None,
    expected_disc_episodes: int | None = None,
    play_all: set[int] | None = None,
) -> int | None:
    """Return the sole primary Play-All title ID when episodes live inside one Play-All
    title alongside only partial duplicate episodes or bonus featurettes.

    Returns None when standalone episodes cover the Play-All (>=75% duration and
    expected_disc_episodes if known), when multiple long titles compete, when a
    contracted expected_title_ids list protects other titles, or when the long
    title could be a 2-part extended episode (< 2.5x other episode titles / median).
    """
    titles = info.get("titles", {}) if isinstance(info, dict) else {}
    if not titles:
        return None
    protected = set(protected_ids or ())
    if play_all is None:
        play_all = play_all_title_ids(
            info,
            season_median_s=season_median_s,
            protected_ids=protected,
            expected_disc_episodes=expected_disc_episodes,
        )
    all_durs = [
        (tid, parse_duration(t.get(9, "0:00:00")))
        for tid, t in titles.items()
    ]
    min_total = _playall_min_total_s(season_median_s)
    longs = [
        (tid, d)
        for tid, d in all_durs
        if tid not in play_all and d >= min_total
    ]
    if len(longs) != 1:
        return None
    pa_tid, pa_dur = longs[0]
    if protected and (protected - {pa_tid}):
        return None
    season_bounds = (
        _season_episode_bounds(season_median_s)
        if (season_median_s is not None and season_median_s > 0)
        else None
    )
    ep_floor = season_bounds[0] if season_bounds is not None else float(TV_MIN_DUR_S)
    other_durs = [
        float(d)
        for tid, d in all_durs
        if tid != pa_tid and tid not in play_all and d >= ep_floor
    ]
    if _standalone_covers_playall(
        pa_dur, other_durs, expected_disc_episodes=expected_disc_episodes
    ):
        return None
    if season_median_s is not None and season_median_s > 0:
        if pa_dur < PLAYALL_PRIMARY_MIN_RATIO * float(season_median_s):
            return None
    if other_durs and pa_dur < PLAYALL_PRIMARY_MIN_RATIO * max(other_durs):
        return None
    return pa_tid


def _standalone_segments_cover_candidate(
    info: dict,
    cand_tid: int,
    standalone_tids: Iterable[int],
) -> bool | None:
    """Return True/False when MakeMKV segment maps (attr 26) prove whether standalone
    titles actually cover `cand_tid` (real play-all compilation) vs `cand_tid` holding
    its own unique episode segments (e.g. a 46m two-part or 92m four-part special).
    Returns None when segment maps are unavailable so duration heuristics still apply.
    """
    titles = info.get("titles") or {}
    cand_raw = str((titles.get(cand_tid) or {}).get(26) or "").strip()
    if not cand_raw:
        return None
    cand_segs = {tok.strip() for tok in cand_raw.split(",") if tok.strip()}
    if not cand_segs:
        return None

    seg_freq: dict[str, int] = {}
    standalone_union: set[str] = set()
    mapped_count = 0
    for stid in standalone_tids:
        if stid == cand_tid:
            continue
        raw = str((titles.get(stid) or {}).get(26) or "").strip()
        if not raw:
            continue
        segs = {tok.strip() for tok in raw.split(",") if tok.strip()}
        if not segs:
            continue
        mapped_count += 1
        standalone_union |= segs
        for tok in segs:
            seg_freq[tok] = seg_freq.get(tok, 0) + 1
    if mapped_count < 2:
        return None

    shared_wrappers = {tok for tok, cnt in seg_freq.items() if cnt >= 2}
    cand_body = cand_segs - shared_wrappers
    if not cand_body:
        cand_body = cand_segs
    covered = len(cand_body & standalone_union) / float(len(cand_body))
    return covered >= 0.60


def play_all_title_ids(
    info: dict,
    *,
    season_median_s: float | None = None,
    protected_ids: Iterable[int] | None = None,
    expected_disc_episodes: int | None = None,
) -> set[int]:
    """Identify titles judged to be redundant 'play all' compilations of episode subsets.

    Handles both single and dual equal-length play-alls by filtering eligible
    part lengths per-part (`d >= PLAY_ALL_MIN_RATIO * od`) rather than comparing
    against `max(others)`. When `season_median_s` is provided, short bonus
    featurettes below the season episode floor are excluded from subset sums,
    in-band episodes (`<= 1.85 * season_median_s`) are never misclassified as
    play-alls, and titles exceeding `1.85 * season_median_s` are classified as
    redundant play-alls ONLY when standalone in-band episodes genuinely cover
    >= 75% of the play-all duration (and `expected_disc_episodes` when known).
    Never overrides `protected_ids`.
    """
    protected = set(protected_ids or ())
    all_durs = [
        (tid, parse_duration(t.get(9, "0:00:00")))
        for tid, t in info["titles"].items()
    ]
    season_bounds = (
        _season_episode_bounds(season_median_s)
        if (season_median_s is not None and season_median_s > 0)
        else None
    )
    ep_floor = season_bounds[0] if season_bounds is not None else float(TV_MIN_DUR_S)
    durs = [(tid, d) for tid, d in all_durs if d >= ep_floor]
    out: set[int] = set()

    def proper_subset_sum_matches(
        target: int, parts: list[int], min_parts: int
    ) -> bool:
        n = len(parts)
        if n < min_parts or target <= 0 or n > 20:
            return False
        tol = max(int(target * PLAY_ALL_SUM_TOL), 30)
        for mask in range(1, 1 << n):
            if bin(mask).count("1") < min_parts:
                continue
            s = 0
            for i in range(n):
                if mask & (1 << i):
                    s += parts[i]
                    if s > target + tol:
                        break
            if abs(s - target) <= tol:
                return True
        return False

    if len(durs) >= PLAY_ALL_MIN_PARTS + 1:
        for tid, d in durs:
            if season_bounds is not None and d <= season_bounds[2]:
                # Never brand an in-band single-episode duration as a play-all
                # compilation of shorter titles.
                continue
            others_pairs = [(otid, od) for otid, od in durs if otid != tid]
            eligible_pairs = [(otid, od) for otid, od in others_pairs if d >= PLAY_ALL_MIN_RATIO * od]
            eligible = [od for _, od in eligible_pairs]
            if len(eligible) < PLAY_ALL_MIN_PARTS:
                continue
            if _standalone_segments_cover_candidate(info, tid, [otid for otid, _ in eligible_pairs]) is False:
                continue
            if expected_disc_episodes is not None and expected_disc_episodes > 0:
                durs_tids = {otid for otid, _ in durs}
                extra_protected = sum(
                    1
                    for ptid in protected
                    if ptid != tid and ptid not in durs_tids and ptid in info["titles"]
                )
                if (
                    d >= _playall_min_total_s(season_median_s)
                    and (len(eligible) + extra_protected) < int(expected_disc_episodes)
                ):
                    continue
            s_all = sum(eligible)
            if s_all > 0 and abs(d - s_all) / s_all <= PLAY_ALL_SUM_TOL:
                out.add(tid)
                continue
            if proper_subset_sum_matches(d, eligible, min_parts=3):
                out.add(tid)

    if season_bounds is not None:
        low, high, playall_thr = season_bounds
        in_band_pairs = [
            (tid, float(d))
            for tid, d in all_durs
            if tid not in out and low <= d <= high
        ]
        in_band_tids = [tid for tid, _ in in_band_pairs]
        in_band_durs = [d for _, d in in_band_pairs]
        for tid, d in all_durs:
            if d > playall_thr and _standalone_covers_playall(
                d,
                in_band_durs,
                expected_disc_episodes=expected_disc_episodes,
            ):
                if _standalone_segments_cover_candidate(info, tid, in_band_tids) is False:
                    continue
                out.add(tid)

    # Segment-exact play-all pass: catch disc-wide play-all titles that combine
    # single episodes + multi-part specials (e.g. 3 singles + 1 four-part finale)
    # whenever shorter standalone titles cover the candidate body segments AND duration.
    if len(durs) >= 3:
        for tid, d in sorted(durs, key=lambda kv: kv[1], reverse=True):
            if tid in out or tid in protected:
                continue
            shorter = [(otid, od) for otid, od in durs if otid != tid and otid not in out and od < d * 0.90]
            if len(shorter) < 2:
                continue
            if sum(od for _, od in shorter) < d * 0.85:
                continue
            if _standalone_segments_cover_candidate(info, tid, [otid for otid, _ in shorter]) is True:
                out.add(tid)

    if protected:
        out.difference_update(protected)
    return out


def _title_video_height(info: dict, tid: int) -> int:
    """Return primary video stream height from MakeMKV SINFO attr 19 (e.g. '1920x1080' -> 1080), or 0."""
    streams = (info.get("streams") or {}).get(tid) or {}
    if isinstance(streams, dict):
        for sdata in streams.values():
            if not isinstance(sdata, dict):
                continue
            res = str(sdata.get(19) or "").strip()
            m = re.match(r"^(\d{3,4})x(\d{3,4})$", res)
            if m:
                return int(m.group(2))
    return 0


def _mpls_num(tmeta: dict) -> int | None:
    src = str((tmeta or {}).get(16) or "").strip()
    m = re.match(r"^0*(\d+)\.mpls$", src, re.IGNORECASE)
    return int(m.group(1)) if m else None


def _dedup_and_order_tv_episode_titles(
    eps: list[int],
    info: dict,
    *,
    protected: set[int],
    play_all: set[int],
) -> list[int]:
    """Drop strict-subset duplicate playlists (e.g. no-intro copies) and SD extras on HD TV discs,
    and preserve canonical play-all / MPLS episode order when subsets were removed."""
    if len(eps) < 2:
        return list(eps)
    titles = info.get("titles") or {}

    # 1. Drop SD bonus featurettes mixed into HD Blu-ray TV episode clusters (e.g. 1.1 GB 480p vs 5.0 GB 1080p)
    sizes = {tid: _title_size_bytes(titles.get(tid) or {}) for tid in eps}
    heights = {tid: _title_video_height(info, tid) for tid in eps}
    hd_sizes = [sizes[tid] for tid in eps if heights[tid] >= 1000 or sizes[tid] >= 2_500_000_000]
    if len(hd_sizes) >= 2:
        med_hd = _median([float(x) for x in hd_sizes])
        filtered_hd: list[int] = []
        for tid in eps:
            if tid in protected:
                filtered_hd.append(tid)
                continue
            h = heights[tid]
            sz = sizes[tid]
            is_sd_res = 0 < h < 720
            is_tiny_size = med_hd > 0 and 0 < sz < (0.40 * med_hd)
            if is_sd_res or is_tiny_size:
                continue
            filtered_hd.append(tid)
        if filtered_hd:
            eps = filtered_hd

    # 2. Drop strict-subset and exact-duplicate segment-map playlists (e.g. Avatar bare body {1087} vs full {1100,1086,1087})
    seg_sets: dict[int, set[str]] = {}
    durs: dict[int, int] = {}
    for tid in eps:
        tmeta = titles.get(tid) or {}
        seg_raw = str(tmeta.get(26) or "").strip()
        if seg_raw:
            seg_sets[tid] = _seg_tokens(seg_raw)
        durs[tid] = parse_duration(tmeta.get(9, "0:00:00"))

    dropped: set[int] = set()
    for a in eps:
        if a in protected or a not in seg_sets or not seg_sets[a]:
            continue
        sa = seg_sets[a]
        da = durs[a]
        for b in eps:
            if b == a or b in dropped or b not in seg_sets:
                continue
            sb = seg_sets[b]
            db = durs[b]
            # Strict subset: A is a trimmed/no-intro subset of similar-length episode B
            if sa < sb and (da <= 0 or db <= 0 or db <= 1.35 * da):
                dropped.add(a)
                break
            # Identical segment map: keep higher size / earlier tid
            if sa == sb and (sizes.get(b, 0) > sizes.get(a, 0) or (sizes.get(b, 0) == sizes.get(a, 0) and b < a)):
                dropped.add(a)
                break

    surviving = [tid for tid in eps if tid not in dropped]
    if not dropped or len(surviving) < 2:
        return surviving

    # 3. Order surviving titles by play-all segment sequence (authoritative disc playback order),
    # falling back to numeric .mpls order when all surviving titles are .mpls playlists.
    pa_seg_order: list[str] = []
    for pa_tid in sorted(play_all):
        pa_raw = str((titles.get(pa_tid) or {}).get(26) or "").strip()
        if pa_raw:
            pa_seg_order = [tok.strip() for tok in pa_raw.split(",") if tok.strip()]
            if len(pa_seg_order) >= len(surviving):
                break

    if pa_seg_order:
        # Shared intro/recap tokens appear in multiple episodes; use each title's non-shared body token(s)
        tok_freq: dict[str, int] = {}
        for tid in surviving:
            for tok in seg_sets.get(tid, ()):
                tok_freq[tok] = tok_freq.get(tok, 0) + 1
        pos_map = {tok: idx for idx, tok in enumerate(pa_seg_order)}

        def _pa_key(tid: int) -> tuple[int, int]:
            toks = seg_sets.get(tid, set())
            unique_toks = [t for t in toks if tok_freq.get(t, 0) == 1 and t in pos_map]
            if unique_toks:
                return (min(pos_map[t] for t in unique_toks), tid)
            any_toks = [t for t in toks if t in pos_map]
            if any_toks:
                return (max(pos_map[t] for t in any_toks), tid)
            return (10**9, tid)

        keys = [_pa_key(tid) for tid in surviving]
        if all(k[0] < 10**9 for k in keys):
            return sorted(surviving, key=_pa_key)

    mpls_vals = {tid: _mpls_num(titles.get(tid) or {}) for tid in surviving}
    if all(v is not None for v in mpls_vals.values()):
        return sorted(surviving, key=lambda tid: (mpls_vals[tid], tid))
    return surviving


def select_titles(
    item: QueueItem,
    info: dict,
    *,
    season_median_s: float | None = None,
) -> list[int]:
    """Choose the primary title IDs to rip for a movie, double-feature, or TV disc."""
    durs = [
        (tid, parse_duration(t.get(9, "0:00:00")))
        for tid, t in info["titles"].items()
    ]
    if not durs:
        return []
    if item.type == "double-feature":
        present = set(info["titles"].keys())
        return [f["title_id"] for f in item.features if f["title_id"] in present]
    if item.type == "movie":
        longest_tid, longest = max(durs, key=lambda x: x[1])
        if longest <= 0:
            return []

        def _title_bytes(tid: int) -> int:
            try:
                return int(info["titles"][tid].get(11, "0") or "0")
            except (TypeError, ValueError):
                return 0

        peers = [
            (tid, dur)
            for tid, dur in durs
            if dur >= longest * MOVIE_ALT_CUT_MIN_RATIO
        ]
        rated = [
            (tid, _title_bytes(tid) / dur)
            for tid, dur in peers
            if dur > 0 and _title_bytes(tid) > 0
        ]
        if len(rated) > 1:
            best_tid, best_rate = max(rated, key=lambda x: x[1])
            if best_tid != longest_tid:
                print(
                    f"  movie pick: t{best_tid:02d} "
                    f"({best_rate * 8 / 1e6:.1f} Mbps) over longer t{longest_tid:02d} "
                    f"-- higher bitrate wins on a same-feature alternate"
                )
            return [best_tid]
        return [longest_tid]

    protected = set(item.expected_title_ids or ())
    expected_eps = item.expected_disc_episodes or None
    play_all = play_all_title_ids(
        info,
        season_median_s=season_median_s,
        protected_ids=protected,
        expected_disc_episodes=expected_eps,
    )
    primary_pa = _primary_playall_title_id(
        info,
        season_median_s=season_median_s,
        protected_ids=protected,
        expected_disc_episodes=expected_eps,
        play_all=play_all,
    )
    if primary_pa is not None:
        return sorted({primary_pa} | (protected & set(info["titles"].keys())))
    min_dur: float = float(TV_MIN_DUR_S)
    if season_median_s is not None and 0 < season_median_s < TV_MIN_DUR_S:
        min_dur = _season_episode_bounds(season_median_s)[0]
    cand = [
        (tid, dur)
        for tid, dur in durs
        if (dur >= min_dur or tid in protected) and tid not in play_all
    ]
    eps, _bonus, _thr = episode_bonus_split(
        cand,
        protected_ids=item.expected_title_ids,
        season_median_s=season_median_s,
        title_groups=_extract_title_groups(info),
    )
    return _dedup_and_order_tv_episode_titles(
        eps,
        info,
        protected=protected,
        play_all=play_all,
    )


def log_title_audit(
    args,
    item: QueueItem,
    info: dict,
    title_ids: list[int],
    *,
    season_median_s: float | None = None,
) -> None:
    """Log the disc's full title table and keep/skip rationale to console and state log."""
    chosen = set(title_ids)
    expected_eps = item.expected_disc_episodes or None
    play_all = (
        play_all_title_ids(
            info,
            season_median_s=season_median_s,
            protected_ids=item.expected_title_ids,
            expected_disc_episodes=expected_eps,
        )
        if item.type not in ("movie", "double-feature")
        else set()
    )
    primary_pa = (
        _primary_playall_title_id(
            info,
            season_median_s=season_median_s,
            protected_ids=item.expected_title_ids,
            expected_disc_episodes=expected_eps,
            play_all=play_all,
        )
        if item.type not in ("movie", "double-feature")
        else None
    )
    bonus_gate: set[int] = set()
    if item.type not in ("movie", "double-feature"):
        min_dur: float = float(TV_MIN_DUR_S)
        if season_median_s is not None and 0 < season_median_s < TV_MIN_DUR_S:
            min_dur = _season_episode_bounds(season_median_s)[0]
        _cand = [
            (tid, parse_duration(info["titles"][tid].get(9, "0:00:00")))
            for tid in info["titles"]
            if parse_duration(info["titles"][tid].get(9, "0:00:00")) >= min_dur
            and tid not in play_all
        ]
        _eps, _bonus_ids, _thr = episode_bonus_split(
            _cand,
            protected_ids=item.expected_title_ids,
            season_median_s=season_median_s,
            title_groups=_extract_title_groups(info),
        )
        bonus_gate = set(_bonus_ids)
    floor = TV_MIN_DUR_S if item.type != "movie" else 0
    rows = []
    for tid in sorted(info["titles"].keys()):
        t = info["titles"][tid]
        dur_s = parse_duration(t.get(9, "0:00:00"))
        name = t.get(2) or t.get(27) or "(unnamed)"
        size = t.get(10, "?")
        kept = tid in chosen
        if kept:
            reason = "KEEP"
        elif item.type == "movie":
            reason = "skip (not longest title)"
        elif primary_pa is not None and tid != primary_pa:
            reason = f"skip (superseded by primary play-all t{primary_pa:02d})"
        elif tid in bonus_gate:
            reason = "skip (short vs disc median -> Extras)"
        elif tid in play_all:
            reason = "skip (play-all?)"
        elif dur_s < floor:
            tier = "extra" if dur_s >= EXTRAS_MIN_DUR_S else "noise"
            reason = f"skip <{floor}s TV floor ({tier})"
        else:
            reason = "skip"
        rows.append((tid, dur_s, name, size, kept, reason))
        print(
            f"  {C.D}t{tid:02d}  {fmt_dur(dur_s):>7}  {size:>9}  "
            f"{'KEEP' if kept else 'skip'}  {name}{C.R}"
        )
    disc_n = disc_n_from_label(info) or "?"
    for tid, dur_s, name, size, kept, reason in rows:
        append_log(
            args,
            f"TITLE {item.title} S{item.season:02d}D{disc_n} "
            f"t{tid:02d} {fmt_dur(dur_s)} ({dur_s}s) {size} {reason} | {name}",
        )


def _play_all_structurally_corroborated(
    pa_dur: int,
    pa_bytes: int,
    non_play_all_eps: list[tuple[int, int, int]],
) -> bool:
    """True only when a duration-flagged play-all is structurally corroborated for
    pre-rip skipping (>= 3 episodes + matching duration subset + byte-total agreement)."""
    if len(non_play_all_eps) < 3 or pa_dur <= 0:
        return False
    eligible = [
        (tid, dur, sz)
        for tid, dur, sz in non_play_all_eps
        if pa_dur >= PLAY_ALL_MIN_RATIO * dur
    ]
    if len(eligible) < 3:
        return False

    def _bytes_ok(subset: list[tuple[int, int, int]]) -> bool:
        if pa_bytes <= 0:
            return True
        if any(sz <= 0 for _, _, sz in subset):
            return True
        sum_b = sum(sz for _, _, sz in subset)
        return sum_b > 0 and abs(pa_bytes - sum_b) / sum_b <= PLAY_ALL_BYTE_TOL

    total_dur = sum(dur for _, dur, _ in eligible)
    if total_dur > 0 and abs(pa_dur - total_dur) / total_dur <= PLAY_ALL_SUM_TOL:
        if _bytes_ok(eligible):
            return True

    n = len(eligible)
    if n > 20:
        return False
    tol = max(int(pa_dur * PLAY_ALL_SUM_TOL), 30)
    for mask in range(1, 1 << n):
        if bin(mask).count("1") < 3:
            continue
        s = 0
        for i in range(n):
            if mask & (1 << i):
                s += eligible[i][1]
                if s > pa_dur + tol:
                    break
        if abs(s - pa_dur) <= tol:
            subset = [eligible[i] for i in range(n) if mask & (1 << i)]
            if _bytes_ok(subset):
                return True
    return False


def planned_rip_selectors(
    item: QueueItem,
    info: dict,
    title_ids: list[int],
    *,
    skip_extras: bool = False,
    season_median_s: float | None = None,
) -> tuple[list[str], set[int]]:
    """Return `(makemkvcon_selectors, skipped_play_all_ids)`.

    Never pre-skips any title in `item.expected_title_ids`, and only pre-skips
    structurally corroborated (>= 3 parts, matching byte totals) play-all titles
    or titles exceeding `1.85 * season_median_s` when an existing season median
    anchors real in-band episodes. When `skip_extras=True` for `tv-season`,
    omits bonus titles shorter than the episode floor (while still never
    omitting `item.expected_title_ids`).
    """
    if item.type == "movie":
        return [str(tid) for tid in title_ids], set()
    titles = info.get("titles", {}) if isinstance(info, dict) else {}
    if item.type == "tv-season" and titles:
        protected_tids = set(item.expected_title_ids or ())
        expected_eps = item.expected_disc_episodes or None
        play_all = play_all_title_ids(
            info,
            season_median_s=season_median_s,
            protected_ids=protected_tids,
            expected_disc_episodes=expected_eps,
        )
        skippable: set[int] = set()
        season_bounds = (
            _season_episode_bounds(season_median_s)
            if (season_median_s is not None and season_median_s > 0)
            else None
        )
        if play_all:
            non_play_all_eps = [
                (
                    tid,
                    parse_duration(title.get(9, "0:00:00")),
                    _title_size_bytes(title),
                )
                for tid, title in titles.items()
                if tid not in play_all
                and parse_duration(title.get(9, "0:00:00")) >= TV_MIN_DUR_S
            ]
            in_band_durs: list[float] = []
            if season_bounds is not None:
                low_s, high_s, _pa_s = season_bounds
                in_band_durs = [
                    float(parse_duration(title.get(9, "0:00:00")))
                    for tid, title in titles.items()
                    if tid not in play_all
                    and low_s <= parse_duration(title.get(9, "0:00:00")) <= high_s
                ]
            for pa_tid in play_all:
                if pa_tid in protected_tids:
                    continue
                pa_title = titles.get(pa_tid, titles.get(str(pa_tid)))
                pa_dur = parse_duration((pa_title or {}).get(9, "0:00:00"))
                pa_bytes = _title_size_bytes(pa_title)
                if _play_all_structurally_corroborated(
                    pa_dur, pa_bytes, non_play_all_eps
                ):
                    non_pa_tids = {tid for tid, _, _ in non_play_all_eps}
                    covered_durs = [float(d) for _, d, _ in non_play_all_eps] + [
                        float(parse_duration((titles.get(ptid) or {}).get(9, "0:00:00")))
                        for ptid in protected_tids
                        if ptid not in play_all
                        and ptid not in non_pa_tids
                        and ptid in titles
                    ]
                    if _standalone_covers_playall(
                        pa_dur,
                        covered_durs,
                        expected_disc_episodes=expected_eps,
                    ):
                        skippable.add(pa_tid)
                elif (
                    season_bounds is not None
                    and pa_dur > season_bounds[2]
                    and _standalone_covers_playall(
                        pa_dur,
                        in_band_durs,
                        expected_disc_episodes=expected_eps,
                    )
                ):
                    skippable.add(pa_tid)
        primary_pa = _primary_playall_title_id(
            info,
            season_median_s=season_median_s,
            protected_ids=protected_tids,
            expected_disc_episodes=expected_eps,
            play_all=play_all,
        )
        if skip_extras:
            if primary_pa is not None:
                keep_ids = sorted({primary_pa} | (protected_tids & set(titles.keys())))
                return [str(tid) for tid in keep_ids], skippable
            if title_ids:
                seen_keep: set[int] = set()
                keep_ids: list[int] = []
                for tid in title_ids:
                    if (
                        tid in titles
                        and (tid in protected_tids or tid not in skippable)
                        and tid not in seen_keep
                    ):
                        keep_ids.append(tid)
                        seen_keep.add(tid)
                for tid in sorted(protected_tids & set(titles.keys())):
                    if tid not in seen_keep:
                        keep_ids.append(tid)
                        seen_keep.add(tid)
                if keep_ids:
                    return [str(tid) for tid in keep_ids], skippable
            ep_floor = (
                season_bounds[0] if season_bounds is not None else float(TV_MIN_DUR_S)
            )
            keep_ids = sorted(
                tid
                for tid, title in titles.items()
                if tid not in skippable
                and (
                    tid in protected_tids
                    or parse_duration(title.get(9, "0:00:00")) >= ep_floor
                )
            )
            if keep_ids:
                return [str(tid) for tid in keep_ids], skippable
        elif skippable:
            keep_ids = sorted(
                tid
                for tid, title in titles.items()
                if tid not in skippable
                and parse_duration(title.get(9, "0:00:00")) >= EXTRAS_MIN_DUR_S
            )
            if keep_ids:
                return [str(tid) for tid in keep_ids], skippable
    return ["all"], set()


def staging_space_requirement(
    item: QueueItem,
    info: dict,
    title_ids: list[int],
    *,
    split_playall: bool = True,
    skip_extras: bool = False,
    season_median_s: float | None = None,
) -> tuple[float, float | None, bool]:
    """Return `(required_gb, selected_gb, used_legacy_fallback)`."""
    legacy_gb = 110.0 if (item.format or "").upper() == "4K" else 60.0
    titles = info.get("titles", {}) if isinstance(info, dict) else {}
    if item.type == "movie":
        written_ids = list(title_ids)
    else:
        selectors, skipped_play_all = planned_rip_selectors(
            item,
            info,
            title_ids,
            skip_extras=skip_extras,
            season_median_s=season_median_s,
        )
        if selectors != ["all"]:
            written_ids = [int(s) for s in selectors if str(s).isdigit()]
        else:
            written_ids = [
                tid
                for tid, title in titles.items()
                if tid not in skipped_play_all
                and parse_duration(title.get(9, "0:00:00")) >= EXTRAS_MIN_DUR_S
            ]
    if not written_ids:
        return legacy_gb, None, True

    selected_bytes = 0
    for tid in written_ids:
        title = titles.get(tid, titles.get(str(tid)))
        size_bytes = _title_size_bytes(title)
        if size_bytes <= 0:
            return legacy_gb, None, True
        selected_bytes += size_bytes

    will_split_playall = False
    if item.type == "tv-season" and split_playall:
        min_total = _playall_min_total_s(season_median_s)
        longs = [
            (
                tid,
                parse_duration(
                    (titles.get(tid, titles.get(str(tid))) or {}).get(9, "0:00:00")
                ),
            )
            for tid in written_ids
            if parse_duration(
                (titles.get(tid, titles.get(str(tid))) or {}).get(9, "0:00:00")
            )
            >= min_total
        ]
        if len(longs) == 1:
            long_tid, long_dur = longs[0]
            other_durs = [
                float(
                    parse_duration(
                        (titles.get(tid, titles.get(str(tid))) or {}).get(9, "0:00:00")
                    )
                )
                for tid in written_ids
                if tid != long_tid
                and parse_duration(
                    (titles.get(tid, titles.get(str(tid))) or {}).get(9, "0:00:00")
                )
                >= TV_MIN_DUR_S
            ]
            will_split_playall = not _others_account_for_playall(other_durs, long_dur)

    selected_gb = selected_bytes / 1e9
    growth = (
        (STAGING_GROWTH_FACTOR + 1.0)
        if will_split_playall
        else STAGING_GROWTH_FACTOR
    )
    required_gb = selected_gb * growth + STAGING_HEADROOM_GB
    return required_gb, selected_gb, False


def staging_space_error(
    free_gb: float,
    required_gb: float,
    item_format: str,
    selected_gb: float | None,
    used_legacy_fallback: bool,
    active_other_rips: int = 0,
) -> str | None:
    """Return a human-readable error if free staging space is insufficient."""
    total_required = required_gb + active_other_rips * PARALLEL_RIP_RESERVE_GB
    if free_gb >= total_required:
        return None
    if active_other_rips:
        return (
            f"low disk space on local staging vs in-flight rips: "
            f"{free_gb:.1f}GB free, need {total_required:.1f}GB "
            f"({required_gb:.1f}GB for this {item_format} + "
            f"{PARALLEL_RIP_RESERVE_GB:.0f}GB per active in-flight rip "
            f"× {active_other_rips})"
        )
    if used_legacy_fallback:
        detail = f"legacy-safe fallback for {item_format}; title byte metadata unavailable"
    else:
        detail = (
            f"{selected_gb:.1f}GB selected titles + 5% growth allowance "
            f"+ {STAGING_HEADROOM_GB:.0f}GB headroom"
        )
    return (
        f"low disk space on local staging: {free_gb:.1f}GB free at "
        f"{LOCAL_STAGING_BASE}, need {required_gb:.1f}GB ({detail})"
    )


# --- Empirical frame verification & content dedup ---


def _frame_md5(path: str, offset_s: float) -> str | None:
    """Return MD5 hex digest of a single decoded video frame at `offset_s`, or None."""
    try:
        r = subprocess.run(
            [
                FFMPEG_BIN,
                "-v",
                "error",
                "-ss",
                f"{offset_s:g}",
                "-i",
                path,
                "-frames:v",
                "1",
                "-f",
                "md5",
                "-",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    m = re.search(r"MD5=([0-9a-fA-F]+)", r.stdout)
    return m.group(1).lower() if m else None


def _alt_playlist_duplicate(path_a: str, path_b: str, dur_s: float) -> bool:
    usable = [o for o in ALT_DEDUP_OFFSETS if o < dur_s - 1]
    if len(usable) < 3 and dur_s > 4:
        usable = [round(dur_s * f, 2) for f in (0.2, 0.4, 0.6, 0.8)]
    if len(usable) < 3:
        return False
    matches = probed = 0
    for o in usable:
        a = _frame_md5(path_a, o)
        b = _frame_md5(path_b, o)
        if a is None or b is None:
            continue
        probed += 1
        if a == b:
            matches += 1
    return probed >= 3 and matches >= (probed // 2 + 1)


def _content_relation(path_a: str, path_b: str, dur_s: float) -> str:
    """Return `'duplicate'`, `'distinct'`, or `'unknown'` from decoded frame hashes."""
    usable = [offset for offset in ALT_DEDUP_OFFSETS if offset < dur_s - 1]
    if len(usable) < 3 and dur_s > 4:
        usable = [round(dur_s * fraction, 2) for fraction in (0.2, 0.4, 0.6, 0.8)]
    if len(usable) < 3:
        return "unknown"
    hashes = [
        (_frame_md5(path_a, offset), _frame_md5(path_b, offset))
        for offset in usable
    ]
    probed = [
        (left, right)
        for left, right in hashes
        if left is not None and right is not None
    ]
    if len(probed) < 3:
        return "unknown"
    matches = sum(left == right for left, right in probed)
    return "duplicate" if matches >= (len(probed) // 2 + 1) else "distinct"


def existing_content_collision(
    candidate: Path, candidate_duration: float, existing: dict[int, Path]
) -> tuple[Path | None, str | None]:
    """Detect decoded-content repeats against existing season files (fail-closed)."""
    for path in existing.values():
        duration = ffprobe_dur_s(str(path))
        if duration <= 0:
            return None, f"cannot read duration for existing episode {path}"
        if abs(duration - candidate_duration) > ALT_DEDUP_DUR_TOL_S:
            continue
        relation = _content_relation(str(candidate), str(path), candidate_duration)
        if relation == "duplicate":
            return path, None
        if relation == "unknown":
            return None, f"cannot prove content distinct from same-duration {path}"
    return None, None


def verify_play_all(
    flagged_path: str, first_episode_path: str, shortest_ep_dur_s: float
) -> tuple[bool, str]:
    """Empirically confirm or refute a heuristic play-all flag via frame MD5s."""
    usable = [o for o in PLAY_ALL_VERIFY_OFFSETS if o < shortest_ep_dur_s - 1]
    if not usable and shortest_ep_dur_s > 2:
        usable = [round(shortest_ep_dur_s * f, 2) for f in (0.25, 0.5, 0.75)]
    if not usable:
        return False, "no usable in-range offset (fail-safe -> salvage)"
    for o in usable:
        a = _frame_md5(flagged_path, o)
        b = _frame_md5(first_episode_path, o)
        if a is None or b is None:
            return False, f"ffmpeg/file failure at {o:g}s (fail-safe -> salvage)"
        if a != b:
            return False, f"frame mismatch at {o:g}s (play-all flag refuted)"
    off_str = ",".join(f"{o:g}s" for o in usable)
    return True, f"all {len(usable)} frames match ({off_str}) — play-all CONFIRMED"


# --- Play-all-only chapter splitter ---


def _ff(tool: str) -> str:
    return shutil.which(tool) or f"/opt/homebrew/bin/{tool}"


def chapter_marks_s(path: str) -> list[float]:
    try:
        r = subprocess.run(
            [_ff("ffprobe"), "-v", "error", "-show_chapters", "-of", "json", str(path)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        return [
            float(c["start_time"])
            for c in json.loads(r.stdout or "{}").get("chapters", [])
        ]
    except Exception:
        return []


def _intra_episode_shape_ratio(marks: list[float], stride: int) -> float:
    ratios = []
    for e in range(0, len(marks) - stride, stride):
        gaps = [marks[e + i + 1] - marks[e + i] for i in range(stride)]
        gaps = [g for g in gaps if g > 0]
        if len(gaps) >= 2:
            ratios.append(max(gaps) / min(gaps))
    if not ratios:
        return 0.0
    ratios.sort()
    return ratios[len(ratios) // 2]


PLAYALL_VAR_SPREAD_TOL_S = 180.0
PLAYALL_VAR_MAX_CH_DIFF = 2
PLAYALL_TRAILING_CELL_MAX_S = 30.0
PLAYALL_OTHER_SUM_MIN_RATIO = 0.75
PLAYALL_MEDIAN_TOL_RATIO = 0.15


def _find_mkvmerge_bin() -> str | None:
    """Locate an executable mkvmerge binary for lossless chapter splitting."""
    candidates = [
        MKVMERGE_BIN,
        shutil.which("mkvmerge"),
        "/opt/homebrew/bin/mkvmerge",
        "/usr/local/bin/mkvmerge",
    ]
    for cand in candidates:
        if not cand:
            continue
        resolved = shutil.which(str(cand)) if "/" not in str(cand) else str(cand)
        if resolved and Path(resolved).is_file():
            return resolved
    return None


def _playall_min_total_s(season_median_s: float | None = None) -> float:
    if season_median_s is not None and season_median_s > 0:
        return min(float(PLAYALL_MIN_TOTAL_S), max(40.0 * 60.0, 2.2 * float(season_median_s)))
    return float(PLAYALL_MIN_TOTAL_S)


def _clean_chapter_marks(marks: list[float], total: float) -> list[float]:
    clean: list[float] = []
    for raw in sorted(float(x) for x in marks):
        if raw < 0.0 or raw >= total - PLAYALL_TRAILING_CELL_MAX_S:
            continue
        if not clean or raw - clean[-1] > 1.0:
            clean.append(raw)
    if not clean:
        return []
    if clean[0] > 1.0:
        clean.insert(0, 0.0)
    else:
        clean[0] = 0.0
    return clean


def _matches_season_median(lens: list[float], season_median_s: float | None) -> bool:
    if season_median_s is None or season_median_s <= 0 or not lens:
        return False
    med = float(season_median_s)
    return all(abs(seg - med) / med <= PLAYALL_MEDIAN_TOL_RATIO for seg in lens)


def _others_account_for_playall(other_durs: list[float], total: float) -> bool:
    """Return True only if separate episode titles already cover the Play-All duration.

    Bonus featurettes or partial titles (e.g. 2x23m + 2x12m = 70m alongside a 183m
    8-episode Play-All Blu-ray) do NOT sum to the Play-All and must not block splitting.
    """
    if len(other_durs) < PLAY_ALL_MIN_PARTS or total <= 0:
        return False
    return sum(other_durs) >= PLAYALL_OTHER_SUM_MIN_RATIO * total


def _plan_split_chapter_numbers(
    raw_marks: list[float], edges: list[float]
) -> list[int] | None:
    """Map internal split boundary timestamps (`edges[1:-1]`) to 1-based chapter indices."""
    if len(edges) < 3 or len(raw_marks) < 2:
        return None
    split_chapters: list[int] = []
    for edge in edges[1:-1]:
        best_idx = min(range(len(raw_marks)), key=lambda idx: abs(float(raw_marks[idx]) - edge))
        if abs(float(raw_marks[best_idx]) - edge) > 1.5:
            return None
        chap_num = best_idx + 1  # mkvmerge chapters are 1-based
        if chap_num < 2 or chap_num > len(raw_marks):
            return None
        if split_chapters and chap_num <= split_chapters[-1]:
            return None
        split_chapters.append(chap_num)
    return split_chapters if len(split_chapters) == len(edges) - 2 else None


def _playall_variable_chapter_plan(
    marks: list[float],
    total: float,
    *,
    expected_episodes: int | None = None,
    season_median_s: float | None = None,
):
    """Find uneven-chapter episode boundaries (e.g. 7/6/7/7 chapters) via exact DP.

    Fail-closed: requires >=2 chapters per episode, chapter-count spread <=2 across
    episodes, median intra-episode chapter shape ratio >= PLAYALL_MIN_SHAPE_RATIO
    (unless explicitly anchored by expected_episodes or season_median_s),
    every episode within [PLAYALL_EP_MIN_S, PLAYALL_EP_MAX_S], and tight episode
    length spread (<= min(PLAYALL_SPREAD_TOL_S, PLAYALL_VAR_SPREAD_TOL_S)).
    Returns `(spread, 0, edges, lens)` or `None`.
    """
    if total < _playall_min_total_s(season_median_s) or len(marks) < 4:
        return None
    clean = _clean_chapter_marks(marks, total)
    if not clean:
        return None
    pts = clean + [float(total)]
    k = len(pts) - 1  # number of chapters
    max_eps = min(12, int(total // PLAYALL_EP_MIN_S))
    spread_limit = min(PLAYALL_SPREAD_TOL_S, PLAYALL_VAR_SPREAD_TOL_S)
    best = None  # (exp_rank, spread, sse, edges, lens)

    for n in range(2, max_eps + 1):
        target = total / n
        if target < PLAYALL_EP_MIN_S or target > PLAYALL_EP_MAX_S:
            continue
        if k < 2 * n:
            continue
        # dp[j][idx] = (min_sse, prev_idx) for partitioning pts[0..idx] into j episodes
        dp: list[dict[int, tuple[float, int]]] = [{0: (0.0, -1)}]
        for ep_idx in range(1, n + 1):
            prev_layer = dp[-1]
            cur_layer: dict[int, tuple[float, int]] = {}
            rem_eps = n - ep_idx
            min_end = 2 * ep_idx
            max_end = k if rem_eps == 0 else k - 2 * rem_eps
            for prev_i, (prev_cost, _back) in prev_layer.items():
                lo = max(min_end, prev_i + 2)
                hi = min(max_end, prev_i + PLAYALL_MAX_STRIDE)
                if rem_eps == 0:
                    candidates = (k,) if lo <= k <= hi else ()
                else:
                    candidates = range(lo, hi + 1)
                for cur_i in candidates:
                    seg_len = pts[cur_i] - pts[prev_i]
                    if seg_len < PLAYALL_EP_MIN_S or seg_len > PLAYALL_EP_MAX_S:
                        continue
                    diff = seg_len - target
                    if abs(diff) > spread_limit:
                        continue
                    cost = prev_cost + diff * diff
                    old = cur_layer.get(cur_i)
                    if old is None or cost < old[0]:
                        cur_layer[cur_i] = (cost, prev_i)
            if not cur_layer:
                break
            dp.append(cur_layer)

        if len(dp) != n + 1 or k not in dp[n]:
            continue

        # Backtrack chapter indices
        idxs = [k]
        cur = k
        for ep_idx in range(n, 0, -1):
            _cost, prev_i = dp[ep_idx][cur]
            idxs.append(prev_i)
            cur = prev_i
        idxs.reverse()

        ch_counts = [idxs[i + 1] - idxs[i] for i in range(n)]
        if max(ch_counts) - min(ch_counts) > PLAYALL_VAR_MAX_CH_DIFF:
            continue

        edges = [pts[i] for i in idxs]
        lens = [edges[i + 1] - edges[i] for i in range(n)]
        spread = max(lens) - min(lens)
        if spread > spread_limit:
            continue

        anchored = (
            (expected_episodes is not None and n == int(expected_episodes))
            or _matches_season_median(lens, season_median_s)
        )
        if not anchored:
            # Require authentic non-uniform intra-episode chapter rhythm (e.g. OP/ED/acts)
            ratios: list[float] = []
            for i in range(n):
                seg_marks = pts[idxs[i] : idxs[i + 1] + 1]
                gaps = [
                    seg_marks[j + 1] - seg_marks[j]
                    for j in range(len(seg_marks) - 1)
                    if seg_marks[j + 1] - seg_marks[j] > 0
                ]
                if len(gaps) >= 2:
                    ratios.append(max(gaps) / min(gaps))
            if len(ratios) < n:
                continue
            ratios.sort()
            if ratios[len(ratios) // 2] < PLAYALL_MIN_SHAPE_RATIO:
                continue

        sse = dp[n][k][0]
        exp_rank = 0 if (expected_episodes is not None and n == int(expected_episodes)) else 1
        cand = (exp_rank, spread, sse, edges, lens)
        if best is None or cand[:3] < best[:3]:
            best = cand

    if best is None:
        return None
    _exp_rank, spread, _sse, edges, lens = best
    return (spread, 0, edges, lens)


def _playall_single_chapter_plan(
    marks: list[float],
    total: float,
    *,
    expected_episodes: int | None = None,
    season_median_s: float | None = None,
):
    """Handle TV Blu-rays authored with exactly 1 chapter mark per episode (`stride == 1`).

    Fail-closed: requires 2..12 clean chapters, every chapter within
    [PLAYALL_EP_MIN_S, PLAYALL_EP_MAX_S], tight spread (<= PLAYALL_VAR_SPREAD_TOL_S),
    AND either explicit anchoring (`expected_episodes` or `season_median_s`) or >=3
    chapters tightly matching standard anime (~18-28m) or drama (~38-62m) cadence.
    """
    if total < _playall_min_total_s(season_median_s) or len(marks) < 2:
        return None
    clean = _clean_chapter_marks(marks, total)
    if len(clean) < 2:
        return None
    pts = clean + [float(total)]
    k = len(pts) - 1
    if k < 2 or k > 12:
        return None
    lens = [pts[i + 1] - pts[i] for i in range(k)]
    if min(lens) < PLAYALL_EP_MIN_S or max(lens) > PLAYALL_EP_MAX_S:
        return None
    spread = max(lens) - min(lens)
    if spread > PLAYALL_VAR_SPREAD_TOL_S:
        return None

    med = sorted(lens)[k // 2]
    anchored = (
        (expected_episodes is not None and k == int(expected_episodes))
        or _matches_season_median(lens, season_median_s)
    )
    tv_cadence = (
        k >= 3
        and spread <= 120.0
        and ((18 * 60 <= med <= 28 * 60) or (38 * 60 <= med <= 62 * 60))
    )
    if not (anchored or tv_cadence):
        return None
    return (spread, 1, pts, lens)


def _playall_plan(
    marks: list[float],
    total: float,
    *,
    expected_episodes: int | None = None,
    season_median_s: float | None = None,
):
    if total < _playall_min_total_s(season_median_s):
        return None
    best = None  # (exp_rank, spread, stride, edges, lens)
    for stride in range(2, PLAYALL_MAX_STRIDE + 1):
        if (len(marks) - 1) % stride and len(marks) % stride:
            continue
        edges = [marks[i] for i in range(0, len(marks), stride)]
        if total - edges[-1] >= PLAYALL_EP_MIN_S:
            edges.append(total)
        else:
            edges[-1] = total
        lens = [edges[i + 1] - edges[i] for i in range(len(edges) - 1)]
        if len(lens) < 2:
            continue
        if min(lens) < PLAYALL_EP_MIN_S or max(lens) > PLAYALL_EP_MAX_S:
            continue
        spread = max(lens) - min(lens)
        if spread > PLAYALL_SPREAD_TOL_S:
            continue
        anchored = (
            (expected_episodes is not None and len(lens) == int(expected_episodes))
            or _matches_season_median(lens, season_median_s)
        )
        if not anchored and _intra_episode_shape_ratio(marks, stride) < PLAYALL_MIN_SHAPE_RATIO:
            continue
        exp_rank = (
            0 if (expected_episodes is not None and len(lens) == int(expected_episodes)) else 1
        )
        cand = (exp_rank, spread, stride, edges, lens)
        if best is None or cand[:2] < best[:2]:
            best = cand
    if best is not None:
        _exp_rank, spread, stride, edges, lens = best
        return (spread, stride, edges, lens)
    var_plan = _playall_variable_chapter_plan(
        marks,
        total,
        expected_episodes=expected_episodes,
        season_median_s=season_median_s,
    )
    if var_plan is not None:
        return var_plan
    return _playall_single_chapter_plan(
        marks,
        total,
        expected_episodes=expected_episodes,
        season_median_s=season_median_s,
    )


def estimate_playall_episode_count(
    args,
    rips: list[Path],
    *,
    info: dict | None = None,
    season_median_s: float | None = None,
    expected_episodes: int | None = None,
) -> int:
    """Estimate the episode count a chaptered play-all rip will split into.

    Uses only fast local metadata (`ffprobe` duration + chapter marks via
    `_playall_plan`, with a `season_median_s` duration fallback) and never
    touches the optical drive or invokes `mkvmerge`/`ffmpeg` stream splitting.
    Returns 0 when the disc is not a splittable play-all-only candidate.
    """
    if getattr(args, "no_split_playall", False) or not rips:
        return 0

    def _dur_s(path: Path) -> float:
        dur = float(ffprobe_dur_s(str(path)) or 0.0)
        if dur > 0:
            return dur
        if isinstance(info, dict):
            tnum = title_num_from_filename(path.name)
            if tnum is not None:
                titles = info.get("titles") or {}
                tmeta = titles.get(tnum, titles.get(str(tnum))) or {}
                return float(parse_duration(tmeta.get(9, "0:00:00")))
        return 0.0

    min_total = _playall_min_total_s(season_median_s)
    durs = [(p, _dur_s(p)) for p in rips]
    longs = [(p, d) for p, d in durs if d >= min_total]
    if len(longs) != 1:
        return 0
    src, total = longs[0]
    other_durs = [d for p, d in durs if p is not src and d >= TV_MIN_DUR_S]
    if _others_account_for_playall(other_durs, total):
        return 0
    marks = chapter_marks_s(str(src))
    if len(marks) >= 2:
        plan = _playall_plan(
            marks,
            total,
            expected_episodes=expected_episodes,
            season_median_s=season_median_s,
        )
        if plan is not None:
            _spread, _stride, _edges, lens = plan
            return len(lens)
    if season_median_s is not None and season_median_s > 0:
        est = int(round(total / float(season_median_s)))
        if est >= 2:
            return est
    return 0


def _probe_split_has_video(path: Path) -> bool:
    """Verify a split MKV contains at least one intact video stream."""
    try:
        r = subprocess.run(
            [
                _ff("ffprobe"),
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_type",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        return r.returncode == 0 and "video" in (r.stdout or "").lower()
    except Exception:
        return False


def _verify_split_mkv(path: Path, expected_dur_s: float) -> tuple[bool, float, str]:
    """Verify a single split MKV exists, is non-empty, matches duration, and has video."""
    if not path.is_file():
        return False, 0.0, "missing output file"
    try:
        size = path.stat().st_size
    except OSError as exc:
        return False, 0.0, f"stat failed: {exc}"
    if size <= 0:
        return False, 0.0, "empty output file (0 bytes)"
    got = float(ffprobe_dur_s(str(path)) or 0.0)
    tol = max(5.0, 0.03 * float(expected_dur_s))
    if got <= 0.0 or abs(got - expected_dur_s) > tol:
        return False, got, f"duration {got:.1f}s != expected {expected_dur_s:.1f}s (tol {tol:.1f}s)"
    if not _probe_split_has_video(path):
        return False, got, "no video stream detected by ffprobe"
    return True, got, ""


def _split_via_mkvmerge(
    src: Path,
    split_chapters: list[int],
    lens: list[float],
    staging: Path,
    mkvmerge_bin: str,
) -> tuple[list[Path] | None, str | None]:
    """Losslessly split a Play-All MKV in one pass with `mkvmerge --split chapters:...`.

    Preserves all video, audio, subtitle tracks, and per-episode chapter markers.
    All output parts are written to a staging subdirectory and verified BEFORE being
    promoted into `staging`. The original `src` is never modified or deleted here.
    """
    n = len(lens)
    tmp_dir = staging / f".playall_split_{src.stem}"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    out_template = tmp_dir / f"{src.stem}_part.mkv"
    chap_spec = ",".join(str(c) for c in split_chapters)
    cmd = [
        mkvmerge_bin,
        "--split",
        f"chapters:{chap_spec}",
        "-o",
        str(out_template),
        str(src),
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except subprocess.TimeoutExpired:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return None, "mkvmerge split timed out after 1800s"
    if r.returncode >= 2:
        err = (r.stderr or r.stdout or f"mkvmerge exited {r.returncode}").strip()[:240]
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return None, f"mkvmerge rc={r.returncode}: {err}"

    parts = sorted(tmp_dir.glob(f"{glob.escape(src.stem)}_part*.mkv"))
    if len(parts) != n:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return None, f"expected {n} split MKVs, mkvmerge produced {len(parts)}"

    verified: list[tuple[Path, float]] = []
    for i, part in enumerate(parts):
        ok, got, reason = _verify_split_mkv(part, lens[i])
        if not ok:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return None, f"part {i + 1}/{n} failed verification ({reason})"
        verified.append((part, got))

    promoted: list[Path] = []
    try:
        for i, (part, got) in enumerate(verified):
            dst = staging / f"{src.stem}_split_t{900 + i:03d}.mkv"
            if dst.exists():
                dst.unlink()
            part.rename(dst)
            promoted.append(dst)
            print(
                f"{C.D}    part {i+1}/{n}  {got/60:5.2f}m  "
                f"{dst.stat().st_size/2**30:.2f} GB (mkvmerge){C.R}",
                flush=True,
            )
    except OSError as exc:
        for p in promoted:
            try:
                p.unlink()
            except OSError:
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return None, f"failed promoting verified split files: {exc}"

    shutil.rmtree(tmp_dir, ignore_errors=True)
    return promoted, None


def split_chaptered_playall(
    args,
    rips: list[Path],
    staging: Path,
    *,
    expected_episodes: int | None = None,
    season_median_s: float | None = None,
) -> list[Path]:
    """Expand a chaptered TV Play-All title into individual episode MKVs in staging.

    Uses single-pass lossless `mkvmerge --split chapters:...` (preserving all video,
    audio, subtitle tracks, and per-episode chapter markers) when available, with full
    per-file verification before committing and safe fallback leaving the original intact.
    """
    if getattr(args, "no_split_playall", False) or not rips:
        return rips
    if expected_episodes is None:
        expected_episodes = getattr(args, "_playall_expected_episodes", None)
    if season_median_s is None:
        season_median_s = getattr(args, "_playall_season_median_s", None)

    min_total = _playall_min_total_s(season_median_s)
    durs = [(p, float(ffprobe_dur_s(str(p)) or 0.0)) for p in rips]
    longs = [(p, d) for p, d in durs if d >= min_total]
    if len(longs) != 1:
        return rips
    src, total = longs[0]
    other_durs = [d for q, d in durs if q is not src and d >= TV_MIN_DUR_S]
    if _others_account_for_playall(other_durs, total):
        print(
            f"{C.YLW}  Play-all present, but the disc already carries {len(other_durs)} "
            f"episode-length titles covering {sum(other_durs)/60:.1f}m — leaving the blob "
            f"whole (excluded from numbering by the play-all detector, not split).{C.R}",
            flush=True,
        )
        return rips
    marks = chapter_marks_s(str(src))
    if len(marks) < 2:
        print(
            f"{C.YLW}  Single {fmt_dur(total)} title with no chapter marks — "
            f"leaving as one file.{C.R}",
            flush=True,
        )
        return rips
    plan = _playall_plan(
        marks,
        total,
        expected_episodes=expected_episodes,
        season_median_s=season_median_s,
    )
    if plan is None:
        print(
            f"{C.YLW}  Single {fmt_dur(total)} title, {len(marks)} chapters, but no "
            f"chapter grouping cuts it into even episodes — leaving as one file.{C.R}",
            flush=True,
        )
        return rips
    spread, stride, edges, lens = plan
    n = len(lens)
    if stride == 1:
        stride_desc = "1 chapter per episode"
    elif stride > 0:
        stride_desc = f"every {stride}th mark"
    else:
        stride_desc = "variable chapter marks"
    print(
        f"{C.B}  Play-all detected: {fmt_dur(total)}, {len(marks)} chapters → "
        f"{n} episodes at {stride_desc} "
        f"(lengths {min(lens)/60:.1f}–{max(lens)/60:.1f}m).{C.R}",
        flush=True,
    )

    mkvmerge_bin = _find_mkvmerge_bin()
    split_chapters = _plan_split_chapter_numbers(marks, edges)
    if mkvmerge_bin and split_chapters:
        promoted, err = _split_via_mkvmerge(src, split_chapters, lens, staging, mkvmerge_bin)
        if promoted is not None:
            chap_spec = ",".join(str(c) for c in split_chapters)
            stride_log = f"stride {stride}" if stride > 0 else "variable chapters"
            append_log(
                args,
                f"PLAYALL_SPLIT {src.name} → {n} episodes "
                f"({stride_log}, mkvmerge chapters:{chap_spec})",
            )
            return [q for p in rips for q in (promoted if p == src else [p])]
        print(
            f"{C.RED}  mkvmerge chapter split failed ({err}) — "
            f"keeping original single file intact.{C.R}",
            flush=True,
        )
        append_log(args, f"PLAYALL_SPLIT_FAIL {src.name} mkvmerge ({err})")
        return rips

    # Fallback when mkvmerge is unavailable on the host: ffmpeg stream copy
    out: list[Path] = []
    for i in range(n):
        dst = staging / f"{src.stem}_split_t{900 + i:03d}.mkv"
        cmd = [
            _ff("ffmpeg"),
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            f"{edges[i]:.3f}",
            "-i",
            str(src),
            "-t",
            f"{lens[i]:.3f}",
            "-map",
            "0",
            "-c",
            "copy",
            "-avoid_negative_ts",
            "make_zero",
            "-f",
            "matroska",
            str(dst),
        ]
        r = subprocess.run(cmd, capture_output=True, text=True)
        got = ffprobe_dur_s(str(dst)) if dst.exists() else 0.0
        if r.returncode != 0 or abs(got - lens[i]) > 2.0:
            for p in out + [dst]:
                try:
                    p.unlink()
                except OSError:
                    pass
            print(
                f"{C.RED}  Split failed on part {i+1} "
                f"({r.stderr.strip()[:200] or f'{got:.1f}s != {lens[i]:.1f}s'}) — "
                f"keeping the single file.{C.R}",
                flush=True,
            )
            append_log(args, f"PLAYALL_SPLIT_FAIL {src.name} part {i+1}")
            return rips
        out.append(dst)
        print(
            f"{C.D}    part {i+1}/{n}  {got/60:5.2f}m  "
            f"{dst.stat().st_size/2**30:.2f} GB{C.R}",
            flush=True,
        )

    stride_log = f"stride {stride}" if stride > 0 else "variable chapters"
    append_log(args, f"PLAYALL_SPLIT {src.name} → {n} episodes ({stride_log})")
    return [q for p in rips for q in (out if p == src else [p])]


# --- Bug #4: Multi-episode TV disc guard for movie items ---

MOVIE_TV_EP_MIN_S = 900    # 15 min
MOVIE_TV_EP_MAX_S = 4200   # 70 min
MOVIE_TV_FEATURE_MIN_S = 4500  # 75 min
MOVIE_TV_CLUSTER_TOL = 0.25
_MOVIE_TV_LABEL_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])"
    r"(?:DISC[\s._-]*\d+|D\d+|SEASON(?:[\s._-]*\d+)?|S\d{1,2}(?:[\s._-]*D\d+)?)"
    r"(?:$|[^A-Za-z0-9])",
    re.IGNORECASE,
)


def _largest_duration_cluster(durs: list[int], tol: float = MOVIE_TV_CLUSTER_TOL) -> list[int]:
    """Return the largest subset of `durs` tightly clustered within `+/- tol` of its median."""
    if not durs:
        return []
    s = sorted(durs)
    best: list[int] = []
    n = len(s)
    for i in range(n):
        for j in range(i, n):
            sub = s[i : j + 1]
            if len(sub) <= len(best):
                continue
            med = _median(sub)
            if med > 0 and all(abs(d - med) <= tol * med for d in sub):
                best = sub
    return best


def movie_multi_episode_guard_error(
    info: dict,
    *,
    label: str | None = None,
) -> str | None:
    """Return a refusal reason if a disc queued as `movie` clearly looks like a TV disc.

    Fails closed when:
      - No standalone feature-length movie (>75 min, non-play-all) is present, AND
      - Either >= 3 distinct episode-length titles (15-70 min) cluster within +/-25%
        of their median duration, OR
      - The volume label indicates a TV/multi-disc set (DISC#, D#, SEASON, S#) AND
        >= 2 distinct episode-length titles (15-70 min) cluster within +/-25%.
    """
    titles = info.get("titles") or {}
    if not titles:
        return None
    play_all = play_all_title_ids(info)
    ep_durs: list[int] = []
    seen_seg_maps: set[str] = set()
    has_standalone_feature = False

    for tid in sorted(titles.keys()):
        tmeta = titles[tid] or {}
        dur = parse_duration(tmeta.get(9, "0:00:00"))
        if dur <= 0:
            continue
        if dur > MOVIE_TV_FEATURE_MIN_S and tid not in play_all:
            has_standalone_feature = True
        if MOVIE_TV_EP_MIN_S <= dur <= MOVIE_TV_EP_MAX_S:
            seg_map = str(tmeta.get(26) or "").strip()
            if seg_map:
                if seg_map in seen_seg_maps:
                    continue
                seen_seg_maps.add(seg_map)
            ep_durs.append(dur)

    if has_standalone_feature:
        return None

    cluster = _largest_duration_cluster(ep_durs, tol=MOVIE_TV_CLUSTER_TOL)
    if len(cluster) >= 3:
        med = _median(cluster)
        return (
            f"Disc looks like a multi-episode TV disc ({len(cluster)} episode-length "
            f"titles clustered around {fmt_dur(int(round(med)))})"
        )

    eff_label = (label if label is not None else disc_label(info)) or ""
    if len(cluster) >= 2 and _MOVIE_TV_LABEL_RE.search(eff_label):
        med = _median(cluster)
        return (
            f"Disc looks like a multi-episode TV disc (label {eff_label!r} with "
            f"{len(cluster)} equal-length titles around {fmt_dur(int(round(med)))})"
        )
    return None


# --- Bug #7: Accurate pre-rip TV episode count estimator for active-tv-slots ---

def _estimate_playall_count_from_probe(
    info: dict,
    tid: int,
    *,
    season_median_s: float | None = None,
) -> int:
    titles = info.get("titles") or {}
    tmeta = titles.get(tid) or {}
    dur = parse_duration(tmeta.get(9, "0:00:00"))
    min_total = _playall_min_total_s(season_median_s)
    if dur < min_total:
        return 1

    if season_median_s is not None and season_median_s > 0:
        est = int(round(dur / float(season_median_s)))
        if est >= 2:
            return est

    # Check if any other standalone episode-length titles on disc reveal episode duration
    other_durs = [
        parse_duration((ometa or {}).get(9, "0:00:00"))
        for otid, ometa in titles.items()
        if otid != tid
    ]
    ep_hints = [
        d for d in other_durs
        if TV_MIN_DUR_S <= d <= PLAYALL_EP_MAX_S and dur >= PLAYALL_PRIMARY_MIN_RATIO * d
    ]
    if ep_hints:
        med_hint = _median(ep_hints)
        if med_hint > 0:
            est = int(round(dur / med_hint))
            if est >= 2 and abs(dur - est * med_hint) / dur <= 0.20:
                return est

    # Use MakeMKV chapter count (TINFO attr 8) when present
    try:
        ch_count = int(str(tmeta.get(8) or "0").strip())
    except ValueError:
        ch_count = 0
    if ch_count >= 2:
        if ch_count <= 12 and PLAYALL_EP_MIN_S <= (dur / ch_count) <= PLAYALL_EP_MAX_S:
            return ch_count
        best_cand: tuple[int, float, int] | None = None  # (remainder_pen, cadence_dist, n_eps)
        for stride in range(2, 13):
            for rem in (0, 1):
                eff_ch = ch_count - rem
                if eff_ch <= 0 or eff_ch % stride != 0:
                    continue
                n_eps = eff_ch // stride
                if n_eps < 2 or n_eps > 12:
                    continue
                ep_len = dur / n_eps
                if not (1100.0 <= ep_len <= 3900.0):
                    continue
                # Prefer typical TV cadences (~24m anime/sitcom or ~45m drama)
                dist = min(abs(ep_len - 1440.0) / 1440.0, abs(ep_len - 2700.0) / 2700.0)
                cand = (rem, dist, n_eps)
                if best_cand is None or cand[:2] < best_cand[:2]:
                    best_cand = cand
        if best_cand is not None:
            return best_cand[2]

    # Unchaptered play-all fallback: assume ~45m episodes (minimum 2)
    return max(2, int(round(dur / 2700.0)))


def _seg_tokens(seg_map: str) -> set[str]:
    return {tok.strip() for tok in seg_map.split(",") if tok.strip()}


def estimate_tv_disc_episode_count(
    item: QueueItem,
    info: dict,
    title_ids: list[int],
    *,
    season_median_s: float | None = None,
    no_split_playall: bool = False,
) -> int:
    """Estimate the true episode count a TV disc will produce before staging/splitting.

    Handles both:
      - Primary play-all discs (`len(title_ids) == 1`): estimates split episode count
        from season median, disc episode hints, or chapter structure / duration so
        concurrent drives reserve the full range instead of just 1 slot.
      - Multi-title discs (`len(title_ids) > 1`): deduplicates obvious alternate-angle
        or playlist clones and filters non-episode duration outliers so extras/clones
        do not over-reserve episode slots.
    """
    if item.expected_disc_episodes and int(item.expected_disc_episodes) > 0:
        return int(item.expected_disc_episodes)
    if not title_ids:
        return 0
    if len(title_ids) == 1:
        if no_split_playall:
            return 1
        return _estimate_playall_count_from_probe(
            info, title_ids[0], season_median_s=season_median_s
        )

    titles = info.get("titles") or {}
    protected = set(item.expected_title_ids or ())
    seen_seg_maps: set[str] = set()
    seen_exact_dur_bytes: set[tuple[int, int]] = set()
    seen_angle_sigs: list[tuple[int, str, set[str]]] = []
    deduped: list[tuple[int, int]] = []

    for tid in title_ids:
        tmeta = titles.get(tid) or {}
        dur = parse_duration(tmeta.get(9, "0:00:00"))
        if tid in protected:
            deduped.append((tid, dur))
            continue
        seg_map = str(tmeta.get(26) or "").strip()
        if seg_map:
            if seg_map in seen_seg_maps:
                continue
            seen_seg_maps.add(seg_map)
        size_b = _title_size_bytes(tmeta)
        if dur > 0 and size_b > 0 and (size_b % 1_000_000 != 0):
            sig = (dur, size_b)
            if sig in seen_exact_dur_bytes:
                continue
            seen_exact_dur_bytes.add(sig)
        ch_str = str(tmeta.get(8) or "").strip()
        if dur > 0 and seg_map:
            toks = _seg_tokens(seg_map)
            is_angle_dup = False
            for prev_dur, prev_ch, prev_toks in seen_angle_sigs:
                if abs(dur - prev_dur) <= 3 and (not ch_str or not prev_ch or ch_str == prev_ch):
                    union = toks | prev_toks
                    if union and (len(toks & prev_toks) / len(union)) >= 0.5:
                        is_angle_dup = True
                        break
            if is_angle_dup:
                continue
            seen_angle_sigs.append((dur, ch_str, toks))
        deduped.append((tid, dur))

    if not deduped:
        return len(title_ids)

    min_dur: float = float(TV_MIN_DUR_S)
    if season_median_s is not None and 0 < season_median_s < TV_MIN_DUR_S:
        min_dur = _season_episode_bounds(season_median_s)[0]

    filtered = [
        (tid, dur)
        for tid, dur in deduped
        if tid in protected or dur == 0 or dur >= min_dur
    ]
    if not filtered:
        filtered = deduped

    timed = [(tid, dur) for tid, dur in filtered if dur > 0]
    if season_median_s is not None and season_median_s > 0 and timed:
        low, high, _pa = _season_episode_bounds(season_median_s)
        in_band = [
            (tid, dur)
            for tid, dur in filtered
            if tid in protected or dur == 0 or (low <= dur <= high)
        ]
        if in_band:
            filtered = in_band
    elif len(timed) >= 3:
        med = _median([d for _, d in timed])
        if med > 0:
            in_band = [
                (tid, dur)
                for tid, dur in filtered
                if tid in protected or dur == 0 or (0.65 * med <= dur <= 1.65 * med)
            ]
            if in_band:
                filtered = in_band

    return max(1, len(filtered))
