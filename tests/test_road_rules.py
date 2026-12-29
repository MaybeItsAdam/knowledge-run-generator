"""Tests for the time-aware road-rules layer (no network, tiny hand-built graphs)."""

from __future__ import annotations

import networkx as nx

from knowledge_run_generator import road_rules
from knowledge_run_generator.road_rules import (
    Rule,
    RuleIndex,
    dated_oneoff_end_date,
    format_windows,
    is_time_like,
    load_or_fetch_rules,
    parse_condition,
    parse_condition_details,
    parse_turn_rules,
    parse_way_rules,
    route_with_rules,
    split_conditional_clauses,
    windows_overlap,
)


def _diamond_graph() -> nx.MultiDiGraph:
    """Tiny graph:
      1 --(way 10, 100m)--> 2 --(way 20, 100m)--> 3 --(way 30, 100m)--> 4
                             \\--(way 40, 200m)--> 5 --(way 50, 200m)-->/
    Shortest path 1->4 is 1-2-3-4 (300m, uses way 20).
    Detour via node 5 is 1-2-5-4 (500m, uses ways 40, 50).
    """
    G = nx.MultiDiGraph()
    coords = {
        1: (-0.100, 51.500),
        2: (-0.099, 51.500),
        3: (-0.098, 51.500),
        4: (-0.097, 51.500),
        5: (-0.098, 51.501),
    }
    for n, (x, y) in coords.items():
        G.add_node(n, x=x, y=y)

    edges = [
        (1, 2, 10, "Approach Road", 100.0),
        (2, 3, 20, "Direct Street", 100.0),
        (3, 4, 30, "Exit Road", 100.0),
        (2, 5, 40, "Detour North", 200.0),
        (5, 4, 50, "Detour East", 200.0),
    ]
    for u, v, wid, name, length in edges:
        G.add_edge(u, v, osmid=wid, name=name, length=length, highway="residential")
        G.add_edge(v, u, osmid=wid, name=name, length=length, highway="residential")
    return G


# ---------------------------------------------------------------------------
# Condition parsing
# ---------------------------------------------------------------------------

def test_parse_day_ranges_lists_and_multi_times():
    w1 = parse_condition("Mo-Fr 07:00-19:00")
    assert w1 == [(d, 420, 1140) for d in range(5)]
    assert format_windows(w1) == "Mon-Fri 07:00-19:00"

    w2 = parse_condition("Mo,We,Fr 08:15-09:15, 15:00-16:00")
    assert w2 == [
        (0, 495, 555), (0, 900, 960),
        (2, 495, 555), (2, 900, 960),
        (4, 495, 555), (4, 900, 960),
    ]
    assert format_windows(w2) == "Mon, Wed, Fri 08:15-09:15, 15:00-16:00"

    w3 = parse_condition("Mo-Fr 07:00-10:00; Sa 08:00-12:00")
    assert w3 == [(d, 420, 600) for d in range(5)] + [(5, 480, 720)]
    assert format_windows(w3) == "Mon-Fri 07:00-10:00; Sat 08:00-12:00"


def test_parse_overnight_range():
    w = parse_condition("Mo-Fr 22:00-05:00")
    assert w is not None
    # Mon evening, Tue-Fri morning + evening, Sat morning
    assert (0, 1320, 1440) in w
    assert (1, 0, 300) in w
    assert (5, 0, 300) in w
    assert (6, 0, 300) not in w
    assert format_windows(w) == "Mon-Fri 22:00-05:00"

    # Sunday overnight wraps cleanly onto Monday morning
    w_sun = parse_condition("Su 22:00-05:00")
    assert w_sun == [(0, 0, 300), (6, 1320, 1440)]
    assert format_windows(w_sun) == "Sun 22:00-05:00"
    assert windows_overlap(w_sun, parse_condition("Mo 04:00-06:00"))


def test_parse_sh_off_ignored():
    w = parse_condition("Mo-Fr 08:15-09:15, 15:00-16:00; SH off")
    assert w == parse_condition("Mo-Fr 08:15-09:15, 15:00-16:00")


