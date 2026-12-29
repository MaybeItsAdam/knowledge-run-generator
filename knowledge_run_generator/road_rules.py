"""Time-aware road rules: closures, timed way bans, and timed turn bans.

Rules are represented as plain data (:class:`Rule`), fetched from Overpass and
cached alongside the fetch date, and applied to routing via lightweight
``networkx.restricted_view`` overlays (never copying the graph).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import json
import math
from pathlib import Path
import re

import networkx as nx

from .aliases import normalise
from .osm_pois import fetch_overpass
from .router import (
    _best_edge_data,
    _route_length,
    get_ordered_route,
    nodes_to_coords_geometry,
)
from .taxi_profile import (
    TEMPORARY_CLOSURES,
    _edge_osmids,
    _values,
    restriction_exempts_taxi,
)
from .validator import _build_prohibited_set, _haversine, parse_restriction_relations
from .verify import check_route

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

WAY_CHUNK_SIZE = 3000
#: How far from the start or end a shut street may still be used for access
#: when there is no other way in or out.
ACCESS_RADIUS_M = 250.0

WAY_CONDITIONAL_KEYS = (
    "motorcar:conditional",
    "motor_vehicle:conditional",
    "vehicle:conditional",
    "access:conditional",
)
BAN_VALUES = {"no", "private", "permit", "destination"}
TAXI_EXEMPT_VALUES = {"yes", "designated"}

_TAXI_RESTRICTION_TYPES = {
    "",
    "restriction",
    "restriction:motor_vehicle",
    "restriction:motorcar",
    "restriction:vehicle",
    "restriction:taxi",
    "restriction:psv",
}

_DAY_MAP = {
    "mo": 0, "mon": 0, "monday": 0,
    "tu": 1, "tue": 1, "tues": 1, "tuesday": 1,
    "we": 2, "wed": 2, "wednesday": 2,
    "th": 3, "thu": 3, "thur": 3, "thurs": 3, "thursday": 3,
    "fr": 4, "fri": 4, "friday": 4,
    "sa": 5, "sat": 5, "saturday": 5,
    "su": 6, "sun": 6, "sunday": 6,
}
_DAY_LABELS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_ALL_DAYS = (0, 1, 2, 3, 4, 5, 6)

_MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}
_MONTH_PAT = (
    r"(?:january|jan|february|feb|march|mar|april|apr|may|june|jun|"
    r"july|jul|august|aug|september|sept|sep|october|oct|november|nov|december|dec)"
)

_DAY_PAT = (
    r"(?:monday|mon|mo|tuesday|tues|tue|tu|wednesday|wed|we|"
    r"thursday|thurs|thur|thu|th|friday|fri|fr|saturday|sat|sa|sunday|sun|su)"
)
_DAY_SPEC_RE = re.compile(rf"^({_DAY_PAT})(?:\s*-\s*({_DAY_PAT}))?$", re.I)
_DAY_PREFIX_RE = re.compile(rf"^({_DAY_PAT}(?:\s*-\s*{_DAY_PAT})?):?\s+(.+)$", re.I)

_TIME_END_PAT = r"(?:\d{1,2}:\d{2}|\d{4}|sunset)"
_TIME_RANGE_RE = re.compile(rf"^({_TIME_END_PAT})\s*-\s*({_TIME_END_PAT})$", re.I)
_QUOTED_COMMENT_RE = re.compile(r'"[^"]*"')
_OFF_CLAUSE_RE = re.compile(r"^(.+?)\s+off$", re.I)
_HOLIDAY_TOKEN_RE = re.compile(r"^(?:sh|ph)$", re.I)
_HOLIDAY_OFF_RE = re.compile(r"^(?:sh|ph)(?:\s*,\s*(?:sh|ph))*\s+off$", re.I)
_SEASONAL_PREFIX_RE = re.compile(
    rf"^(?:{_MONTH_PAT}(?:\s+\d{{1,2}}(?!:\d|\d))?\s*-\s*{_MONTH_PAT}(?:\s+\d{{1,2}}(?!:\d|\d))?|"
    rf"{_MONTH_PAT}\s+\d{{1,2}}(?!:\d|\d)\s*-\s*\d{{1,2}}(?!:\d|\d))"
    rf"(?:\s*:\s*|\s+|$)(.*)$",
    re.I,
)

_DATED_YMD_WORD_RE = re.compile(
    rf"^(\d{{4}})\s+({_MONTH_PAT})\s+(\d{{1,2}})(?:\s+\d{{1,2}}:?\d{{2}})?$",
    re.I,
)
_DATED_ISO_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})(?:\s+\d{1,2}:?\d{2})?$"
)
_DATED_MD_WORD_RE = re.compile(
    rf"^({_MONTH_PAT})\s+(\d{{1,2}})(?:\s+\d{{1,2}}:?\d{{2}})?$",
    re.I,
)
_DATED_DAY_ONLY_RE = re.compile(r"^(\d{1,2})(?:\s+\d{1,2}:?\d{2})?$")
_DATED_TIME_ONLY_RE = re.compile(r"^\d{1,2}:?\d{2}$")
_DATED_RANGE_RE = re.compile(
    rf"^(\d{{4}}\s+{_MONTH_PAT}\s+\d{{1,2}}(?:\s+\d{{1,2}}:?\d{{2}})?|"
    rf"\d{{4}}-\d{{2}}-\d{{2}}(?:\s+\d{{1,2}}:?\d{{2}})?)"
    rf"(?:\s*-\s*(.+))?$",
    re.I,
)

_TIME_LIKE_RE = re.compile(
    r"\b(?:\d{1,2}:\d{2}|24/7|"
    r"mo|mon|monday|tu|tue|tues|tuesday|we|wed|wednesday|"
    r"th|thu|thur|thurs|thursday|fr|fri|friday|sa|sat|saturday|su|sun|sunday|"
    r"jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|"
    r"sh|ph|sd|sunrise|sunset|dawn|dusk|school|holiday|holidays|"
    r"weekday|weekdays|weekend|weekends|peak|night|evening|morning|event|match)\b",
    re.I,
)


# ---------------------------------------------------------------------------
# Rules as data
# ---------------------------------------------------------------------------

@dataclass
class Rule:
    """One road rule: a closure, timed way ban, or timed turn ban.

    ``when`` is a normalised list of ``(day, start_min, end_min)`` weekly
    windows (``day`` 0=Mon..6=Sun, ``0 <= start_min < end_min <= 1440``), or
    ``None`` when the rule is always active.
    """

    id: str
    kind: str  # "closure" | "timed_way_ban" | "timed_turn_ban"
    name: str
    way_ids: list[int] = field(default_factory=list)
    relation: dict | None = None
    when: list[tuple[int, int, int]] | None = None
    raw_condition: str = ""
    value: str = "no"
    source: str = ""
    checked_on: str = ""
    seasonal: bool = False

    def __post_init__(self) -> None:
        if not self.seasonal and self.raw_condition and is_seasonal_condition(self.raw_condition):
            self.seasonal = True

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "name": self.name,
            "way_ids": [int(w) for w in self.way_ids],
            "relation": self.relation,
            "when": [list(w) for w in self.when] if self.when is not None else None,
            "raw_condition": self.raw_condition,
            "value": self.value,
            "source": self.source,
            "checked_on": self.checked_on,
            "seasonal": bool(self.seasonal),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Rule":
        when_raw = d.get("when")
        when = [tuple(int(x) for x in w) for w in when_raw] if when_raw is not None else None
        return cls(
            id=str(d["id"]),
            kind=str(d["kind"]),
            name=str(d.get("name", "")),
            way_ids=[int(w) for w in d.get("way_ids") or []],
            relation=d.get("relation"),
            when=when,
            raw_condition=str(d.get("raw_condition", "")),
            value=str(d.get("value", "no")),
            source=str(d.get("source", "")),
            checked_on=str(d.get("checked_on", "")),
            seasonal=bool(d.get("seasonal", False)),
        )


@dataclass
class RuleSet:
    rules: list[Rule] = field(default_factory=list)
    unparsed: list[dict] = field(default_factory=list)
    checked_on: str = ""

    def to_dict(self) -> dict:
        return {
            "checked_on": self.checked_on,
            "rules": [r.to_dict() for r in self.rules],
            "unparsed": list(self.unparsed),
        }

    @classmethod
    def from_dict(cls, d: dict) -> "RuleSet":
        return cls(
            rules=[Rule.from_dict(r) for r in d.get("rules") or []],
            unparsed=list(d.get("unparsed") or []),
            checked_on=str(d.get("checked_on", "")),
        )


# ---------------------------------------------------------------------------
# Weekly windows & opening-hours condition parser
# ---------------------------------------------------------------------------

def merge_windows(windows: list[tuple[int, int, int]]) -> list[tuple[int, int, int]]:
    """Normalise and merge overlapping or adjacent weekly windows."""
    by_day: dict[int, list[tuple[int, int]]] = {}
    for d, s, e in windows:
        if 0 <= d <= 6 and 0 <= s < e <= 1440:
            by_day.setdefault(d, []).append((s, e))
    out: list[tuple[int, int, int]] = []
    for d in sorted(by_day):
        ivs = sorted(by_day[d])
        cs, ce = ivs[0]
        for s, e in ivs[1:]:
            if s <= ce:
                ce = max(ce, e)
            else:
                out.append((d, cs, ce))
                cs, ce = s, e
        out.append((d, cs, ce))
    return out


def split_by_active_rules(rules: list[Rule]) -> list[tuple[list[tuple[int, int, int]], bool]]:
    """Cut the week where the set of rules in force changes.

    Returns ``(windows, seasonal)`` per distinct set. Without the cut, a street
    shut on weekdays and one shut every day would both be reported as shut
    every day.
    """
    sets: dict[tuple, list[tuple[int, int, int]]] = {}
    for day in range(7):
        spans = [(i, s, e) for i, r in enumerate(rules)
                 for d, s, e in (r.when or []) if d == day]
        cuts = sorted({t for _i, s, e in spans for t in (s, e)})
        for s, e in zip(cuts, cuts[1:]):
            active = tuple(sorted({i for i, s0, e0 in spans if s0 <= s and e <= e0}))
            if active:
                sets.setdefault(active, []).append((day, s, e))
    order = sorted(sets, key=lambda key: (key[0], key))
    return [(merge_windows(sets[key]), any(rules[i].seasonal for i in key)) for key in order]


def windows_overlap(
    w1: list[tuple[int, int, int]] | None,
    w2: list[tuple[int, int, int]] | None,
) -> bool:
    """True when two weekly window sets share at least one minute."""
    if w1 is None or w2 is None:
        return True
    for d1, s1, e1 in w1:
        for d2, s2, e2 in w2:
            if d1 == d2 and s1 < e2 and s2 < e1:
                return True
    return False


def subtract_windows(
    base: list[tuple[int, int, int]],
    cut: list[tuple[int, int, int]],
) -> list[tuple[int, int, int]]:
    """Remove every interval in ``cut`` from ``base``."""
    if not cut:
        return merge_windows(base)
    cut_by_day: dict[int, list[tuple[int, int]]] = {}
    for d, s, e in merge_windows(cut):
        cut_by_day.setdefault(d, []).append((s, e))
    out: list[tuple[int, int, int]] = []
    for d, s, e in merge_windows(base):
        segs = [(s, e)]
        for cs, ce in cut_by_day.get(d, ()):
            nxt: list[tuple[int, int]] = []
            for a, b in segs:
                if ce <= a or cs >= b:
                    nxt.append((a, b))
                else:
                    if a < cs:
                        nxt.append((a, cs))
                    if ce < b:
                        nxt.append((ce, b))
            segs = nxt
        for a, b in segs:
            out.append((d, a, b))
    return merge_windows(out)


def _fmt_min(m: int) -> str:
    m_mod = m % 1440 if m > 1440 else m
    return f"{m_mod // 60:02d}:{m_mod % 60:02d}"


def _fmt_days(days: list[int]) -> str:
    days = sorted(set(days))
    runs: list[tuple[int, int]] = []
    for d in days:
        if runs and d == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], d)
        else:
            runs.append((d, d))
    return ", ".join(
        _DAY_LABELS[a] if a == b else f"{_DAY_LABELS[a]}-{_DAY_LABELS[b]}"
        for a, b in runs
    )


def format_windows(
    windows: list[tuple[int, int, int]] | None,
    *,
    seasonal: bool = False,
) -> str:
    """Human-readable schedule string, e.g. ``'Mon-Fri 07:00-19:00'``."""
    if windows is None:
        return "Always"
    merged = merge_windows(windows)
    if not merged:
        return ""
    by_day: dict[int, list[tuple[int, int]]] = {d: [] for d in range(7)}
    for d, s, e in merged:
        by_day[d].append((s, e))

    # Re-stitch overnight pairs: (d, s>0, 1440) + ((d+1)%7, 0, e<1440).
    stitched: dict[int, list[tuple[int, int]]] = {d: list(v) for d, v in by_day.items()}
    consumed_morning: set[int] = set()
    for d in range(7):
        nxt = (d + 1) % 7
        if (
            stitched[d]
            and stitched[d][-1][1] == 1440
            and stitched[d][-1][0] > 0
            and by_day[nxt]
            and by_day[nxt][0][0] == 0
            and by_day[nxt][0][1] < 1440
        ):
            stitched[d][-1] = (stitched[d][-1][0], 1440 + by_day[nxt][0][1])
            consumed_morning.add(nxt)
    for d in consumed_morning:
        stitched[d] = [iv for iv in stitched[d] if not (iv[0] == 0 and iv[1] < 1440)]

    groups: list[tuple[list[int], tuple[tuple[int, int], ...]]] = []
    for d in range(7):
        times = tuple(stitched[d])
        if not times:
            continue
        for g_days, g_times in groups:
            if g_times == times:
                g_days.append(d)
                break
        else:
            groups.append(([d], times))

    text = "; ".join(
        f"{_fmt_days(g_days)} "
        + ", ".join(f"{_fmt_min(s)}-{_fmt_min(e)}" for s, e in g_times)
        for g_days, g_times in groups
    )
    return f"{text} (seasonal)" if seasonal and text else text


def is_time_like(cond: str) -> bool:
    """True if a condition string looks like a time/schedule condition."""
    return bool(_TIME_LIKE_RE.search(str(cond or "")))


def _strip_outer_parens(s: str) -> str:
    s = s.strip()
    if s.startswith("("):
        opens = s.count("(")
        closes = s.count(")")
        if opens > closes:
            s = s + ")" * (opens - closes)
    elif s.endswith(")"):
        opens = s.count("(")
        closes = s.count(")")
        if closes > opens:
            s = s[: -(closes - opens)].strip()
    while len(s) >= 2 and s[0] == "(" and s[-1] == ")":
        depth = 0
        wraps_all = True
        for i, ch in enumerate(s):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i < len(s) - 1:
                    wraps_all = False
                    break
        if wraps_all and depth == 0:
            s = s[1:-1].strip()
        else:
            break
    return s


def _split_top_level(text: str, sep: str) -> list[str]:
    """Split ``text`` on ``sep`` only outside parentheses and double quotes."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_quote = False
    for ch in text:
        if ch == '"':
            in_quote = not in_quote
        elif not in_quote:
            if ch == "(":
                depth += 1
            elif ch == ")" and depth > 0:
                depth -= 1
            elif ch == sep and depth == 0:
                parts.append("".join(buf).strip())
                buf = []
                continue
        buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())
    return [p for p in parts if p]


