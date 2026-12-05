#!/usr/bin/env python3
"""Disc-to-Tracker Reference Catalog, Fuzzy Matcher, Alias Store, and Non-Destructive Sheet Sync.

Integrates an optional Google Sheet media tracker (configured via
`BURNDVD_TRACKER_SHEET_ID`) with the `burndvd` auto-ripper:
  - Caches Movies & TV Shows locally in 0600 `catalog_cache.json` (auto-refreshes if >6h old;
    seamlessly falls back to cache if Google API is temporarily unreachable).
  - Normalizes noisy studio disc volume labels (`THE_SILENCE_OF_THE_LAMBS_UHD`,
    `GODFATHER_CODA_UHD_WW`, `MULHOLLAND_DR`, `NOBODY2_UPK75`) and correlates them
    against the tracker catalog + persistent 0600 `disc_aliases.json`.
  - Refuses to guess on generic/ambiguous studio labels (`BDROM`, `DVDVIDEO`, close ties).
  - Records completed rips in 0600 `rip_ledger.json` and supports strictly non-destructive
    tracker sync (sets `Owned="Yes"` ONLY if blank, appends format/date to `Notes` ONLY if
    not already present, and verifies the live row title before any cell write).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
DATA_DIR = SCRIPT_DIR / "data"

DEFAULT_SPREADSHEET_ID = (
    os.environ.get("BURNDVD_TRACKER_SHEET_ID")
    or os.environ.get("AUTO_RIPPER_TRACKER_SHEET_ID")
    or ""
)
DEFAULT_GWS_BIN = (
    os.environ.get("BURNDVD_GWS_BIN")
    or os.environ.get("AUTO_RIPPER_GWS_BIN")
    or shutil.which("gws")
    or str(Path.home() / ".cargo" / "bin" / "gws")
)
DEFAULT_GWS_CONFIG_DIR = (
    os.environ.get("BURNDVD_GWS_CONFIG_DIR")
    or os.environ.get("AUTO_RIPPER_GWS_CONFIG_DIR")
    or os.environ.get("GOOGLE_WORKSPACE_CLI_CONFIG_DIR")
    or str(Path.home() / ".config" / "gws")
)
DEFAULT_CATALOG_PATH = DATA_DIR / "catalog_cache.json"
DEFAULT_ALIASES_PATH = DATA_DIR / "disc_aliases.json"
DEFAULT_LEDGER_PATH = DATA_DIR / "rip_ledger.json"
DEFAULT_CATALOG_TTL_SECONDS = 6 * 3600.0
DEFAULT_MATCH_THRESHOLD = 0.78

# Generic non-identifying studio volume labels that must NEVER be fuzzy-matched
GENERIC_VOLUME_LABELS = {
    "bdrom",
    "bd",
    "bdmv",
    "bluray",
    "blu_ray",
    "dvd",
    "dvdvideo",
    "dvd_video",
    "dvdrom",
    "uhd",
    "uhdbd",
    "disc",
    "disc1",
    "disc2",
    "disc3",
    "disc4",
    "volume",
    "untitled",
    "movie",
    "feature",
    "mainfeature",
    "logicalvolumeid",
    "mydisc",
    "video",
}

# Known studio/franchise subtitle aliases where disc label omits the official tracker title
BUILTIN_STUDIO_ALIASES: dict[str, str] = {
    "godfathercoda": "The Godfather Part III",
    "mariopuzosthegodfathercoda": "The Godfather Part III",
    "thegodfathercoda": "The Godfather Part III",
    "coda": "The Godfather Part III",
    "lotrfotr": "The Lord of the Rings: The Fellowship of the Ring",
    "lotrttt": "The Lord of the Rings: The Two Towers",
    "lotrrotk": "The Lord of the Rings: The Return of the King",
    "eeao": "Everything Everywhere All at Once",
    "eeaao": "Everything Everywhere All at Once",
    "t2": "Terminator 2: Judgment Day",
    "rotk": "The Lord of the Rings: The Return of the King",
    "marvelstudiosguardians3": "Guardians of the Galaxy Vol. 3 (2023)",
    "guardians3": "Guardians of the Galaxy Vol. 3 (2023)",
    "gotg3": "Guardians of the Galaxy Vol. 3 (2023)",
    "gotgvol3": "Guardians of the Galaxy Vol. 3 (2023)",
    "guardiansofthegalaxy3": "Guardians of the Galaxy Vol. 3 (2023)",
    "narutoshippuden": "Naruto Shippuden",
    "narutoshippuuden": "Naruto Shippuden",
    "dbz": "Dragon Ball Z",
    "dragonballz": "Dragon Ball Z",
    "dbs": "Dragon Ball Super",
    "fma": "Fullmetal Alchemist: Brotherhood",
    "fmab": "Fullmetal Alchemist: Brotherhood",
    "fmabrotherhood": "Fullmetal Alchemist: Brotherhood",
    "fullmetalalchemistbrotherhood": "Fullmetal Alchemist: Brotherhood",
    "gundamwing": "Mobile Suit Gundam Wing",
    "peanutsholidayspecials": "Peanuts Holiday Specials (4-Pack)",
    "avatarbook1": "Avatar: The Last Airbender",
    "avatarbook2": "Avatar: The Last Airbender",
    "avatarbook3": "Avatar: The Last Airbender",
    "avatarbookone": "Avatar: The Last Airbender",
    "avatarbooktwo": "Avatar: The Last Airbender",
    "avatarbookthree": "Avatar: The Last Airbender",
    "avatarthelastairbender": "Avatar: The Last Airbender",
    "atla": "Avatar: The Last Airbender",
}


SEASON_WORD_SUFFIX_RE = re.compile(
    r"(?:[\s._-]+(?:the[\s._-]+)?(?:complete[\s._-]+)?(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|1st|2nd|3rd|4th|5th|6th|7th|8th|9th|10th)[\s._-]+season|"
    r"[\s._-]+season[\s._-]+(?:one|two|three|four|five|six|seven|eight|nine|ten)|"
    r"[\s._-]+(?:the[\s._-]+)?complete[\s._-]+series)$",
    re.IGNORECASE,
)

STUDIO_PREFIX_RE = re.compile(
    r"^(?:marvel studios|marvel|walt disney animation studios|walt disney pictures|"
    r"walt disney|disney pixar|disney|pixar animation studios|pixar|"
    r"warner bros pictures|warner bros|universal pictures|universal studios|universal|"
    r"paramount pictures|paramount|sony pictures|columbia pictures|"
    r"20th century studios|20th century fox|twentieth century fox|"
    r"dreamworks animation|dreamworks|lionsgate|a24|studio ghibli|dc studios|"
    r"lucasfilm|new line cinema|focus features|miramax|the criterion collection)\s+",
    re.IGNORECASE,
)

EDITION_SUFFIX_RE = re.compile(
    r"(?:\s+(?:side\s*[ab]|sidea|sideb|black\s*(?:and\s*)?chrome(?:\s+edition)?|"
    r"unrated(?:\s+(?:edition|cut|version))?|uncut(?:\s+(?:edition|cut|version))?|"
    r"directors?\s+cut|extended(?:\s+(?:edition|cut|version))?|"
    r"theatrical(?:\s+(?:edition|cut|version))?|special\s+edition|"
    r"collectors?\s+edition|ultimate\s+edition|final\s+cut|anniversary\s+edition|"
    r"remastered|criterion(?:\s+collection)?|imax(?:\s+edition)?|widescreen|fullscreen))+$",
    re.IGNORECASE,
)

VOLUME_SUFFIX_RE = re.compile(
    r"(?:[\s._-]+(?:UHD|4K|2160P|1080P|BD|BLURAY|BLU[\s-]?RAY|DVD|WW|NA|US|UK|EU|AU|JP|"
    r"UPK\d+|DISC[\s._-]?\d+|D\d+|SIDE[\s._-]?[AB]|BONUS|EXTRAS|REMUX|HDR\d*|DV|"
    r"CE|SE|DC|EC|EE|UNRATED|UNCUT|REMASTERED|IMAX|WS|FS|WIDESCREEN|FULLSCREEN))+$",
    re.IGNORECASE,
)
MULTI_DISC_MARKER_RE = re.compile(
    r"(?:^|[\s._-])(?:S(?:eason)?[\s._-]*\d{1,2}[\s._-]*)?(?:DISC|DISK|D)[\s._-]*0*\d{1,2}(?:$|[\s._-])",
    re.IGNORECASE,
)


def _has_multi_disc_marker(volume_name: str) -> bool:
    return bool(MULTI_DISC_MARKER_RE.search((volume_name or "").strip()))
YEAR_PAREN_RE = re.compile(r"\s*[\(\[](19\d{2}|20\d{2})[\)\]]\s*")
TRACKER_PAREN_RE = re.compile(
    r"\s*\(\s*(?:season\s+\d{1,2}|\d+-?pack|uc\s+library|us|uk|modern)\s*\)\s*",
    re.IGNORECASE,
)
DECIMAL_SEQUEL_TAIL_RE = re.compile(r"\s+[1-4]\s+5\s*$")
TV_RANGE_TAIL_RE = re.compile(
    r"(?:\s+S\d{1,2}\s*E\d{1,4}(?:\s*[-–—\s]\s*E?\d{1,4})?"
    r"|\s+S(?:eason)?\s*\d{1,2}(?:\s*D(?:isc)?\s*\d{1,2})?"
    r"|\s+(?:ep(?:isodes?)?\s*)?\d{1,4}\s*[-–—\s]+\d{1,4}"
    r"|\s+Book\s+(?:\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)(?:\s+(?:water|earth|fire|air|spirits|change|balance))?(?:\s*D(?:isc|isk)?\s*\d{1,2})?"
    r"|\s+(?:Part|Set|Vol(?:ume)?|Box(?:\s*Set)?)\s*\d{1,2}(?:\s*D(?:isc)?\s*\d{1,2})?)\s*$",
    re.IGNORECASE,
)
SEQUEL_ROMAN_TO_NUM = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8"}
SEQUEL_WORD_TO_NUM = {"two": "2", "three": "3", "four": "4", "five": "5"}


@dataclass
class MatchCandidate:
    title: str
    canonical_title: str
    year: str
    tab: str
    row: int
    score: float
    owned: str = ""
    notes: str = ""


@dataclass
class CatalogMatchResult:
    volume_name: str
    matched: bool
    confidence: float
    source: str  # user_alias | learned_alias | catalog_match | unmatched
    reason: str
    title: Optional[str] = None
    canonical_title: Optional[str] = None
    year: Optional[str] = None
    tab: Optional[str] = None
    row: Optional[int] = None
    media_type: Optional[str] = None
    candidates: list[dict[str, Any]] = field(default_factory=list)


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_json_0600(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    data = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _norm_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def _norm_words(text: str) -> str:
    s = (text or "").replace("&", " and ")
    s = YEAR_PAREN_RE.sub(" ", s)
    s = re.sub(r"[._/:\-–—]+", " ", s)
    s = re.sub(r"[^a-zA-Z0-9\s]", "", s)
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s


def _extract_sequel_markers(words_text: str) -> set[str]:
    """Extract sequel / installment numbers (e.g., '2', '3', 'part 2') while ignoring 4-digit years."""
    tokens = words_text.split()
    markers: set[str] = set()
    for idx, tok in enumerate(tokens):
        if tok in SEQUEL_ROMAN_TO_NUM:
            markers.add(SEQUEL_ROMAN_TO_NUM[tok])
        elif tok.isdigit() and 2 <= int(tok) <= 9:
            # Skip standalone leading numbers like "2 Fast" or "12 Angry Men" only if len > 1?
            # Actually keep 2..9 because "2 Fast" vs "Fast" IS a sequel distinction!
            markers.add(str(int(tok)))
        elif idx > 0 and tokens[idx - 1] == "part" and tok in SEQUEL_WORD_TO_NUM:
            markers.add(SEQUEL_WORD_TO_NUM[tok])
    return markers


def _normalize_canonical_title(title: str, year: str, tab: str) -> str:
    clean = (title or "").strip()
    yr = (year or "").strip()
    if tab == "Movies" and yr and re.fullmatch(r"(19|20)\d{2}", yr) and not YEAR_PAREN_RE.search(clean):
        return f"{clean} ({yr})"
    return clean


def _expand_volume_queries(volume_name: str) -> tuple[list[str], Optional[str], bool]:
    """Produce normalized candidate query strings + optional extracted 4-digit year + is_generic flag."""
    raw = (volume_name or "").strip()
    if not raw:
        return [], None, True

    if _norm_key(raw) in GENERIC_VOLUME_LABELS:
        return [], None, True

    # Iteratively strip trailing disc/format/region/catalog suffixes
    stripped = raw
    for _ in range(3):
        nxt = VOLUME_SUFFIX_RE.sub("", stripped).strip(" _-.")
        nxt = SEASON_WORD_SUFFIX_RE.sub("", nxt).strip(" _-.")
        if not nxt or nxt == stripped:
            break
        stripped = nxt

    if not stripped or _norm_key(stripped) in GENERIC_VOLUME_LABELS:
        return [], None, True

    hint_year: Optional[str] = None
    # Detect stuck 4-digit year at end (e.g., PSYCHO1960 -> PSYCHO, hint_year=1960)
    ym = re.search(r"([A-Za-z])(19\d{2}|20\d{2})$", stripped)
    if ym:
        hint_year = ym.group(2)
        stripped = stripped[: ym.start(2)].strip(" _-.")
    else:
        ym2 = re.search(r"[\s._(\[](19\d{2}|20\d{2})[\)\]]?$", stripped)
        if ym2 and ym2.start() > 2:
            # Keep original too (for movies like Blade Runner 2049), just record hint_year
            hint_year = ym2.group(1)

    # Split CamelCase identifiers (e.g., AttackOnTitan -> Attack On Titan) without breaking 2160P/4K/UPK75
    base = re.sub(r"([a-z])([A-Z])", r"\1 \2", stripped)
    base = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", base)
    # Split stuck PARTII / PARTIII / PARTIV
    base = re.sub(r"\bPART(II|III|IV)\b", r"PART \1", base, flags=re.IGNORECASE)
    # Split stuck single sequel digit (Nobody2 -> Nobody 2)
    base = re.sub(r"([A-Za-z])([2-9])$", r"\1 \2", base)
    # Normalize separators
    base_words = _norm_words(base)
    if not base_words or _norm_key(base_words) in GENERIC_VOLUME_LABELS:
        return [], hint_year, True

    queries: list[str] = [base_words]

    # Generate studio-prefix-stripped and disc-side/edition-suffix-stripped variants
    def _add_clean_variant(cand: str) -> None:
        cand = re.sub(r"\s+", " ", cand).strip()
        if cand and cand not in queries and _norm_key(cand) not in GENERIC_VOLUME_LABELS:
            queries.append(cand)

    for _ in range(2):
        for q in list(queries):
            no_prefix = STUDIO_PREFIX_RE.sub("", q).strip()
            if no_prefix and no_prefix != q:
                _add_clean_variant(no_prefix)
            no_edition = EDITION_SUFFIX_RE.sub("", q).strip()
            if no_edition and no_edition != q:
                _add_clean_variant(no_edition)

    # Expand common studio abbreviations on primary queries (before TV tail stripping)
    def _expand_abbrevs_and_aliases(qlist: list[str]) -> list[str]:
        out: list[str] = list(qlist)
        abbrev_variants: list[str] = []
        for q in list(out):
            toks = q.split()
            if not toks:
                continue
            tail_map = {"dr": "drive", "st": "street", "rd": "road", "mt": "mount", "pt": "part"}
            if len(toks) >= 2 and toks[-1] in tail_map:
                abbrev_variants.append(" ".join(toks[:-1] + [tail_map[toks[-1]]]))
            if "pt" in toks:
                abbrev_variants.append(" ".join("part" if t == "pt" else t for t in toks))
            if "part ii" in q:
                abbrev_variants.append(q.replace("part ii", "part 2"))
            if "part iii" in q:
                abbrev_variants.append(q.replace("part iii", "part 3"))
            if "part 2" in q:
                abbrev_variants.append(q.replace("part 2", "part ii"))
            if "part 3" in q:
                abbrev_variants.append(q.replace("part 3", "part iii"))
        out.extend(abbrev_variants)
        for q in list(out):
            ck = _norm_key(q)
            if ck in BUILTIN_STUDIO_ALIASES:
                out.append(_norm_words(BUILTIN_STUDIO_ALIASES[ck]))
        seen_local: set[str] = set()
        dedup_local: list[str] = []
        for q in out:
            qn = re.sub(r"\s+", " ", q).strip()
            if qn and qn not in seen_local and _norm_key(qn) not in GENERIC_VOLUME_LABELS:
                seen_local.add(qn)
                dedup_local.append(qn)
        return dedup_local

    primary_queries = _expand_abbrevs_and_aliases(queries)

    # Strip trailing TV episode/season/vol/part markers ONLY into TV-tail variants
    # (and never strip decimal sequels like "jackass 2 5" / "jackass 3 5" unless an explicit dash/"ep" was present).
    raw_has_range_dash_or_ep = bool(re.search(r"(?:\bep(?:isodes?)?\b|\d\s*[-–—]\s*\d)", raw, re.IGNORECASE))
    tv_tail_raw: list[str] = []
    for q in list(queries):
        if not raw_has_range_dash_or_ep and DECIMAL_SEQUEL_TAIL_RE.search(q):
            continue
        tv_stripped = TV_RANGE_TAIL_RE.sub("", q).strip()
        if tv_stripped and tv_stripped != q and _norm_key(tv_stripped) not in GENERIC_VOLUME_LABELS:
            tv_tail_raw.append(tv_stripped)
    tv_tail_queries = [
        q for q in _expand_abbrevs_and_aliases(tv_tail_raw) if q not in primary_queries
    ]

    all_queries = primary_queries + tv_tail_queries
    return all_queries, hint_year, False


def _expand_volume_queries_split(volume_name: str) -> tuple[list[str], list[str], Optional[str], bool]:
    """Like _expand_volume_queries, but keeps unstripped primary queries separate from TV-tail-stripped queries."""
    raw = (volume_name or "").strip()
    all_q, hint_year, is_generic = _expand_volume_queries(raw)
    if is_generic or not all_q:
        return [], [], hint_year, True
    # Recompute split cleanly using the exact same rules: any query produced by stripping TV_RANGE_TAIL_RE
    # (or its alias expansion) is placed in tv_tail_queries so Movie entries never lose Vol 2 / Part 2.
    stripped = raw
    for _ in range(3):
        nxt = VOLUME_SUFFIX_RE.sub("", stripped).strip(" _-.")
        nxt = SEASON_WORD_SUFFIX_RE.sub("", nxt).strip(" _-.")
        if not nxt or nxt == stripped:
            break
        stripped = nxt
    ym = re.search(r"([A-Za-z])(19\d{2}|20\d{2})$", stripped)
    if ym:
        stripped = stripped[: ym.start(2)].strip(" _-.")
    base = re.sub(r"([a-z])([A-Z])", r"\1 \2", stripped)
    base = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", base)
    base = re.sub(r"\bPART(II|III|IV)\b", r"PART \1", base, flags=re.IGNORECASE)
    base = re.sub(r"([A-Za-z])([2-9])$", r"\1 \2", base)
    base_words = _norm_words(base)
    primary_seed = [base_words]
    for _ in range(2):
        for q in list(primary_seed):
            np = STUDIO_PREFIX_RE.sub("", q).strip()
            if np and np not in primary_seed:
                primary_seed.append(np)
            ne = EDITION_SUFFIX_RE.sub("", q).strip()
            if ne and ne not in primary_seed:
                primary_seed.append(ne)
    primary_set: set[str] = set()
    for q in list(primary_seed):
        primary_set.add(q)
        toks = q.split()
        tail_map = {"dr": "drive", "st": "street", "rd": "road", "mt": "mount", "pt": "part"}
        if len(toks) >= 2 and toks[-1] in tail_map:
            primary_set.add(" ".join(toks[:-1] + [tail_map[toks[-1]]]))
        if "pt" in toks:
            primary_set.add(" ".join("part" if t == "pt" else t for t in toks))
        if "part ii" in q:
            primary_set.add(q.replace("part ii", "part 2"))
        if "part iii" in q:
            primary_set.add(q.replace("part iii", "part 3"))
        if "part 2" in q:
            primary_set.add(q.replace("part 2", "part ii"))
        if "part 3" in q:
            primary_set.add(q.replace("part 3", "part iii"))
    for q in list(primary_set):
        ck = _norm_key(q)
        if ck in BUILTIN_STUDIO_ALIASES:
            primary_set.add(_norm_words(BUILTIN_STUDIO_ALIASES[ck]))
    primary_queries = [q for q in all_q if q in primary_set]
    tv_tail_queries = [q for q in all_q if q not in primary_set]
    return primary_queries or all_q, tv_tail_queries, hint_year, False


def _score_query_vs_title_words(
    query: str,
    entry_words: str,
    *,
    tab: str,
    has_disc_marker: bool = False,
) -> float:
    if not entry_words or not query:
        return 0.0
    q_compact = _norm_key(query)
    e_compact = _norm_key(entry_words)
    q_no_the = re.sub(r"^the\s+", "", query).strip()
    e_no_the = re.sub(r"^the\s+", "", entry_words).strip()
    q_no_the_c = _norm_key(q_no_the)
    e_no_the_c = _norm_key(e_no_the)

    # Sequel mismatch guard (prevents "Nobody 2" matching "Nobody" or "Godfather" matching "Godfather Part II")
    q_seq = _extract_sequel_markers(query)
    e_seq = _extract_sequel_markers(entry_words)
    sequel_penalty = 0.0
    if q_seq != e_seq:
        sequel_penalty = 0.45

    # Exact compact match (handles squashed labels like EVERYTHINGEVERYWHEREALLATONCE & THEBIRDS)
    if q_compact == e_compact or (q_no_the_c and q_no_the_c == e_no_the_c):
        score = 0.99 if q_compact == e_compact else 0.97
    else:
        q_tokens = set(q_no_the.split()) if q_no_the else set(query.split())
        e_tokens = set(e_no_the.split()) if e_no_the else set(entry_words.split())
        union = q_tokens | e_tokens
        jaccard = (len(q_tokens & e_tokens) / len(union)) if union else 0.0

        seq_words = SequenceMatcher(None, q_no_the or query, e_no_the or entry_words).ratio()
        seq_compact = SequenceMatcher(None, q_no_the_c or q_compact, e_no_the_c or e_compact).ratio()

        blended = 0.55 * jaccard + 0.45 * seq_words
        score = max(blended, seq_compact * 0.95 if len(q_tokens) == 1 and len(q_compact) >= 8 else blended)

        # Multi-disc optical labels (e.g. ARRESTED_D2, ARRESTED_D3, SHOW_DISC2) often
        # truncate long TV show titles to a leading prefix; match tracked TV shows strongly
        # by leading-token prefix or multi-token subset while preserving the ambiguity guard.
        if has_disc_marker and tab == "TV Shows":
            q_tok_list = (q_no_the or query).split()
            e_tok_list = (e_no_the or entry_words).split()
            q_len_c = len(q_no_the_c or q_compact)
            if q_tok_list and e_tok_list and len(q_tok_list) < len(e_tok_list):
                if e_tok_list[: len(q_tok_list)] == q_tok_list and q_len_c >= 5:
                    prefix_score = 0.84 + 0.10 * (len(q_tok_list) / len(e_tok_list))
                    score = max(score, prefix_score)
                elif len(q_tok_list) >= 2 and set(q_tok_list).issubset(set(e_tok_list)) and q_len_c >= 6:
                    subset_score = 0.80 + 0.10 * (len(q_tok_list) / len(e_tok_list))
                    score = max(score, subset_score)

    return score - sequel_penalty


def _score_query_vs_entry(
    query: str,
    entry: dict[str, Any],
    *,
    hint_year: Optional[str] = None,
    media_type_hint: Optional[str] = None,
    has_disc_marker: bool = False,
) -> float:
    entry_title = str(entry.get("title") or "")
    entry_words = _norm_words(entry_title)
    if not entry_words or not query:
        return 0.0

    tab = str(entry.get("tab") or "Movies")
    score = _score_query_vs_title_words(query, entry_words, tab=tab, has_disc_marker=has_disc_marker)

    # Also score with non-year tracker parentheticals stripped (e.g. "(Season 1)", "(4-Pack)",
    # "(UC Library)", "(US)", "(UK)") so clean disc labels match tracker titles cleanly.
    stripped_title = TRACKER_PAREN_RE.sub(" ", entry_title)
    stripped_words = _norm_words(stripped_title)
    if stripped_words and stripped_words != entry_words:
        alt_score = _score_query_vs_title_words(query, stripped_words, tab=tab, has_disc_marker=has_disc_marker)
        # Keep a tiny 0.005 preference for an exact match that also matched the parenthetical qualifier
        score = max(score, alt_score - 0.005)

    # Year boost if volume explicitly encoded the matching release year (e.g. PSYCHO1960 -> Psycho 1960)
    entry_year = str(entry.get("year") or entry.get("years") or "").strip()
    if hint_year and entry_year and hint_year == entry_year[:4]:
        score = min(1.0, score + 0.04)

    # Gentle tie-break bonus:
    # When a multi-disc marker (_DISC1/_D2) is present, prefer TV Shows over Movies on ties
    # (do NOT give Movies a +0.01 bonus on multi-disc labels like WATCHMEN_DISC1 / WATCHMEN_D2).
    if has_disc_marker:
        if tab == "TV Shows":
            score = min(1.0, score + 0.01)
    elif media_type_hint:
        want_tab = "TV Shows" if media_type_hint == "tv-season" else "Movies"
        if tab == want_tab:
            score = min(1.0, score + 0.01)

    return max(0.0, min(1.0, round(score, 4)))


def _default_gws_runner(cmd: list[str], env: dict[str, str], timeout: float = 20.0) -> tuple[int, str, str]:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=False,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _parse_json_stdout(stdout: str) -> dict[str, Any]:
    text = (stdout or "").strip()
    if not text:
        raise ValueError("empty gws stdout")
    idx = text.find("{")
    if idx > 0:
        text = text[idx:]
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("unexpected non-object gws JSON response")
    if "error" in data:
        raise RuntimeError(f"gws API error: {data['error']}")
    return data


class CatalogStore:
    """Manages local 0600 catalog cache, disc aliases, rip ledger, and Google Sheets sync."""

    def __init__(
        self,
        *,
        spreadsheet_id: str = DEFAULT_SPREADSHEET_ID,
        catalog_path: Path = DEFAULT_CATALOG_PATH,
        aliases_path: Path = DEFAULT_ALIASES_PATH,
        ledger_path: Path = DEFAULT_LEDGER_PATH,
        gws_bin: str = DEFAULT_GWS_BIN,
        gws_config_dir: str = DEFAULT_GWS_CONFIG_DIR,
        ttl_seconds: float = DEFAULT_CATALOG_TTL_SECONDS,
        gws_runner: Callable[[list[str], dict[str, str], float], tuple[int, str, str]] = _default_gws_runner,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.spreadsheet_id = spreadsheet_id
        self.catalog_path = Path(catalog_path)
        self.aliases_path = Path(aliases_path)
        self.ledger_path = Path(ledger_path)
        self.lock_path = self.ledger_path.parent / "catalog.lock"
        self.gws_bin = gws_bin
        self.gws_config_dir = gws_config_dir
        self.ttl_seconds = float(ttl_seconds)
        self.gws_runner = gws_runner
        self.now_fn = now_fn

    def _gws_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env.setdefault("GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND", "file")
        if self.gws_config_dir and not env.get("GOOGLE_WORKSPACE_CLI_CONFIG_DIR"):
            env["GOOGLE_WORKSPACE_CLI_CONFIG_DIR"] = self.gws_config_dir
        return env

    def _resolve_gws_bin(self) -> str:
        if self.gws_bin and os.path.isfile(self.gws_bin):
            return self.gws_bin
        found = shutil.which("gws")
        return found or self.gws_bin

    def _gws_get_values(self, range_a1: str) -> list[list[str]]:
        if not self.spreadsheet_id and self.gws_runner is _default_gws_runner:
            raise RuntimeError("No Google Sheet configured (set BURNDVD_TRACKER_SHEET_ID)")
        params = json.dumps({"spreadsheetId": self.spreadsheet_id, "range": range_a1})
        cmd = [self._resolve_gws_bin(), "sheets", "spreadsheets", "values", "get", "--params", params]
        rc, out, err = self.gws_runner(cmd, self._gws_env(), 20.0)
        if rc != 0:
            raise RuntimeError(f"gws get failed (rc={rc}): {(err or out).strip()[:300]}")
        data = _parse_json_stdout(out)
        return list(data.get("values") or [])

    def _gws_update_values(self, range_a1: str, values: list[list[str]]) -> dict[str, Any]:
        if not self.spreadsheet_id and self.gws_runner is _default_gws_runner:
            raise RuntimeError("No Google Sheet configured (set BURNDVD_TRACKER_SHEET_ID)")
        params = json.dumps(
            {
                "spreadsheetId": self.spreadsheet_id,
                "range": range_a1,
                "valueInputOption": "USER_ENTERED",
            }
        )
        body = json.dumps({"values": values})
        cmd = [
            self._resolve_gws_bin(),
            "sheets",
            "spreadsheets",
            "values",
            "update",
            "--params",
            params,
            "--json",
            body,
        ]
        rc, out, err = self.gws_runner(cmd, self._gws_env(), 20.0)
        if rc != 0:
            raise RuntimeError(f"gws update failed (rc={rc}): {(err or out).strip()[:300]}")
        return _parse_json_stdout(out)

    # --- Catalog Cache ---

    def sync_catalog(self) -> dict[str, Any]:
        """Pull Movies and TV Shows from Google Sheets and persist to 0600 catalog_cache.json."""
        movie_rows = self._gws_get_values("Movies!A:H")
        tv_rows = self._gws_get_values("TV Shows!A:H")

        movies: list[dict[str, Any]] = []
        for idx, row in enumerate(movie_rows[1:], start=2):
            title = (row[0] if len(row) > 0 else "").strip()
            if not title:
                continue
            year = (row[1] if len(row) > 1 else "").strip()
            movies.append(
                {
                    "row": idx,
                    "tab": "Movies",
                    "title": title,
                    "year": year,
                    "director": (row[2] if len(row) > 2 else "").strip(),
                    "owned": (row[3] if len(row) > 3 else "").strip(),
                    "watched": (row[4] if len(row) > 4 else "").strip(),
                    "rating": (row[5] if len(row) > 5 else "").strip(),
                    "notes": (row[6] if len(row) > 6 else "").strip(),
                    "resale_value": (row[7] if len(row) > 7 else "").strip(),
                    "canonical_title": _normalize_canonical_title(title, year, "Movies"),
                }
            )

        tv_shows: list[dict[str, Any]] = []
        for idx, row in enumerate(tv_rows[1:], start=2):
            title = (row[0] if len(row) > 0 else "").strip()
            if not title:
                continue
            years = (row[1] if len(row) > 1 else "").strip()
            tv_shows.append(
                {
                    "row": idx,
                    "tab": "TV Shows",
                    "title": title,
                    "years": years,
                    "year": years[:4] if len(years) >= 4 and years[:4].isdigit() else "",
                    "creator": (row[2] if len(row) > 2 else "").strip(),
                    "owned": (row[3] if len(row) > 3 else "").strip(),
                    "watched": (row[4] if len(row) > 4 else "").strip(),
                    "rating": (row[5] if len(row) > 5 else "").strip(),
                    "notes": (row[6] if len(row) > 6 else "").strip(),
                    "resale_value": (row[7] if len(row) > 7 else "").strip(),
                    "canonical_title": title,
                }
            )

        payload = {
            "version": 1,
            "spreadsheet_id": self.spreadsheet_id,
            "synced_at_iso": utc_now_iso(),
            "synced_at_ts": self.now_fn(),
            "movies_count": len(movies),
            "tv_shows_count": len(tv_shows),
            "movies": movies,
            "tv_shows": tv_shows,
        }
        _atomic_write_json_0600(self.catalog_path, payload)
        return payload

    def load_catalog(self, *, auto_refresh: bool = False) -> dict[str, Any]:
        cached: Optional[dict[str, Any]] = None
        if self.catalog_path.is_file():
            try:
                data = json.loads(self.catalog_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    cached = data
            except (OSError, json.JSONDecodeError):
                cached = None

        needs_refresh = cached is None or (
            auto_refresh and (self.now_fn() - float(cached.get("synced_at_ts") or 0)) >= self.ttl_seconds
        )
        if auto_refresh and needs_refresh:
            try:
                return self.sync_catalog()
            except Exception:  # noqa: BLE001
                # Fail-safe: fall back to cached catalog if Google API is unreachable
                if cached is not None:
                    return cached

        return cached or {
            "version": 1,
            "spreadsheet_id": self.spreadsheet_id,
            "synced_at_iso": None,
            "synced_at_ts": 0,
            "movies_count": 0,
            "tv_shows_count": 0,
            "movies": [],
            "tv_shows": [],
        }

    # --- Disc Aliases (0600) ---

    def load_aliases(self) -> dict[str, Any]:
        default = {"version": 1, "user_aliases": {}, "learned_aliases": {}}
        if self.aliases_path.is_file():
            try:
                loaded = json.loads(self.aliases_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    default.update(loaded)
            except (OSError, json.JSONDecodeError):
                pass
        default.setdefault("user_aliases", {})
        default.setdefault("learned_aliases", {})
        return default

    @contextlib.contextmanager
    def _catalog_lock(self):
        """Exclusive cross-process flock (`catalog.lock`) protecting alias/ledger RMW."""
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def save_aliases(self, aliases: dict[str, Any]) -> None:
        _atomic_write_json_0600(self.aliases_path, aliases)

    def set_user_alias(self, volume_label: str, canonical_title: str) -> dict[str, Any]:
        """Bind a disc volume label to a canonical Title (Year) in 0600 disc_aliases.json."""
        vol_key = _norm_key(volume_label)
        if not vol_key:
            raise ValueError("volume_label must contain alphanumeric characters")
        clean_target = canonical_title.strip()
        if not clean_target:
            raise ValueError("canonical_title must not be empty")

        # Try to link against cached catalog row if available
        catalog = self.load_catalog(auto_refresh=False)
        linked = self._find_entry_by_canonical(clean_target, catalog)
        year_match = YEAR_PAREN_RE.search(clean_target)
        year = linked.get("year", "") if linked else (year_match.group(1) if year_match else "")
        title = linked.get("title") if linked else YEAR_PAREN_RE.sub("", clean_target).strip()

        rec = {
            "volume_label": volume_label.strip(),
            "canonical_title": linked["canonical_title"] if linked else clean_target,
            "title": title,
            "year": year,
            "tab": linked.get("tab") if linked else None,
            "row": linked.get("row") if linked else None,
            "updated_at_iso": utc_now_iso(),
        }
        with self._catalog_lock():
            aliases = self.load_aliases()
            aliases["user_aliases"][vol_key] = rec
            self.save_aliases(aliases)
        return rec

    def _record_learned_alias(self, volume_label: str, match: CatalogMatchResult) -> None:
        vol_key = _norm_key(volume_label)
        if not vol_key or not match.matched or not match.canonical_title:
            return
        with self._catalog_lock():
            aliases = self.load_aliases()
            if vol_key in aliases.get("user_aliases", {}):
                return
            aliases.setdefault("learned_aliases", {})[vol_key] = {
                "volume_label": volume_label.strip(),
                "canonical_title": match.canonical_title,
                "title": match.title,
                "year": match.year,
                "tab": match.tab,
                "row": match.row,
                "confidence": match.confidence,
                "learned_at_iso": utc_now_iso(),
            }
            self.save_aliases(aliases)

    def _find_entry_by_canonical(self, canonical_title: str, catalog: dict[str, Any]) -> Optional[dict[str, Any]]:
        target_no_year = _norm_key(YEAR_PAREN_RE.sub("", canonical_title))
        ym = YEAR_PAREN_RE.search(canonical_title)
        target_year = ym.group(1) if ym else ""
        entries = list(catalog.get("movies") or []) + list(catalog.get("tv_shows") or [])
        best: Optional[dict[str, Any]] = None
        for entry in entries:
            if _norm_key(str(entry.get("canonical_title") or "")) == _norm_key(canonical_title):
                return entry
            if _norm_key(str(entry.get("title") or "")) == target_no_year:
                if target_year and str(entry.get("year") or "")[:4] == target_year:
                    return entry
                if best is None:
                    best = entry
        return best

    # --- Disc-to-Catalog Matching ---

    def match_disc_to_catalog(
        self,
        volume_name: str,
        *,
        media_type_hint: Optional[str] = None,
        threshold: float = DEFAULT_MATCH_THRESHOLD,
        auto_refresh: bool = False,
        persist_learned: bool = False,
    ) -> CatalogMatchResult:
        """Correlate a raw disc volume label against the tracker catalog & aliases."""
        raw = (volume_name or "").strip()
        vol_key = _norm_key(raw)
        catalog = self.load_catalog(auto_refresh=auto_refresh)
        aliases = self.load_aliases()

        # 1. User-defined explicit alias wins immediately
        user_hit = (aliases.get("user_aliases") or {}).get(vol_key)
        if user_hit:
            linked = self._find_entry_by_canonical(user_hit.get("canonical_title") or "", catalog)
            tab = (linked.get("tab") if linked else user_hit.get("tab")) or "Movies"
            mtype = "tv-season" if tab == "TV Shows" else "movie"
            return CatalogMatchResult(
                volume_name=raw,
                matched=True,
                confidence=1.0,
                source="user_alias",
                reason="matched_user_alias",
                title=(linked.get("title") if linked else user_hit.get("title")) or user_hit.get("canonical_title"),
                canonical_title=(linked.get("canonical_title") if linked else user_hit.get("canonical_title")),
                year=(linked.get("year") if linked else user_hit.get("year")) or "",
                tab=tab,
                row=(linked.get("row") if linked else user_hit.get("row")),
                media_type=mtype,
            )

        # 2. Check generic/non-identifying labels BEFORE learned/fuzzy
        primary_queries, tv_tail_queries, hint_year, is_generic = _expand_volume_queries_split(raw)
        queries = primary_queries + tv_tail_queries
        if is_generic or not queries:
            return CatalogMatchResult(
                volume_name=raw,
                matched=False,
                confidence=0.0,
                source="unmatched",
                reason="ambiguous_generic_label",
            )

        # 3. Learned alias fast-path (re-verify row against current catalog)
        learned_hit = (aliases.get("learned_aliases") or {}).get(vol_key)
        if learned_hit:
            linked = self._find_entry_by_canonical(learned_hit.get("canonical_title") or "", catalog)
            if linked is not None:
                tab = linked.get("tab") or "Movies"
                return CatalogMatchResult(
                    volume_name=raw,
                    matched=True,
                    confidence=float(learned_hit.get("confidence") or 0.95),
                    source="learned_alias",
                    reason="matched_learned_alias",
                    title=linked["title"],
                    canonical_title=linked["canonical_title"],
                    year=linked.get("year") or "",
                    tab=tab,
                    row=linked.get("row"),
                    media_type="tv-season" if tab == "TV Shows" else "movie",
                )

        # 4. Score all Movies + TV Shows in catalog
        entries = list(catalog.get("movies") or []) + list(catalog.get("tv_shows") or [])
        if not entries:
            return CatalogMatchResult(
                volume_name=raw,
                matched=False,
                confidence=0.0,
                source="unmatched",
                reason="catalog_empty",
            )

        has_disc_marker = _has_multi_disc_marker(raw)
        # First check whether any Movie candidate achieves a strong unstripped primary match
        # (e.g., "Guardians of the Galaxy Vol. 2" or "Jackass 2.5"); TV-tail-stripped queries
        # are ONLY scored against TV Shows entries (never Movies) and slightly below exact primary matches.
        scored: list[MatchCandidate] = []
        for entry in entries:
            entry_tab = str(entry.get("tab") or "Movies")
            primary_best = max(
                (
                    _score_query_vs_entry(
                        q,
                        entry,
                        hint_year=hint_year,
                        media_type_hint=media_type_hint,
                        has_disc_marker=has_disc_marker,
                    )
                    for q in primary_queries
                ),
                default=0.0,
            )
            best_q_score = primary_best
            if entry_tab == "TV Shows" and tv_tail_queries:
                tv_tail_best = max(
                    (
                        _score_query_vs_entry(
                            q,
                            entry,
                            hint_year=hint_year,
                            media_type_hint=media_type_hint,
                            has_disc_marker=has_disc_marker,
                        )
                        for q in tv_tail_queries
                    ),
                    default=0.0,
                )
                # Keep a slight 0.005 edge for direct unstripped matches over TV-tail-stripped matches
                best_q_score = max(primary_best, round(max(0.0, tv_tail_best - 0.005), 4))
            if best_q_score > 0.35:
                scored.append(
                    MatchCandidate(
                        title=str(entry.get("title") or ""),
                        canonical_title=str(entry.get("canonical_title") or entry.get("title") or ""),
                        year=str(entry.get("year") or ""),
                        tab=str(entry.get("tab") or "Movies"),
                        row=int(entry.get("row") or 0),
                        score=best_q_score,
                        owned=str(entry.get("owned") or ""),
                        notes=str(entry.get("notes") or ""),
                    )
                )

        scored.sort(key=lambda c: (c.score, bool(c.owned), -c.row), reverse=True)
        top_dicts = [asdict(c) for c in scored[:5]]

        if not scored:
            return CatalogMatchResult(
                volume_name=raw,
                matched=False,
                confidence=0.0,
                source="unmatched",
                reason="no_catalog_candidates",
            )

        best = scored[0]
        if best.score < threshold:
            return CatalogMatchResult(
                volume_name=raw,
                matched=False,
                confidence=best.score,
                source="unmatched",
                reason=f"below_threshold:{best.score:.2f}<{threshold:.2f}",
                candidates=top_dicts,
            )

        # Ambiguity guard: reject near-tie between two distinct catalog titles unless top is near-exact
        # or strictly preferred because only the top candidate is owned in the tracker.
        if len(scored) > 1:
            second = scored[1]
            _owned_vals = {"yes", "true", "1", "y", "owned"}
            best_owned = str(getattr(best, "owned", "") or "").strip().lower() in _owned_vals
            second_owned = str(getattr(second, "owned", "") or "").strip().lower() in _owned_vals
            if (
                _norm_key(second.canonical_title) != _norm_key(best.canonical_title)
                and best.score < 0.95
                and (best.score - second.score) < 0.04
                and not (best_owned and not second_owned)
            ):
                return CatalogMatchResult(
                    volume_name=raw,
                    matched=False,
                    confidence=best.score,
                    source="unmatched",
                    reason=f"ambiguous_tie:{best.canonical_title} ({best.score:.2f}) vs {second.canonical_title} ({second.score:.2f})",
                    candidates=top_dicts,
                )

        result = CatalogMatchResult(
            volume_name=raw,
            matched=True,
            confidence=best.score,
            source="catalog_match",
            reason="matched_catalog",
            title=best.title,
            canonical_title=best.canonical_title,
            year=best.year,
            tab=best.tab,
            row=best.row,
            media_type="tv-season" if best.tab == "TV Shows" else "movie",
            candidates=top_dicts,
        )
        if persist_learned:
            self._record_learned_alias(raw, result)
        return result

    # --- Rip Ledger (0600) & Non-Destructive Sheet Sync ---

    def load_ledger(self) -> dict[str, Any]:
        default = {"version": 1, "entries": []}
        if self.ledger_path.is_file():
            try:
                loaded = json.loads(self.ledger_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    default.update(loaded)
            except (OSError, json.JSONDecodeError):
                pass
        default.setdefault("entries", [])
        return default

    def save_ledger(self, ledger: dict[str, Any]) -> None:
        ledger["entries"] = (ledger.get("entries") or [])[-500:]
        _atomic_write_json_0600(self.ledger_path, ledger)

    def record_completed_rip(
        self,
        *,
        entry_id: str,
        volume_name: str,
        matched_title: str,
        canonical_title: str,
        year: str,
        media_type: str,
        tracker_tab: Optional[str],
        tracker_row: Optional[int],
        match_confidence: float,
        disc_format: str,
        output_path: str,
        size_gb: Optional[float],
        completed_at_iso: str,
    ) -> dict[str, Any]:
        """Idempotently record a completed rip in 0600 rip_ledger.json."""
        with self._catalog_lock():
            ledger = self.load_ledger()
            for existing in ledger["entries"]:
                if existing.get("id") == entry_id:
                    return existing

            rec = {
                "id": entry_id,
                "volume_name": volume_name,
                "matched_title": matched_title,
                "canonical_title": canonical_title,
                "year": year,
                "media_type": media_type,
                "tracker_tab": tracker_tab,
                "tracker_row": tracker_row,
                "match_confidence": match_confidence,
                "disc_format": disc_format,
                "output_path": output_path,
                "size_gb": round(size_gb, 2) if size_gb is not None else None,
                "completed_at": completed_at_iso,
                "sheet_synced": False,
                "sheet_synced_at": None,
            }
            ledger["entries"].append(rec)
            self.save_ledger(ledger)
            return rec

    @staticmethod
    def compute_non_destructive_row_patch(
        *,
        current_row: list[str],
        expected_title: str,
        disc_format: str,
        ripped_date_yyyy_mm_dd: str,
    ) -> dict[str, Any]:
        """Compute non-destructive cell updates for Owned (col D) and Notes (col G).

        Hard guarantees:
          - Refuses to update if live row Title (col A) does not match expected_title
            (prevents silent corruption if rows were sorted/shifted in Google Sheets).
          - NEVER overwrites a non-blank Owned cell.
          - NEVER overwrites or deletes existing Notes text; only appends missing format/date tags.
          - NEVER touches Title, Year, Director/Creator, Watched, Rating, or Resale Value.
        """
        live_title = (current_row[0] if len(current_row) > 0 else "").strip()
        if not live_title or _norm_key(live_title) != _norm_key(expected_title):
            return {
                "safe": False,
                "changed": False,
                "reason": f"row_title_mismatch:live={live_title!r} expected={expected_title!r}",
            }

        cur_owned = (current_row[3] if len(current_row) > 3 else "").strip()
        cur_notes = (current_row[6] if len(current_row) > 6 else "").strip()

        new_owned = cur_owned if cur_owned else "Yes"
        owned_changed = new_owned != cur_owned

        fmt_upper = (disc_format or "").upper()
        if fmt_upper in {"4K", "UHD", "4K UHD"}:
            fmt_tag = "4K UHD"
        elif fmt_upper == "DVD":
            fmt_tag = "DVD"
        else:
            fmt_tag = "Blu-ray"

        notes_lower = cur_notes.lower()
        additions: list[str] = []
        if fmt_tag == "4K UHD":
            if "4k" not in notes_lower and "uhd" not in notes_lower:
                additions.append("4K UHD")
        elif fmt_tag == "Blu-ray":
            if "blu-ray" not in notes_lower and "bluray" not in notes_lower and "4k" not in notes_lower:
                additions.append("Blu-ray")
        elif fmt_tag == "DVD":
            if "dvd" not in notes_lower and "blu-ray" not in notes_lower and "4k" not in notes_lower:
                additions.append("DVD")

        rip_tag = f"Ripped {ripped_date_yyyy_mm_dd}"
        if "ripped " not in notes_lower:
            additions.append(rip_tag)

        if additions:
            sep = "; " if cur_notes else ""
            new_notes = f"{cur_notes}{sep}{'; '.join(additions)}"
            notes_changed = True
        else:
            new_notes = cur_notes
            notes_changed = False

        return {
            "safe": True,
            "changed": owned_changed or notes_changed,
            "owned_changed": owned_changed,
            "notes_changed": notes_changed,
            "old_owned": cur_owned,
            "new_owned": new_owned,
            "old_notes": cur_notes,
            "new_notes": new_notes,
            "reason": "update_ready" if (owned_changed or notes_changed) else "already_up_to_date",
        }

    def sync_sheet(self, *, dry_run: bool = False) -> dict[str, Any]:
        """Apply pending non-destructive tracker updates for uniquely matched completed rips."""
        ledger = self.load_ledger()
        actions: list[dict[str, Any]] = []
        updated_count = 0
        dirty = False

        for rec in ledger.get("entries") or []:
            if rec.get("sheet_synced"):
                continue
            tab = rec.get("tracker_tab")
            row_num = rec.get("tracker_row")
            matched_title = rec.get("matched_title") or ""
            if not tab or not row_num or not matched_title:
                actions.append(
                    {
                        "id": rec.get("id"),
                        "volume_name": rec.get("volume_name"),
                        "action": "skipped",
                        "reason": "unmatched_tracker_row",
                    }
                )
                continue

            range_row = f"{tab}!A{int(row_num)}:H{int(row_num)}"
            try:
                rows = self._gws_get_values(range_row)
            except Exception as exc:  # noqa: BLE001
                actions.append(
                    {
                        "id": rec.get("id"),
                        "volume_name": rec.get("volume_name"),
                        "action": "error",
                        "reason": f"sheet_read_failed:{exc}",
                    }
                )
                continue

            live_row = rows[0] if rows else []
            ripped_date = str(rec.get("completed_at") or utc_now_iso())[:10]
            patch = self.compute_non_destructive_row_patch(
                current_row=live_row,
                expected_title=matched_title,
                disc_format=str(rec.get("disc_format") or "BD"),
                ripped_date_yyyy_mm_dd=ripped_date,
            )

            if not patch["safe"]:
                actions.append(
                    {
                        "id": rec.get("id"),
                        "volume_name": rec.get("volume_name"),
                        "tab": tab,
                        "row": row_num,
                        "action": "skipped",
                        "reason": patch["reason"],
                    }
                )
                continue

            if not patch["changed"]:
                if not dry_run:
                    rec["sheet_synced"] = True
                    rec["sheet_synced_at"] = utc_now_iso()
                    dirty = True
                actions.append(
                    {
                        "id": rec.get("id"),
                        "volume_name": rec.get("volume_name"),
                        "tab": tab,
                        "row": row_num,
                        "action": "already_synced",
                        "reason": patch["reason"],
                    }
                )
                continue

            if dry_run:
                actions.append(
                    {
                        "id": rec.get("id"),
                        "volume_name": rec.get("volume_name"),
                        "tab": tab,
                        "row": row_num,
                        "action": "would_update",
                        "patch": patch,
                    }
                )
                continue

            try:
                if patch["owned_changed"]:
                    self._gws_update_values(f"{tab}!D{int(row_num)}", [[patch["new_owned"]]])
                if patch["notes_changed"]:
                    self._gws_update_values(f"{tab}!G{int(row_num)}", [[patch["new_notes"]]])
                rec["sheet_synced"] = True
                rec["sheet_synced_at"] = utc_now_iso()
                dirty = True
                updated_count += 1
                actions.append(
                    {
                        "id": rec.get("id"),
                        "volume_name": rec.get("volume_name"),
                        "tab": tab,
                        "row": row_num,
                        "action": "updated",
                        "patch": patch,
                    }
                )
            except Exception as exc:  # noqa: BLE001
                actions.append(
                    {
                        "id": rec.get("id"),
                        "volume_name": rec.get("volume_name"),
                        "tab": tab,
                        "row": row_num,
                        "action": "error",
                        "reason": f"sheet_write_failed:{exc}",
                    }
                )

        if dirty and not dry_run:
            synced_map = {
                str(r.get("id")): r.get("sheet_synced_at")
                for r in ledger.get("entries") or []
                if r.get("sheet_synced") and r.get("id")
            }
            with self._catalog_lock():
                fresh_ledger = self.load_ledger()
                for f_rec in fresh_ledger.get("entries") or []:
                    fid = str(f_rec.get("id") or "")
                    if fid in synced_map:
                        f_rec["sheet_synced"] = True
                        f_rec["sheet_synced_at"] = synced_map[fid]
                self.save_ledger(fresh_ledger)

        return {
            "ok": True,
            "dry_run": dry_run,
            "updated_count": updated_count,
            "actions": actions,
        }