def test_non_time_ignored_and_time_like_unparsed():
    elements = [
        {
            "type": "way",
            "id": 100,
            "tags": {
                "name": "Weight Lane",
                "motor_vehicle:conditional": "no @ (weight > 7.5); no @ (delivery)",
            },
        },
        {
            "type": "way",
            "id": 101,
            "tags": {
                "name": "Sunset Lane",
                "motor_vehicle:conditional": "no @ (Mo-Fr sunset-sunrise)",
            },
        },
    ]
    assert not is_time_like("weight > 7.5")
    assert is_time_like("Mo-Fr sunset-sunrise")

    rules, unparsed = parse_way_rules(elements, checked_on="2026-12-29")
    assert rules == []
    assert len(unparsed) == 1
    assert unparsed[0]["source"] == "osm:way/101"


# ---------------------------------------------------------------------------
# Taxi exemptions (way bans and turn bans)
# ---------------------------------------------------------------------------

def test_taxi_exemptions_on_ways():
    elements = [
        # Exempt: plain taxi=yes
        {
            "type": "way",
            "id": 1,
            "tags": {
                "name": "Taxi Open St",
                "motor_vehicle:conditional": "no @ (Mo-Fr 07:00-19:00)",
                "taxi": "yes",
            },
        },
        # Exempt: plain psv=designated
        {
            "type": "way",
            "id": 2,
            "tags": {
                "name": "PSV Gate St",
                "access:conditional": "no @ (Mo-Fr 07:00-19:00)",
                "psv": "designated",
            },
        },
        # Exempt: taxi:conditional allows taxis during the ban
        {
            "type": "way",
            "id": 3,
            "tags": {
                "name": "Cond Taxi St",
                "motor_vehicle:conditional": "no @ (Mo-Fr 07:00-19:00)",
                "taxi:conditional": "yes @ (Mo-Fr 07:00-19:00)",
            },
        },
        # Exempt: psv:conditional allows taxis during the ban
        {
            "type": "way",
            "id": 6,
            "tags": {
                "name": "Cond PSV St",
                "motor_vehicle:conditional": "no @ (Mo-Fr 07:00-19:00)",
                "psv:conditional": "designated @ (Mo-Fr 07:00-19:00)",
            },
        },
        # NOT exempt: only *:lanes tag is set
        {
            "type": "way",
            "id": 4,
            "tags": {
                "name": "Lane Only St",
                "motor_vehicle:conditional": "no @ (Mo-Fr 07:00-19:00)",
                "psv:lanes": "designated|no",
                "taxi:lanes": "yes|no",
            },
        },
        # NOT exempt: taxi=no overrides psv=yes
        {
            "type": "way",
            "id": 5,
            "tags": {
                "name": "No Taxi St",
                "motor_vehicle:conditional": "no @ (Mo-Fr 07:00-19:00)",
                "psv": "yes",
                "taxi": "no",
            },
        },
    ]
    rules, unparsed = parse_way_rules(elements, checked_on="2026-12-29")
    assert unparsed == []
    banned_ways = {w for r in rules for w in r.way_ids}
    assert banned_ways == {4, 5}


def test_taxi_exemption_on_timed_turn_ban():
    elements = [
        {
            "type": "relation",
            "id": 501,
            "tags": {
                "type": "restriction",
                "restriction:conditional": "no_right_turn @ (Mo-Fr 07:00-10:00)",
                "except": "psv;bicycle",
            },
            "members": [
                {"type": "way", "ref": 10, "role": "from"},
                {"type": "node", "ref": 2, "role": "via"},
                {"type": "way", "ref": 20, "role": "to"},
            ],
        },
        {
            "type": "relation",
            "id": 502,
            "tags": {
                "type": "restriction",
                "restriction:conditional": "no_straight_on @ (Mo-Fr 07:00-10:00)",
                "except": "bicycle",
            },
            "members": [
                {"type": "way", "ref": 10, "role": "from"},
                {"type": "node", "ref": 2, "role": "via"},
                {"type": "way", "ref": 20, "role": "to"},
            ],
        },
    ]
    rules, unparsed = parse_turn_rules(elements, checked_on="2026-12-29")
    assert unparsed == []
    assert len(rules) == 1
    assert rules[0].source == "osm:relation/502"


# ---------------------------------------------------------------------------
# Routing: closures, timed variants, turn bans, destination exception
# ---------------------------------------------------------------------------