def _normalise_condition_text(raw: str) -> str:
    text = str(raw or "")
    text = _QUOTED_COMMENT_RE.sub(" ", text)
    text = text.replace("\u2013", "-").replace("\u2014", "-")
    text = _strip_outer_parens(text)
    return text.strip()


def _parse_day_spec(text: str) -> list[int] | None:
    m = _DAY_SPEC_RE.fullmatch(text.strip())
    if not m:
        return None
    d1 = _DAY_MAP[m.group(1).lower()]
    if m.group(2) is None:
        return [d1]
    d2 = _DAY_MAP[m.group(2).lower()]
    out = [d1]
    cur = d1
    while cur != d2:
        cur = (cur + 1) % 7
        out.append(cur)
    return out


def _parse_time_endpoint(text: str, *, is_end: bool) -> tuple[int, bool] | None:
    """Parse one time endpoint into ``(minutes, had_colon)``."""
    s = text.strip().lower()
    if s == "sunset":
        # Conservative London bounds: 16:00 when starting a ban, end of day
        # (24:00) when ending a ban.
        return (1440 if is_end else 16 * 60), True
    if ":" in s:
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
        if not m:
            return None
        h, mn = int(m.group(1)), int(m.group(2))
        had_colon = True
    else:
        m = re.fullmatch(r"(\d{2})(\d{2})", s)
        if not m:
            return None
        h, mn = int(m.group(1)), int(m.group(2))
        had_colon = False
    if is_end:
        if not ((0 <= h <= 23 and 0 <= mn <= 59) or (h == 24 and mn == 0)):
            return None
    else:
        if not (0 <= h <= 23 and 0 <= mn <= 59):
            return None
    return h * 60 + mn, had_colon


def _parse_time_range(text: str) -> tuple[int, int] | None:
    m = _TIME_RANGE_RE.fullmatch(text.strip())
    if not m:
        return None
    raw_s, raw_e = m.group(1), m.group(2)
    if raw_s.lower() == "sunset" and raw_e.lower() == "sunset":
        return None
    p1 = _parse_time_endpoint(raw_s, is_end=False)
    p2 = _parse_time_endpoint(raw_e, is_end=True)
    if p1 is None or p2 is None:
        return None
    start, c1 = p1
    end, c2 = p2
    # Avoid misparsing bare year ranges like "2024-2026" as 20:24-20:26.
    if not c1 and not c2:
        n1, n2 = int(raw_s), int(raw_e)
        if (
            1900 <= n1 <= 2099
            and 1900 <= n2 <= 2099
            and (n1 % 100 != 0 or n2 % 100 != 0)
        ):
            return None
    if end == 0 and start > 0:
        end = 1440
    if start == end:
        return None
    return start, end


def _add_time_range(
    out: list[tuple[int, int, int]], days: list[int], start: int, end: int
) -> None:
    for d in days:
        if start < end:
            out.append((d, start, end))
        else:
            # Overnight range (e.g. 22:00-05:00) splits at midnight.
            out.append((d, start, 1440))
            out.append(((d + 1) % 7, 0, end))


def _parse_clause_windows(
    clause: str,
    default_days: list[int] | None = None,
) -> tuple[list[tuple[int, int, int]] | None, list[int] | None]:
    """Parse one non-'off' clause into ``(windows, last_active_days)``."""
    clause = _strip_outer_parens(clause)
    if not clause:
        return [], default_days

    raw_windows: list[tuple[int, int, int]] = []
    pending_days: list[int] = []
    active_days: list[int] | None = None

    for part in _split_top_level(clause, ","):
        if _HOLIDAY_OFF_RE.fullmatch(part):
            if pending_days:
                return None, None
            continue
        if part == "24/7":
            if pending_days:
                return None, None
            raw_windows.extend((d, 0, 1440) for d in _ALL_DAYS)
            active_days = list(_ALL_DAYS)
            continue
        days = _parse_day_spec(part)
        if days is not None:
            pending_days.extend(days)
            continue
        tr = _parse_time_range(part)
        if tr is not None:
            if pending_days:
                return None, None
            use_days = (
                active_days
                if active_days is not None
                else (default_days if default_days is not None else list(_ALL_DAYS))
            )
            _add_time_range(raw_windows, use_days, tr[0], tr[1])
            continue
        m = _DAY_PREFIX_RE.fullmatch(part)
        if m:
            d_spec = _parse_day_spec(m.group(1))
            rest = _strip_outer_parens(m.group(2))
            if d_spec is not None and rest:
                active_days = pending_days + d_spec
                pending_days = []
                tr_single = _parse_time_range(rest)
                if tr_single is not None:
                    _add_time_range(raw_windows, active_days, tr_single[0], tr_single[1])
                    continue
                sub_parts = [sp.strip() for sp in re.split(r"[,;]", rest) if sp.strip()]
                if len(sub_parts) == 1:
                    sub_parts = [sp for sp in rest.split() if sp]
                sub_trs = [_parse_time_range(sp) for sp in sub_parts]
                if sub_trs and all(t is not None for t in sub_trs):
                    for t in sub_trs:
                        _add_time_range(raw_windows, active_days, t[0], t[1])
                    continue
        return None, None

    if pending_days:
        raw_windows.extend((d, 0, 1440) for d in pending_days)
        active_days = pending_days

    return raw_windows, (active_days if active_days is not None else default_days)


def is_seasonal_condition(raw: str) -> bool:
    """True when any clause of ``raw`` carries a seasonal month-range prefix."""
    text = _normalise_condition_text(raw)
    if not text:
        return False
    for clause in _split_top_level(text, ";"):
        if _SEASONAL_PREFIX_RE.fullmatch(_strip_outer_parens(clause)):
            return True
    return False