def test_closure_excluded_from_main_route():
    G = _diamond_graph()
    closure = Rule(
        id="closure:direct",
        kind="closure",
        name="Direct Street",
        way_ids=[20],
        when=None,
        value="no",
        source="temporary_closure",
        checked_on="2026-12-29",
    )
    idx = RuleIndex(G, [closure])
    res = route_with_rules(G, 1, 4, idx)

    assert res["main_nodes"] == [1, 2, 5, 4]
    assert res["closure_changed"] is True
    assert res["variants"] == []
    assert any(a["name"] == "Direct Street" for a in res["affected_by"])
    # Original graph must be untouched (restricted_view, not mutated/copied)
    assert G.has_edge(2, 3)


def test_timed_ban_yields_variant_only_when_main_route_uses_it():
    G = _diamond_graph()
    win = parse_condition("Mo-Fr 08:15-09:15; SH off")

    # Timed ban on way 40 (detour, NOT used by main route 1-2-3-4) -> no variant
    unused_rule = Rule(
        id="way:40",
        kind="timed_way_ban",
        name="Detour North",
        way_ids=[40],
        when=win,
        raw_condition="(Mo-Fr 08:15-09:15; SH off)",
        value="no",
        source="osm:way/40",
        checked_on="2026-12-29",
    )
    res_unused = route_with_rules(G, 1, 4, RuleIndex(G, [unused_rule]))
    assert res_unused["main_nodes"] == [1, 2, 3, 4]
    assert res_unused["affected_by"] == []
    assert res_unused["variants"] == []

    # Timed ban on way 20 (USED by main route 1-2-3-4) -> yields detour variant
    used_rule = Rule(
        id="way:20",
        kind="timed_way_ban",
        name="Direct Street",
        way_ids=[20],
        when=win,
        raw_condition="(Mo-Fr 08:15-09:15; SH off)",
        value="no",
        source="osm:way/20",
        checked_on="2026-12-29",
    )
    res_used = route_with_rules(G, 1, 4, RuleIndex(G, [used_rule]))
    assert res_used["main_nodes"] == [1, 2, 3, 4]
    assert len(res_used["affected_by"]) == 1
    assert len(res_used["variants"]) == 1
    var = res_used["variants"][0]
    assert var["when"] == "Mon-Fri 08:15-09:15"
    assert var["avoids"] == ["Direct Street"]
    assert var["length_m"] == 500.0
    assert "error" not in var


def test_timed_turn_ban_and_no_legal_variant(monkeypatch):
    # The toy streets are only metres long; treat none of them as "near" an end.
    monkeypatch.setattr(road_rules, "ACCESS_RADIUS_M", 0.0)
    G = _diamond_graph()
    turn_rule = Rule(
        id="turn:502",
        kind="timed_turn_ban",
        name="no straight on (Approach Road -> Direct Street)",
        relation={
            "type": "no_straight_on",
            "from_way": 10,
            "via_node": 2,
            "to_way": 20,
        },
        when=parse_condition("Mo-Fr 07:00-10:00"),
        raw_condition="(Mo-Fr 07:00-10:00)",
        value="no_straight_on",
        source="osm:relation/502",
        checked_on="2026-12-29",
    )
    res = route_with_rules(G, 1, 4, RuleIndex(G, [turn_rule]))
    assert res["main_nodes"] == [1, 2, 3, 4]
    assert len(res["variants"]) == 1
    assert res["variants"][0]["length_m"] == 500.0

    # If the detour is ALSO banned in an overlapping window, record no legal variant.
    detour_ban = Rule(
        id="way:40",
        kind="timed_way_ban",
        name="Detour North",
        way_ids=[40],
        when=parse_condition("Mo-Fr 08:00-09:00"),
        raw_condition="(Mo-Fr 08:00-09:00)",
        value="no",
        source="osm:way/40",
        checked_on="2026-12-29",
    )
    res_blocked = route_with_rules(G, 1, 4, RuleIndex(G, [turn_rule, detour_ban]))
    assert len(res_blocked["variants"]) == 1
    assert "error" in res_blocked["variants"][0]