def parse_condition_details(
    raw: str,
) -> tuple[list[tuple[int, int, int]] | None, bool]:
    """Parse an opening-hours style condition into ``(weekly_windows, is_seasonal)``.

    Supports day ranges/lists, multiple time ranges (with or without colons,
    plus conservative ``sunset``), quoted comments, ``SH off``/``PH off``,
    day ``off`` subtractions (e.g. ``Th off``), missing closing brackets,
    and seasonal prefixes (applied conservatively all year).
    """
    text = _normalise_condition_text(raw)
    if not text:
        return None, False

    raw_windows: list[tuple[int, int, int]] = []
    seasonal = False
    last_days: list[int] | None = None

    for raw_clause in _split_top_level(text, ";"):
        clause = _strip_outer_parens(raw_clause)
        if not clause:
            continue

        sm = _SEASONAL_PREFIX_RE.fullmatch(clause)
        if sm:
            seasonal = True
            clause = sm.group(1).strip()
            if not clause:
                raw_windows.extend((d, 0, 1440) for d in _ALL_DAYS)
                last_days = list(_ALL_DAYS)
                continue

        om = _OFF_CLAUSE_RE.fullmatch(clause)
        if om:
            off_body = om.group(1).strip()
            off_parts = [p.strip() for p in _split_top_level(off_body, ",") if p.strip()]
            is_clause_off = len(off_parts) == 1 or all(
                _HOLIDAY_TOKEN_RE.fullmatch(p) or _parse_day_spec(p) is not None
                for p in off_parts[:-1]
            )
            if is_clause_off:
                non_holiday = [p for p in off_parts if not _HOLIDAY_TOKEN_RE.fullmatch(p)]
                if not non_holiday:
                    continue
                off_wins, _ = _parse_clause_windows(", ".join(non_holiday))
                if off_wins is None:
                    return None, False
                raw_windows = subtract_windows(raw_windows, off_wins)
                continue

        c_wins, last_days = _parse_clause_windows(clause, default_days=last_days)
        if c_wins is None:
            return None, False
        raw_windows.extend(c_wins)

    merged = merge_windows(raw_windows)
    return (merged, seasonal) if merged else (None, False)


def parse_condition(raw: str) -> list[tuple[int, int, int]] | None:
    """Parse an opening-hours style condition into normalised weekly windows.

    Returns ``None`` when the condition cannot be parsed.
    """
    wins, _seasonal = parse_condition_details(raw)
    return wins


def _parse_full_date(text: str) -> date | None:
    s = text.strip()
    m = _DATED_YMD_WORD_RE.fullmatch(s)
    if m:
        try:
            return date(int(m.group(1)), _MONTH_MAP[m.group(2).lower()], int(m.group(3)))
        except ValueError:
            return None
    m = _DATED_ISO_RE.fullmatch(s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


def dated_oneoff_end_date(raw: str) -> date | None:
    """If ``raw`` is a dated one-off condition (e.g. ``2026 Sep 4 19:00-2026 Sep 6 14:00``),
    return its latest end :class:`datetime.date`; otherwise return ``None``."""
    text = _normalise_condition_text(raw)
    if not text:
        return None
    end_dates: list[date] = []
    for raw_clause in _split_top_level(text, ";"):
        clause = _strip_outer_parens(raw_clause)
        if not clause:
            continue
        for part in _split_top_level(clause, ","):
            m = _DATED_RANGE_RE.fullmatch(part)
            if not m:
                return None
            start_dt = _parse_full_date(m.group(1))
            if start_dt is None:
                return None
            rhs = m.group(2)
            if rhs is None:
                end_dates.append(start_dt)
                continue
            rhs = rhs.strip()
            end_dt = _parse_full_date(rhs)
            if end_dt is not None:
                end_dates.append(end_dt)
                continue
            md = _DATED_MD_WORD_RE.fullmatch(rhs)
            if md:
                try:
                    end_dates.append(
                        date(start_dt.year, _MONTH_MAP[md.group(1).lower()], int(md.group(2)))
                    )
                except ValueError:
                    return None
                continue
            d_only = _DATED_DAY_ONLY_RE.fullmatch(rhs)
            if d_only:
                try:
                    end_dates.append(
                        date(start_dt.year, start_dt.month, int(d_only.group(1)))
                    )
                except ValueError:
                    return None
                continue
            if _DATED_TIME_ONLY_RE.fullmatch(rhs):
                end_dates.append(start_dt)
                continue
            return None
    return max(end_dates) if end_dates else None


def _parse_checked_on(checked_on: str | None) -> date | None:
    if not checked_on:
        return None
    try:
        return date.fromisoformat(str(checked_on).strip()[:10])
    except ValueError:
        return None


def split_conditional_clauses(raw: str) -> list[tuple[str, str]]:
    """Split an OSM ``*:conditional`` tag value into ``[(value, condition)]``."""
    s = str(raw or "")
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_quote = False
    for i, ch in enumerate(s):
        if ch == '"':
            in_quote = not in_quote
            buf.append(ch)
            continue
        if not in_quote:
            if ch == "(":
                depth += 1
            elif ch == ")" and depth > 0:
                depth -= 1
            if ch == ";":
                if depth == 0:
                    parts.append("".join(buf).strip())
                    buf = []
                    continue
                # If a previous '(' was left unclosed, still split before a new
                # ``value @ condition`` clause, never on an inner ``;`` clause.
                rest = s[i + 1 :]
                next_semi = rest.find(";")
                segment = rest if next_semi == -1 else rest[:next_semi]
                if "@" in segment and ")" not in segment.split("@", 1)[0]:
                    parts.append("".join(buf).strip())
                    buf = []
                    depth = 0
                    continue
        buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())

    clauses: list[tuple[str, str]] = []
    for part in parts:
        if not part:
            continue
        if "@" in part:
            val, cond = part.split("@", 1)
            clauses.append((val.strip().lower(), cond.strip()))
        elif clauses:
            prev_val, prev_cond = clauses[-1]
            clauses[-1] = (prev_val, f"{prev_cond}; {part}")
        else:
            clauses.append(("", part))
    return clauses


# ---------------------------------------------------------------------------
# Building rules from closures and Overpass payloads
# ---------------------------------------------------------------------------

def closure_rules(checked_on: str | None = None) -> list[Rule]:
    """Always-active closure rules derived from :data:`TEMPORARY_CLOSURES`."""
    checked = checked_on or date.today().isoformat()
    return [
        Rule(
            id=f"closure:{c.name.lower().replace(' ', '_')}",
            kind="closure",
            name=c.name,
            way_ids=[int(w) for w in c.ways],
            when=None,
            raw_condition="",
            value="no",
            source="temporary_closure",
            checked_on=checked,
        )
        for c in TEMPORARY_CLOSURES
    ]


def _plain_taxi_exempt(tags: dict) -> bool:
    """True when plain ``taxi`` or ``psv`` tags (ignoring ``*:lanes``) exempt taxis."""
    taxi_vals = set(_values(tags.get("taxi")))
    if taxi_vals:
        return bool(taxi_vals & TAXI_EXEMPT_VALUES)
    psv_vals = set(_values(tags.get("psv")))
    return bool(psv_vals & TAXI_EXEMPT_VALUES)


def _conditional_taxi_exempt_windows(
    tags: dict,
    wid: int,
    name: str,
    unparsed: list[dict],
    checked_date: date | None = None,
) -> list[tuple[int, int, int]]:
    """Weekly windows where ``taxi:conditional`` / ``psv:conditional`` admit taxis."""
    taxi_vals = set(_values(tags.get("taxi")))
    keys = (
        ("taxi:conditional",)
        if (taxi_vals or tags.get("taxi:conditional"))
        else ("psv:conditional",)
    )
    exempt: list[tuple[int, int, int]] = []
    for key in keys:
        raw = tags.get(key)
        if not raw:
            continue
        for val, cond in split_conditional_clauses(raw):
            if val not in TAXI_EXEMPT_VALUES:
                continue
            win, _seasonal = parse_condition_details(cond)
            if win is not None:
                exempt.extend(win)
            else:
                end_dt = dated_oneoff_end_date(cond)
                if end_dt is not None:
                    if checked_date is not None and end_dt < checked_date:
                        continue
                    unparsed.append({
                        "source": f"osm:way/{wid}",
                        "name": name,
                        "tag": key,
                        "raw": str(raw),
                    })
                elif is_time_like(cond):
                    unparsed.append({
                        "source": f"osm:way/{wid}",
                        "name": name,
                        "tag": key,
                        "raw": str(raw),
                    })
    return merge_windows(exempt)


def parse_way_rules(
    elements: list[dict],
    checked_on: str,
    way_names: dict[int, str] | None = None,
) -> tuple[list[Rule], list[dict]]:
    """Turn Overpass way elements into timed way-ban rules and unparsed items."""
    rules: list[Rule] = []
    unparsed: list[dict] = []
    wn = way_names or {}
    checked_date = _parse_checked_on(checked_on)

    for el in elements:
        if el.get("type") != "way":
            continue
        wid = int(el["id"])
        tags = el.get("tags") or {}
        name = str(tags.get("name") or wn.get(wid) or f"way/{wid}").strip()

        if _plain_taxi_exempt(tags):
            continue
        exempt_wins = _conditional_taxi_exempt_windows(
            tags, wid, name, unparsed, checked_date=checked_date
        )

        seen_for_way: set[tuple] = set()
        for key in WAY_CONDITIONAL_KEYS:
            raw = tags.get(key)
            if not raw:
                continue
            for idx, (val, cond) in enumerate(split_conditional_clauses(raw)):
                if val not in BAN_VALUES:
                    continue
                win, seasonal = parse_condition_details(cond)
                if win is None:
                    end_dt = dated_oneoff_end_date(cond)
                    if end_dt is not None:
                        if checked_date is not None and end_dt < checked_date:
                            continue
                        unparsed.append({
                            "source": f"osm:way/{wid}",
                            "name": name,
                            "tag": key,
                            "raw": str(raw),
                        })
                    elif is_time_like(cond):
                        unparsed.append({
                            "source": f"osm:way/{wid}",
                            "name": name,
                            "tag": key,
                            "raw": str(raw),
                        })
                    continue
                eff = subtract_windows(win, exempt_wins)
                if not eff:
                    continue
                dedup = (val, tuple(eff), seasonal)
                if dedup in seen_for_way:
                    continue
                seen_for_way.add(dedup)
                rules.append(Rule(
                    id=f"way:{wid}:{key}:{idx}",
                    kind="timed_way_ban",
                    name=name,
                    way_ids=[wid],
                    when=eff,
                    raw_condition=cond,
                    value=val,
                    source=f"osm:way/{wid}",
                    checked_on=checked_on,
                    seasonal=seasonal,
                ))

    return rules, unparsed


def parse_turn_rules(
    elements: list[dict],
    checked_on: str,
    way_names: dict[int, str] | None = None,
) -> tuple[list[Rule], list[dict]]:
    """Turn Overpass ``restriction:conditional`` relations into timed turn rules."""
    rules: list[Rule] = []
    unparsed: list[dict] = []
    wn = way_names or {}
    checked_date = _parse_checked_on(checked_on)

    for el in elements:
        if el.get("type") != "relation":
            continue
        tags = el.get("tags") or {}
        raw = tags.get("restriction:conditional")
        if not raw:
            continue
        rel_type = str(tags.get("type") or "").strip().lower()
        if rel_type not in _TAXI_RESTRICTION_TYPES:
            continue
        if restriction_exempts_taxi(tags):
            continue

        rel_id = int(el["id"])
        for idx, (val, cond) in enumerate(split_conditional_clauses(raw)):
            if not val.startswith("no_"):
                continue
            win, seasonal = parse_condition_details(cond)
            if win is None:
                end_dt = dated_oneoff_end_date(cond)
                if end_dt is not None:
                    if checked_date is not None and end_dt < checked_date:
                        continue
                    unparsed.append({
                        "source": f"osm:relation/{rel_id}",
                        "name": str(tags.get("name") or f"relation/{rel_id}"),
                        "tag": "restriction:conditional",
                        "raw": str(raw),
                    })
                elif is_time_like(cond):
                    unparsed.append({
                        "source": f"osm:relation/{rel_id}",
                        "name": str(tags.get("name") or f"relation/{rel_id}"),
                        "tag": "restriction:conditional",
                        "raw": str(raw),
                    })
                continue
            synth = {**el, "tags": {**tags, "restriction": val}}
            parsed = parse_restriction_relations([synth])
            if not parsed:
                continue
            rel_data = parsed[0]
            name = str(tags.get("name") or "").strip()
            if not name:
                fn = wn.get(int(rel_data["from_way"]))
                tn = wn.get(int(rel_data["to_way"]))
                pretty = val.replace("_", " ")
                name = f"{pretty} ({fn} -> {tn})" if (fn and tn) else f"{pretty} (relation/{rel_id})"
            rules.append(Rule(
                id=f"turn:{rel_id}:{val}:{idx}",
                kind="timed_turn_ban",
                name=name,
                relation=rel_data,
                when=win,
                raw_condition=cond,
                value=val,
                source=f"osm:relation/{rel_id}",
                checked_on=checked_on,
                seasonal=seasonal,
            ))

    return rules, unparsed


def _graph_way_names(G) -> tuple[list[int], dict[int, str]]:
    way_ids: set[int] = set()
    way_names: dict[int, str] = {}
    for _u, _v, data in G.edges(data=True):
        raw_name = data.get("name")
        if isinstance(raw_name, list):
            raw_name = raw_name[0] if raw_name else None
        name = str(raw_name).strip() if raw_name and not isinstance(raw_name, float) else ""
        for wid in _edge_osmids(data):
            way_ids.add(wid)
            if name and wid not in way_names:
                way_names[wid] = name
    return sorted(way_ids), way_names


def fetch_rules(G, checked_on: str | None = None, fetcher=None) -> RuleSet:
    """Fetch timed way bans and timed turn bans from Overpass, plus closures."""
    checked = checked_on or date.today().isoformat()
    call_overpass = fetcher or fetch_overpass

    rules: list[Rule] = closure_rules(checked)
    unparsed: list[dict] = []
    way_ids, way_names = _graph_way_names(G)

    for i in range(0, len(way_ids), WAY_CHUNK_SIZE):
        chunk = way_ids[i : i + WAY_CHUNK_SIZE]
        ids_csv = ",".join(str(w) for w in chunk)
        query = (
            "[out:json][timeout:180];\n"
            f"way(id:{ids_csv})->.w;\n"
            "(\n"
            '  way.w["access:conditional"];\n'
            '  way.w["vehicle:conditional"];\n'
            '  way.w["motor_vehicle:conditional"];\n'
            '  way.w["motorcar:conditional"];\n'
            ");\n"
            "out tags;"
        )
        payload = call_overpass(query)
        w_rules, w_unparsed = parse_way_rules(
            payload.get("elements", []), checked, way_names
        )
        rules.extend(w_rules)
        unparsed.extend(w_unparsed)

    ys = [d["y"] for _, d in G.nodes(data=True) if "y" in d]
    xs = [d["x"] for _, d in G.nodes(data=True) if "x" in d]
    if ys and xs:
        south, north = min(ys), max(ys)
        west, east = min(xs), max(xs)
        turn_query = (
            "[out:json][timeout:180];\n"
            f'relation["restriction:conditional"]({south},{west},{north},{east});\n'
            "out body;"
        )
        payload = call_overpass(turn_query)
        t_rules, t_unparsed = parse_turn_rules(
            payload.get("elements", []), checked, way_names
        )
        rules.extend(t_rules)
        unparsed.extend(t_unparsed)

    return RuleSet(rules=rules, unparsed=unparsed, checked_on=checked)