def test_destination_exception():
    G = _diamond_graph()
    dest_rule = Rule(
        id="way:20:dest",
        kind="timed_way_ban",
        name="Direct Street",
        way_ids=[20],
        when=parse_condition("Mo-Fr 07:00-19:00"),
        raw_condition="(Mo-Fr 07:00-19:00)",
        value="destination",
        source="osm:way/20",
        checked_on="2026-12-29",
    )
    idx = RuleIndex(G, [dest_rule])

    # Run 1 -> 4 passes THROUGH way 20 (neither starts nor ends on it) -> variant
    through = route_with_rules(G, 1, 4, idx)
    assert len(through["variants"]) == 1
    assert through["variants"][0]["length_m"] == 500.0

    # Run 2 -> 4 STARTS on way 20 -> destination exception applies, no variant
    starts_on = route_with_rules(G, 2, 4, idx)
    assert starts_on["main_nodes"] == [2, 3, 4]
    assert starts_on["variants"] == []
    assert starts_on["affected_by"] == []

    # Run 1 -> 3 ENDS on way 20 -> destination exception applies, no variant
    ends_on = route_with_rules(G, 1, 3, idx)
    assert ends_on["main_nodes"] == [1, 2, 3]
    assert ends_on["variants"] == []
    assert ends_on["affected_by"] == []


def test_rules_cache_reuse_and_refresh(tmp_path):
    G = _diamond_graph()
    calls = []

    def fake_overpass(query: str) -> dict:
        calls.append(query)
        return {"elements": []}

    cache_file = tmp_path / "rules.json"
    rs1 = load_or_fetch_rules(G, cache_file, fetcher=fake_overpass)
    assert cache_file.exists()
    first_calls = len(calls)
    assert first_calls == 2  # 1 way chunk + 1 turn-restriction query

    # Second call reuses cache without touching Overpass
    rs2 = load_or_fetch_rules(G, cache_file, fetcher=fake_overpass)
    assert len(calls) == first_calls
    assert rs2.checked_on == rs1.checked_on

    # refresh=True re-fetches
    load_or_fetch_rules(G, cache_file, refresh=True, fetcher=fake_overpass)
    assert len(calls) == first_calls * 2


def test_identical_geometry_variants_are_merged():
    G = _diamond_graph()
    am = Rule(
        id="way:20:am",
        kind="timed_way_ban",
        name="Direct Street",
        way_ids=[20],
        when=parse_condition("Mo-Fr 07:00-10:00"),
        raw_condition="(Mo-Fr 07:00-10:00)",
        value="no",
        source="osm:way/20",
        checked_on="2026-12-29",
    )
    pm = Rule(
        id="way:20:pm",
        kind="timed_way_ban",
        name="Direct Street",
        way_ids=[20],
        when=parse_condition("Mo-Fr 16:00-19:00"),
        raw_condition="(Mo-Fr 16:00-19:00)",
        value="no",
        source="osm:way/20",
        checked_on="2026-12-29",
    )
    res = route_with_rules(G, 1, 4, RuleIndex(G, [am, pm]))
    assert len(res["variants"]) == 1
    assert res["variants"][0]["when"] == "Mon-Fri 07:00-10:00, 16:00-19:00"
    assert res["variants"][0]["avoids"] == ["Direct Street"]


# ---------------------------------------------------------------------------
# Extended condition parsing (real OSM edge cases)
# ---------------------------------------------------------------------------