def load_or_fetch_rules(
    G, cache_path: Path | str, *, refresh: bool = False, fetcher=None
) -> RuleSet:
    """Load cached rules from ``cache_path`` unless ``refresh`` or missing."""
    path = Path(cache_path)
    if path.exists() and not refresh:
        return RuleSet.from_dict(json.loads(path.read_text(encoding="utf-8")))
    ruleset = fetch_rules(G, fetcher=fetcher)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ruleset.to_dict(), indent=2), encoding="utf-8")
    return ruleset


# ---------------------------------------------------------------------------
# Graph views & time-aware routing
# ---------------------------------------------------------------------------

class RuleIndex:
    """Precomputed edge and turn-triple lookup for a graph and rule list."""

    def __init__(self, G, rules: list[Rule]):
        self.G = G
        self.rules = list(rules)
        self.always_rules = [r for r in self.rules if r.when is None]
        self.timed_rules = [r for r in self.rules if r.when is not None]
        self.way_edges: dict[int, set] = {}
        self.turn_triples: dict[str, set[tuple[int, int, int]]] = {}

        relevant_ways = {w for r in self.rules for w in r.way_ids}
        if relevant_ways:
            if G.is_multigraph():
                for u, v, k, data in G.edges(keys=True, data=True):
                    for wid in _edge_osmids(data):
                        if wid in relevant_ways:
                            self.way_edges.setdefault(wid, set()).add((u, v, k))
            else:
                for u, v, data in G.edges(data=True):
                    for wid in _edge_osmids(data):
                        if wid in relevant_ways:
                            self.way_edges.setdefault(wid, set()).add((u, v))

        self.always_blocked_edges: set = set()
        for r in self.always_rules:
            for wid in r.way_ids:
                self.always_blocked_edges.update(self.way_edges.get(wid, ()))

        for r in self.rules:
            if r.kind != "timed_turn_ban" or not r.relation:
                continue
            try:
                via = int(r.relation["via_node"])
            except (KeyError, TypeError, ValueError):
                self.turn_triples[r.id] = set()
                continue
            if via not in G.nodes:
                self.turn_triples[r.id] = set()
                continue
            # Build a tiny local graph of edges touching via_node so we reuse
            # validator._build_prohibited_set without rescanning the full graph.
            sub = nx.MultiDiGraph()
            for u, v, data in (
                list(G.in_edges(via, data=True)) + list(G.out_edges(via, data=True))
            ):
                if data.get("osmid") is not None:
                    sub.add_edge(u, v, osmid=data["osmid"])
            self.turn_triples[r.id] = _build_prohibited_set(
                sub, [r.relation], profile="taxi"
            )

    def _incident_edges_with_data(self, node: int) -> list[tuple[tuple, dict]]:
        if node not in self.G.nodes:
            return []
        out: list[tuple[tuple, dict]] = []
        if self.G.is_multigraph():
            for u, v, k, data in self.G.in_edges(node, keys=True, data=True):
                out.append(((u, v, k), data))
            for u, v, k, data in self.G.out_edges(node, keys=True, data=True):
                out.append(((u, v, k), data))
        else:
            for u, v, data in self.G.in_edges(node, data=True):
                out.append(((u, v), data))
            for u, v, data in self.G.out_edges(node, data=True):
                out.append(((u, v), data))
        return out

    def _incident_edge_keys(self, nodes: tuple[int, ...]) -> set:
        keys: set = set()
        for n in nodes:
            for ek, _data in self._incident_edges_with_data(n):
                keys.add(ek)
        return keys

    def snap_off_always_closed(
        self, node: int, which: str
    ) -> tuple[int, str | None, list[Rule]]:
        """If ``node`` only has edges on always-closed ways, move it to the
        nearest graph node with an open edge.

        Returns ``(effective_node, moved_message_or_none, closed_rules)``.
        """
        if node not in self.G.nodes or not self.always_blocked_edges:
            return node, None, []
        incident = self._incident_edges_with_data(node)
        if not incident:
            return node, None, []
        if any(ek not in self.always_blocked_edges for ek, _data in incident):
            return node, None, []

        incident_ways: set[int] = set()
        for _ek, data in incident:
            incident_ways.update(_edge_osmids(data))
        closed_rules = [
            r for r in self.always_rules if any(w in incident_ways for w in r.way_ids)
        ]
        closed_name = next((r.name for r in closed_rules if r.name), "")
        if not closed_name:
            for _ek, data in incident:
                raw_name = data.get("name")
                if isinstance(raw_name, list):
                    raw_name = raw_name[0] if raw_name else None
                if raw_name and not isinstance(raw_name, float):
                    closed_name = str(raw_name).strip()
                    if closed_name:
                        break
        closed_name = closed_name or "closed road"

        G_open = self.restricted_graph(self.always_rules)
        nd = self.G.nodes[node]
        if "x" not in nd or "y" not in nd:
            return node, None, closed_rules
        lat0, lon0 = float(nd["y"]), float(nd["x"])
        cos_lat = math.cos(math.radians(lat0))

        def _nearest(prefer_directional: bool) -> int | None:
            best_node: int | None = None
            best_m = float("inf")
            best_d2 = float("inf")
            for m, mdata in self.G.nodes(data=True):
                if m == node or "x" not in mdata or "y" not in mdata:
                    continue
                if prefer_directional:
                    if which == "start" and G_open.out_degree(m) == 0:
                        continue
                    if which == "end" and G_open.in_degree(m) == 0:
                        continue
                elif G_open.degree(m) == 0:
                    continue
                lat_m, lon_m = float(mdata["y"]), float(mdata["x"])
                d2 = (lat_m - lat0) ** 2 + ((lon_m - lon0) * cos_lat) ** 2
                if best_d2 < float("inf") and d2 > best_d2 * 1.2:
                    continue
                dist_m = _haversine(lat0, lon0, lat_m, lon_m)
                if dist_m < best_m:
                    best_m = dist_m
                    best_d2 = d2
                    best_node = m
            return best_node

        target = _nearest(prefer_directional=True)
        if target is None:
            target = _nearest(prefer_directional=False)
        if target is None:
            return node, None, closed_rules
        return target, f"{which} moved off {closed_name}", closed_rules

    def blocked_edges(
        self,
        rules: list[Rule],
        endpoint_ways: set[int] | frozenset[int] = frozenset(),
    ) -> set:
        blocked: set = set()
        for r in rules:
            for wid in self.effective_way_ids(r, endpoint_ways):
                blocked.update(self.way_edges.get(wid, ()))
        return blocked

    def endpoint_ways(self, origin: int, dest: int) -> set[int]:
        """All OSM way IDs incident to ``origin`` or ``dest``."""
        ways: set[int] = set()
        for n in (origin, dest):
            if n not in self.G.nodes:
                continue
            for _u, _v, data in self.G.in_edges(n, data=True):
                ways.update(_edge_osmids(data))
            for _u, _v, data in self.G.out_edges(n, data=True):
                ways.update(_edge_osmids(data))
        return ways

    def effective_way_ids(
        self, rule: Rule, endpoint_ways: set[int] | frozenset[int]
    ) -> list[int]:
        if rule.value == "destination":
            return [w for w in rule.way_ids if w not in endpoint_ways]
        return list(rule.way_ids)

    def restricted_graph(
        self,
        rules: list[Rule],
        endpoint_ways: set[int] | frozenset[int] = frozenset(),
    ):
        """Return a ``networkx.restricted_view`` excluding banned ways."""
        blocked: set = set()
        for r in rules:
            for wid in self.effective_way_ids(r, endpoint_ways):
                blocked.update(self.way_edges.get(wid, ()))
        if not blocked:
            return self.G
        return nx.restricted_view(self.G, (), blocked)

    def prohibited_turns_for(
        self, base_prohibited: set | None, rules: list[Rule]
    ) -> set:
        extra: set = set()
        for r in rules:
            if r.kind == "timed_turn_ban":
                extra.update(self.turn_triples.get(r.id, ()))
        if not extra:
            return base_prohibited or set()
        return (base_prohibited or set()) | extra

    def rules_hit_by_route(
        self,
        G_used,
        route_nodes: list[int],
        rules: list[Rule],
        endpoint_ways: set[int] | frozenset[int] = frozenset(),
    ) -> list[Rule]:
        if not route_nodes or len(route_nodes) < 2:
            return []
        used_ways: set[int] = set()
        for u, v in zip(route_nodes, route_nodes[1:]):
            data = _best_edge_data(G_used.get_edge_data(u, v))
            if data:
                used_ways.update(_edge_osmids(data))
        used_triples = {
            (route_nodes[i], route_nodes[i + 1], route_nodes[i + 2])
            for i in range(len(route_nodes) - 2)
        }
        hits: list[Rule] = []
        for r in rules:
            if r.kind == "timed_turn_ban":
                if self.turn_triples.get(r.id, set()) & used_triples:
                    hits.append(r)
            else:
                eff = self.effective_way_ids(r, endpoint_ways)
                if any(w in used_ways for w in eff):
                    hits.append(r)
        return hits


def _edge_within(G, edge, node: int, radius_m: float) -> bool:
    """Both ends of ``edge`` lie within ``radius_m`` of ``node``."""
    here = G.nodes[node]
    if "x" not in here or "y" not in here:
        return False
    return all(
        _haversine(here["y"], here["x"], G.nodes[n]["y"], G.nodes[n]["x"]) <= radius_m
        for n in edge[:2]
        if "x" in G.nodes[n] and "y" in G.nodes[n]
    )


def _coords_key(coords: list) -> tuple:
    return tuple((round(float(p[0]), 6), round(float(p[1]), 6)) for p in coords)


def _affected_entry(rule: Rule) -> dict:
    return {
        "name": rule.name,
        "when": format_windows(rule.when, seasonal=rule.seasonal),
        "raw_condition": rule.raw_condition,
        "source": rule.source,
    }


def route_with_rules(
    G,
    origin: int,
    dest: int,
    rule_index: RuleIndex,
    *,
    prohibited_turns: set | None = None,
    taxi_rules=None,
    directions_fn=None,
    steps_fn=None,
) -> dict:
    """Compute the main route (with closures applied) and any timed variants.

    Returns a dict with ``main_nodes``, ``G_main``, ``main_turns``,
    ``closure_changed``, ``affected_by``, ``variants``, optional
    ``endpoint_moved``, and optional ``error``.
    """
    base_turns = prohibited_turns or set()

    eff_origin, start_moved, start_closed = rule_index.snap_off_always_closed(
        origin, "start"
    )
    eff_dest, end_moved, end_closed = rule_index.snap_off_always_closed(
        dest, "end"
    )
    moved_msgs = [m for m in (start_moved, end_moved) if m]
    endpoint_moved = "; ".join(moved_msgs) if moved_msgs else None
    moved_closed_rules: list[Rule] = []
    seen_mc: set[str] = set()
    for r in start_closed + end_closed:
        if r.id not in seen_mc:
            seen_mc.add(r.id)
            moved_closed_rules.append(r)

    ep_ways = rule_index.endpoint_ways(eff_origin, eff_dest)
    G_main = rule_index.restricted_graph(rule_index.always_rules, ep_ways)
    main_turns = rule_index.prohibited_turns_for(base_turns, rule_index.always_rules)

    if endpoint_moved and eff_origin == eff_dest:
        return {
            "error": "start and end snapped to the same node",
            "main_nodes": None,
            "G_main": G_main,
            "main_turns": main_turns,
            "closure_changed": True,
            "affected_by": [_affected_entry(r) for r in moved_closed_rules],
            "variants": [],
            "endpoint_moved": endpoint_moved,
        }

    unclosed_nodes, unclosed_info = get_ordered_route(
        G, eff_origin, eff_dest, [],
        prohibited_turns=base_turns,
        corridor_margin_deg=None,
        pure_length_cost=True,
    )
    route_closure_hits = rule_index.rules_hit_by_route(
        G, unclosed_nodes or [], rule_index.always_rules, ep_ways
    )
    closure_hits = list(moved_closed_rules)
    seen_ch = {r.id for r in closure_hits}
    for r in route_closure_hits:
        if r.id not in seen_ch:
            seen_ch.add(r.id)
            closure_hits.append(r)

    if unclosed_nodes and not route_closure_hits:
        main_nodes = unclosed_nodes
        main_info = unclosed_info
        closure_changed = bool(endpoint_moved)
    elif unclosed_nodes:
        main_nodes, main_info = get_ordered_route(
            G_main, eff_origin, eff_dest, [],
            prohibited_turns=main_turns,
            corridor_margin_deg=None,
            pure_length_cost=True,
        )
        if endpoint_moved:
            closure_changed = True
        elif main_nodes and len(main_nodes) >= 2:
            closure_changed = (
                main_nodes != unclosed_nodes
                or _coords_key(nodes_to_coords_geometry(G_main, main_nodes))
                != _coords_key(nodes_to_coords_geometry(G, unclosed_nodes))
            )
        else:
            closure_changed = True
    else:
        main_nodes = None
        main_info = unclosed_info
        closure_changed = bool(endpoint_moved)

    if not main_nodes or len(main_nodes) < 2:
        reason = (
            "hit state cap"
            if (main_info or {}).get("hit_state_cap")
            else "no legal route found"
        )
        out_err = {
            "error": reason,
            "main_nodes": None,
            "G_main": G_main,
            "main_turns": main_turns,
            "closure_changed": closure_changed,
            "affected_by": [_affected_entry(r) for r in closure_hits],
            "variants": [],
        }
        if endpoint_moved:
            out_err["endpoint_moved"] = endpoint_moved
        return out_err

    timed_hits = rule_index.rules_hit_by_route(
        G_main, main_nodes, rule_index.timed_rules, ep_ways
    )

    affected_by: list[dict] = []
    seen_aff: set[tuple] = set()
    for r in closure_hits + timed_hits:
        entry = _affected_entry(r)
        key = (entry["name"], entry["when"], entry["raw_condition"], entry["source"])
        if key not in seen_aff:
            seen_aff.add(key)
            affected_by.append(entry)

    main_coords = nodes_to_coords_geometry(G_main, main_nodes)
    main_geom_key = _coords_key(main_coords)

    distinct_windows = split_by_active_rules(timed_hits)

    always_blocked = rule_index.blocked_edges(rule_index.always_rules, ep_ways)
    ep_incident = rule_index._incident_edge_keys((eff_origin, eff_dest))

    buckets: dict = {}
    order: list = []

    for win, win_seasonal in distinct_windows:
        overlapping = [
            r for r in rule_index.timed_rules if windows_overlap(r.when, win)
        ]
        active = rule_index.always_rules + overlapping
        G_var = rule_index.restricted_graph(active, ep_ways)
        var_turns = rule_index.prohibited_turns_for(base_turns, active)

        avoids: list[str] = []
        for r in timed_hits:
            if windows_overlap(r.when, win) and r.name not in avoids:
                avoids.append(r.name)

        var_nodes, var_info = get_ordered_route(
            G_var, eff_origin, eff_dest, [],
            prohibited_turns=var_turns,
            corridor_margin_deg=None,
            pure_length_cost=True,
        )
        access_only = False

        if not var_nodes or len(var_nodes) < 2:
            ep_timed_rules = [
                r for r in overlapping
                if r.kind == "timed_way_ban"
                and any(w in ep_ways for w in rule_index.effective_way_ids(r, ep_ways))
            ]
            timed_blocked = rule_index.blocked_edges(overlapping, ep_ways)
            near_edges = {
                e for e in timed_blocked
                if any(_edge_within(G, e, n, ACCESS_RADIUS_M)
                       for n in (eff_origin, eff_dest))
            }
            if ep_timed_rules or near_edges:
                ep_rule_edges: set = set()
                for r in ep_timed_rules:
                    for wid in rule_index.effective_way_ids(r, ep_ways):
                        if wid in ep_ways:
                            ep_rule_edges.update(rule_index.way_edges.get(wid, ()))
                ep_rule_names = {
                    normalise(r.name) for r in ep_timed_rules if r.name
                }
                named_rule_edges = set(ep_rule_edges)
                if ep_rule_names:
                    for r in overlapping:
                        if (
                            r.kind == "timed_way_ban"
                            and r.name
                            and normalise(r.name) in ep_rule_names
                        ):
                            for wid in rule_index.effective_way_ids(r, ep_ways):
                                named_rule_edges.update(
                                    rule_index.way_edges.get(wid, ())
                                )

                # Allow the endpoint's restricted road just for access: first
                # only edges directly touching start/end, then the endpoint
                # way(s), then same-named segments of that road if split.
                allow_tiers = (
                    ep_incident & ep_rule_edges,
                    ep_rule_edges,
                    named_rule_edges,
                    # Boxed in: every street around the endpoint is shut at
                    # once (Broadway Market E8), so one has to be used.
                    named_rule_edges | near_edges,
                )
                prev_blocked = always_blocked | timed_blocked
                for allow_edges in allow_tiers:
                    cand_blocked = always_blocked | (timed_blocked - allow_edges)
                    if cand_blocked == prev_blocked:
                        continue
                    prev_blocked = cand_blocked
                    G_try = (
                        G
                        if not cand_blocked
                        else nx.restricted_view(G, (), cand_blocked)
                    )
                    try_nodes, try_info = get_ordered_route(
                        G_try, eff_origin, eff_dest, [],
                        prohibited_turns=var_turns,
                        corridor_margin_deg=None,
                        pure_length_cost=True,
                    )
                    if try_nodes and len(try_nodes) >= 2:
                        G_var = G_try
                        var_nodes = try_nodes
                        var_info = try_info
                        access_only = True
                        break

        if not var_nodes or len(var_nodes) < 2:
            reason = (
                "hit state cap"
                if (var_info or {}).get("hit_state_cap")
                else "no legal route found"
            )
            bkey = ("error", reason)
            if bkey not in buckets:
                order.append(bkey)
                buckets[bkey] = {
                    "windows": list(win),
                    "seasonal": win_seasonal,
                    "avoids": list(avoids),
                    "error": reason,
                }
            else:
                buckets[bkey]["windows"].extend(win)
                buckets[bkey]["seasonal"] = buckets[bkey]["seasonal"] or win_seasonal
                for nm in avoids:
                    if nm not in buckets[bkey]["avoids"]:
                        buckets[bkey]["avoids"].append(nm)
            continue

        var_coords = nodes_to_coords_geometry(G_var, var_nodes)
        gkey = _coords_key(var_coords)
        if not access_only and gkey == main_geom_key:
            continue

        bkey = (access_only, gkey)
        if bkey not in buckets:
            var_length_m = round(_route_length(G_var, var_nodes), 1)
            var_dirs = directions_fn(G_var, var_nodes) if directions_fn else []
            var_problems = check_route(
                G_var, var_nodes,
                prohibited_turns=var_turns,
                taxi_rules=taxi_rules,
                shortest_m=var_length_m,
            )
            order.append(bkey)
            buckets[bkey] = {
                "windows": list(win),
                "seasonal": win_seasonal,
                "avoids": list(avoids),
                "length_m": var_length_m,
                "directions": var_dirs,
                "geometry": {"type": "LineString", "coordinates": var_coords},
                "nodes": [int(n) for n in var_nodes],
                "graph": G_var,
                "problems": var_problems,
                "access_only": access_only,
                "access_via": list(dict.fromkeys(
                    r.name for r in rule_index.rules_hit_by_route(
                        G_var, var_nodes, overlapping, ep_ways)
                    if r.kind == "timed_way_ban")) if access_only else [],
            }
        else:
            buckets[bkey]["windows"].extend(win)
            buckets[bkey]["seasonal"] = buckets[bkey]["seasonal"] or win_seasonal
            for nm in avoids:
                if nm not in buckets[bkey]["avoids"]:
                    buckets[bkey]["avoids"].append(nm)

    variants: list[dict] = []
    for key in order:
        b = buckets[key]
        when_str = format_windows(merge_windows(b["windows"]), seasonal=b["seasonal"])
        if "error" in b:
            variants.append({
                "when": when_str,
                "avoids": b["avoids"],
                "length_m": None,
                "directions": [],
                "geometry": None,
                "problems": [f"no legal variant: {b['error']}"],
                "error": b["error"],
            })
        else:
            v_entry = {
                "when": when_str,
                "avoids": b["avoids"],
                "length_m": b["length_m"],
                "directions": b["directions"],
                "geometry": b["geometry"],
                "nodes": b["nodes"],
                "problems": b["problems"],
            }
            if steps_fn:
                v_entry["steps"] = steps_fn(b["graph"], b["nodes"])
            if b.get("access_only"):
                v_entry["access_only"] = True
                v_entry["access_via"] = b["access_via"]
            variants.append(v_entry)

    out = {
        "main_nodes": main_nodes,
        "G_main": G_main,
        "main_turns": main_turns,
        "closure_changed": closure_changed,
        "affected_by": affected_by,
        "variants": variants,
    }
    if endpoint_moved:
        out["endpoint_moved"] = endpoint_moved
    return out