def test_parse_previously_unparsed_conditions():
    elements = [
        {
            "type": "way",
            "id": 201,
            "tags": {
                "name": "Market Street",
                "motor_vehicle:conditional": "no @ (We-Sa 06:00-19:00; Th off)",
            },
        },
        {
            "type": "way",
            "id": 202,
            "tags": {
                "name": "Perrin Road",
                "motor_vehicle:conditional": (
                    "destination@(Mo-Fr 08:15-09:15; Mo-Fr 14:45-15:45; SH off)"
                ),
            },
        },
        {
            "type": "way",
            "id": 203,
            "tags": {
                "name": "Term Lane",
                "motor_vehicle:conditional": (
                    'no @ (Mo-Fr 08:15-09:15 "term times"; Mo-Fr 14:45-15:45 "term times")'
                ),
            },
        },
        {
            "type": "way",
            "id": 204,
            "tags": {
                "name": "Holiday Road",
                "motor_vehicle:conditional": (
                    "no @ (Mo-Fr 08:45-09:30; Mo-Fr 15:00-15:45; SH off; PH off)"
                ),
            },
        },
        {
            "type": "way",
            "id": 205,
            "tags": {
                "name": "Permit Street",
                "motor_vehicle:conditional": "permit @ (Mo-Fr 08:15-0915,14:45-15:30)",
            },
        },
        {
            "type": "way",
            "id": 206,
            "tags": {
                "name": "Unclosed Bracket Way",
                "motor_vehicle:conditional": "no @ (Mo-Fr 08:20-09:10,14:45-15:45",
            },
        },
        {
            "type": "way",
            "id": 207,
            "tags": {
                "name": "Sunset Park Road",
                "motor_vehicle:conditional": (
                    "destination @ (Apr 01-Sep 30: Mo-Fr 15:00-sunset)"
                ),
            },
        },
        {
            "type": "way",
            "id": 208,
            "tags": {
                "name": "Summer Plaza",
                "motor_vehicle:conditional": (
                    "destination @ (Jun 08-Dec 31 10:00-16:00);"
                    "no @ (Fr-Sa 10:00-16:00);"
                    "yes @ (Su,disabled)"
                ),
            },
        },
    ]

    rules, unparsed = parse_way_rules(elements, checked_on="2026-12-29")
    assert unparsed == []

    by_way: dict[int, list[Rule]] = {}
    for r in rules:
        for wid in r.way_ids:
            by_way.setdefault(wid, []).append(r)

    # 201: We-Sa 06:00-19:00; Th off -> Wed, Fri-Sat
    assert len(by_way[201]) == 1
    assert format_windows(by_way[201][0].when) == "Wed, Fri-Sat 06:00-19:00"

    # 202: destination@(Mo-Fr ...) without spaces around '@' and ';' inside parens
    assert len(by_way[202]) == 1
    assert by_way[202][0].value == "destination"
    assert format_windows(by_way[202][0].when) == "Mon-Fri 08:15-09:15, 14:45-15:45"

    # 203: quoted comments dropped
    assert len(by_way[203]) == 1
    assert format_windows(by_way[203][0].when) == "Mon-Fri 08:15-09:15, 14:45-15:45"

    # 204: SH off and PH off ignored
    assert len(by_way[204]) == 1
    assert format_windows(by_way[204][0].when) == "Mon-Fri 08:45-09:30, 15:00-15:45"

    # 205: missing colon (0915 -> 09:15)
    assert len(by_way[205]) == 1
    assert by_way[205][0].value == "permit"
    assert format_windows(by_way[205][0].when) == "Mon-Fri 08:15-09:15, 14:45-15:30"

    # 206: missing closing bracket
    assert len(by_way[206]) == 1
    assert format_windows(by_way[206][0].when) == "Mon-Fri 08:20-09:10, 14:45-15:45"

    # 207: seasonal + sunset end -> end of day (24:00), marked seasonal
    assert len(by_way[207]) == 1
    r207 = by_way[207][0]
    assert r207.value == "destination"
    assert r207.seasonal is True
    assert r207.when == [(d, 900, 1440) for d in range(5)]
    assert format_windows(r207.when, seasonal=r207.seasonal) == "Mon-Fri 15:00-24:00 (seasonal)"

    # 208: multi-clause with seasonal destination + Fr-Sa no + yes@(Su,disabled)
    assert len(by_way[208]) == 2
    r208_dest = [r for r in by_way[208] if r.value == "destination"][0]
    r208_no = [r for r in by_way[208] if r.value == "no"][0]
    assert r208_dest.seasonal is True
    assert format_windows(r208_dest.when, seasonal=r208_dest.seasonal) == (
        "Mon-Sun 10:00-16:00 (seasonal)"
    )
    assert r208_no.seasonal is False
    assert format_windows(r208_no.when, seasonal=r208_no.seasonal) == "Fri-Sat 10:00-16:00"


def test_split_semicolon_inside_parens_and_sunset_start_bound():
    clauses = split_conditional_clauses(
        "destination@(Mo-Fr 08:15-09:15; 14:45-15:45); no @ (Sa 10:00-12:00)"
    )
    assert clauses == [
        ("destination", "(Mo-Fr 08:15-09:15; 14:45-15:45)"),
        ("no", "(Sa 10:00-12:00)"),
    ]
    assert format_windows(parse_condition(clauses[0][1])) == "Mon-Fri 08:15-09:15, 14:45-15:45"

    # sunset as a start bound is 16:00 (start-safe); as an end bound is 24:00
    w_start, s_start = parse_condition_details("Mo-Fr sunset-22:00")
    assert s_start is False
    assert w_start == [(d, 960, 1320) for d in range(5)]
    assert format_windows(w_start) == "Mon-Fri 16:00-22:00"

    # Seasonal rule propagates "seasonal" into variant and affected_by text
    G = _diamond_graph()
    wins, is_seasonal = parse_condition_details("Apr 01-Sep 30: Mo-Fr 15:00-sunset")
    assert is_seasonal is True
    rule = Rule(
        id="way:20:seasonal",
        kind="timed_way_ban",
        name="Direct Street",
        way_ids=[20],
        when=wins,
        raw_condition="(Apr 01-Sep 30: Mo-Fr 15:00-sunset)",
        value="destination",
        source="osm:way/20",
        checked_on="2026-12-29",
        seasonal=is_seasonal,
    )
    res = route_with_rules(G, 1, 4, RuleIndex(G, [rule]))
    assert "seasonal" in res["affected_by"][0]["when"]
    assert res["variants"][0]["when"] == "Mon-Fri 15:00-24:00 (seasonal)"


def test_dated_oneoff_expired_ignored_active_kept_unparsed():
    el = [
        {
            "type": "way",
            "id": 301,
            "tags": {
                "name": "Festival Road",
                "motor_vehicle:conditional": "no @ (2026 Sep 4 19:00-2026 Sep 6 14:00)",
            },
        }
    ]
    assert dated_oneoff_end_date("(2026 Sep 4 19:00-2026 Sep 6 14:00)").isoformat() == "2026-09-06"

    # Ended before checked_on -> ignored silently
    rules_past, unparsed_past = parse_way_rules(el, checked_on="2026-12-29")
    assert rules_past == []
    assert unparsed_past == []

    # Still active / ending on checked_on -> kept in unparsed
    rules_on, unparsed_on = parse_way_rules(el, checked_on="2026-09-06")
    assert rules_on == []
    assert len(unparsed_on) == 1
    assert unparsed_on[0]["source"] == "osm:way/301"

    # In the future -> kept in unparsed
    rules_fut, unparsed_fut = parse_way_rules(el, checked_on="2026-09-01")
    assert rules_fut == []
    assert len(unparsed_fut) == 1


# ---------------------------------------------------------------------------
# Moving endpoints off always-closed ways
# ---------------------------------------------------------------------------

def test_endpoint_moved_off_always_closed_way():
    G = _diamond_graph()
    # Add node 6 connected ONLY via closed Albert Bridge (way 99) to node 1.
    G.add_node(6, x=-0.1005, y=51.500)
    G.add_edge(6, 1, osmid=99, name="Albert Bridge", length=50.0, highway="primary")
    G.add_edge(1, 6, osmid=99, name="Albert Bridge", length=50.0, highway="primary")

    closure = Rule(
        id="closure:albert_bridge",
        kind="closure",
        name="Albert Bridge",
        way_ids=[99],
        when=None,
        value="no",
        source="temporary_closure",
        checked_on="2026-12-29",
    )
    idx = RuleIndex(G, [closure])

    # Start on closed node 6 -> moved to nearest open node (1)
    res_start = route_with_rules(G, 6, 4, idx)
    assert "error" not in res_start
    assert res_start["main_nodes"] == [1, 2, 3, 4]
    assert res_start["endpoint_moved"] == "start moved off Albert Bridge"
    assert res_start["closure_changed"] is True
    assert any(a["name"] == "Albert Bridge" for a in res_start["affected_by"])

    # End on closed node 6 -> moved to nearest open node (1)
    res_end = route_with_rules(G, 4, 6, idx)
    assert "error" not in res_end
    assert res_end["main_nodes"] == [4, 3, 2, 1]
    assert res_end["endpoint_moved"] == "end moved off Albert Bridge"
    assert res_end["closure_changed"] is True

    # Node 1 has both the closed edge (99) and an open edge (10) -> NOT moved
    res_junction = route_with_rules(G, 1, 4, idx)
    assert "endpoint_moved" not in res_junction
    assert res_junction["main_nodes"] == [1, 2, 3, 4]


# ---------------------------------------------------------------------------
# Access-only variants when start or end is on a restricted road
# ---------------------------------------------------------------------------

def test_access_only_variant_when_start_or_end_on_restricted_road(monkeypatch):
    # The toy streets are only metres long; treat none of them as "near" an end.
    monkeypatch.setattr(road_rules, "ACCESS_RADIUS_M", 0.0)
    G = _diamond_graph()
    win = parse_condition("Mo-Fr 08:15-09:15")

    # Start node 1 only has edges on way 10 ("Approach Road")
    start_ban = Rule(
        id="way:10",
        kind="timed_way_ban",
        name="Approach Road",
        way_ids=[10],
        when=win,
        raw_condition="(Mo-Fr 08:15-09:15)",
        value="no",
        source="osm:way/10",
        checked_on="2026-12-29",
    )
    res_start = route_with_rules(G, 1, 4, RuleIndex(G, [start_ban]))
    assert res_start["main_nodes"] == [1, 2, 3, 4]
    assert len(res_start["variants"]) == 1
    v_start = res_start["variants"][0]
    assert "error" not in v_start
    assert v_start["access_only"] is True
    assert v_start["when"] == "Mon-Fri 08:15-09:15"
    assert v_start["length_m"] == 300.0

    # End node 1 (run 4 -> 1) only has edges on way 10
    res_end = route_with_rules(G, 4, 1, RuleIndex(G, [start_ban]))
    assert len(res_end["variants"]) == 1
    v_end = res_end["variants"][0]
    assert "error" not in v_end
    assert v_end["access_only"] is True
    assert v_end["length_m"] == 300.0

    # If the start road is restricted AND a mid-route road is also banned
    # in the same window, the access-only variant still avoids the mid-route road.
    mid_ban = Rule(
        id="way:20",
        kind="timed_way_ban",
        name="Direct Street",
        way_ids=[20],
        when=win,
        raw_condition="(Mo-Fr 08:15-09:15)",
        value="no",
        source="osm:way/20",
        checked_on="2026-12-29",
    )
    res_both = route_with_rules(G, 1, 4, RuleIndex(G, [start_ban, mid_ban]))
    assert len(res_both["variants"]) == 1
    v_both = res_both["variants"][0]
    assert "error" not in v_both
    assert v_both["access_only"] is True
    assert v_both["length_m"] == 500.0  # uses way 10 for access, detours via 2-5-4

    # If ALL paths past node 2 are also blocked (ways 20 and 40), it is NOT
    # only blocked by the endpoint road -> still fails with error.
    detour_ban = Rule(
        id="way:40",
        kind="timed_way_ban",
        name="Detour North",
        way_ids=[40],
        when=win,
        raw_condition="(Mo-Fr 08:15-09:15)",
        value="no",
        source="osm:way/40",
        checked_on="2026-12-29",
    )
    res_impossible = route_with_rules(
        G, 1, 4, RuleIndex(G, [start_ban, mid_ban, detour_ban])
    )
    assert len(res_impossible["variants"]) == 1
    assert "error" in res_impossible["variants"][0]
    assert "access_only" not in res_impossible["variants"][0]


def test_access_only_leaves_multi_edge_restricted_road_early():
    # Way 10 spans 1-2-3-4; an open detour exists from 2 via 5 to 4.
    # Run 1 -> 4 must use 1-2 for access, then exit onto the open detour 2-5-4.
    G = nx.MultiDiGraph()
    coords = {
        1: (-0.100, 51.500),
        2: (-0.099, 51.500),
        3: (-0.098, 51.500),
        4: (-0.097, 51.500),
        5: (-0.098, 51.501),
    }
    for n, (x, y) in coords.items():
        G.add_node(n, x=x, y=y)
    for u, v, wid, name, length in [
        (1, 2, 10, "School Street", 100.0),
        (2, 3, 10, "School Street", 100.0),
        (3, 4, 30, "Exit Road", 100.0),
        (2, 5, 40, "Open Side Street", 150.0),
        (5, 4, 50, "Open Return", 150.0),
    ]:
        G.add_edge(u, v, osmid=wid, name=name, length=length, highway="residential")
        G.add_edge(v, u, osmid=wid, name=name, length=length, highway="residential")

    ban = Rule(
        id="way:10",
        kind="timed_way_ban",
        name="School Street",
        way_ids=[10],
        when=parse_condition("Mo-Fr 08:15-09:15"),
        raw_condition="(Mo-Fr 08:15-09:15)",
        value="no",
        source="osm:way/10",
        checked_on="2026-12-29",
    )
    res = route_with_rules(G, 1, 4, RuleIndex(G, [ban]))
    assert res["main_nodes"] == [1, 2, 3, 4]
    assert len(res["variants"]) == 1
    v = res["variants"][0]
    assert "error" not in v
    assert v["access_only"] is True
    assert v["length_m"] == 400.0  # 1->2 (100m access) + 2->5 (150m) + 5->4 (150m)

