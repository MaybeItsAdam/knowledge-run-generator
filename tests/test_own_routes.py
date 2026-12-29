"""Our own runs: consumer schema, wording and the gate that lets them ship."""

import copy

import networkx as nx
import pytest

from knowledge_run_generator import own_routes, road_rules
from knowledge_run_generator.own_routes import (
    build_run, describe_avoids, describe_when, validate_own)
from knowledge_run_generator.road_rules import Rule, RuleIndex

CHECKED = "2026-12-29"


class _Rules:
    def check_route(self, G, nodes):
        return []


def _graph():
    """1 -High- 2 -Short- 3 -Low- 4, with a longer way round through 5."""
    G = nx.MultiDiGraph()
    coords = {1: (-0.1000, 51.5000), 2: (-0.0950, 51.5000), 3: (-0.0900, 51.5000),
              4: (-0.0850, 51.5000), 5: (-0.0925, 51.5010)}
    for n, (x, y) in coords.items():
        G.add_node(n, x=x, y=y)
    for u, v, way, name, length in [
        (1, 2, 10, "High Street", 350.0), (2, 3, 20, "Short Street", 350.0),
        (3, 4, 30, "Low Street", 350.0), (2, 5, 40, "Back Lane", 220.0),
        (5, 3, 40, "Back Lane", 220.0),
    ]:
        G.add_edge(u, v, osmid=way, name=name, length=length)
        G.add_edge(v, u, osmid=way, name=name, length=length)
    return G


def _ban(way, name, *, when=((0, 420, 1140),), raw="(Mo 07:00-19:00)", kind="timed_way_ban"):
    return Rule(id=f"way:{way}", kind=kind, name=name, way_ids=[way],
                when=[tuple(w) for w in when] if when else None, raw_condition=raw,
                value="no", source="osm:way", checked_on=CHECKED)


BASE = {"id": 1, "title": "A N1 to B N1",
        "start": {"name": "A N1", "coordinates": [-0.1000, 51.5000]},
        "end": {"name": "B N1", "coordinates": [-0.0850, 51.5000]},
        "route": {"nodes": [1, 2, 3, 4]},
        "road_list": {"source": "school", "roads": ["SECRET ROAD"]}}


def _build(*rules):
    G = _graph()
    return build_run(G, copy.deepcopy(BASE), RuleIndex(G, list(rules)), set(), _Rules(), CHECKED)


def test_plain_run_has_the_consumer_schema_and_no_road_list():
    run, qa = _build()
    assert qa["passed"], qa
    assert run["route_source"] == "own" and run["rules_checked_on"] == CHECKED
    assert [s["instruction"] for s in run["route"]["steps"]] == [
        "Leave Origin on High Street", "Forward Short Street", "Forward Low Street",
        "Arrive Destination"]
    assert run["routeReverse"]["nodes"] == [4, 3, 2, 1]
    assert run["route"]["variants"] == [] and run["route_notice"] is None
    assert "road_list" not in run and "SECRET" not in str(run)


def test_timed_closure_gives_a_detour_in_both_directions():
    run, qa = _build(_ban(20, "Short Street"))
    assert qa["passed"], qa
    for side in ("route", "routeReverse"):
        [v] = run[side]["variants"]
        assert (v["kind"], v["when"]) == ("detour", "Mon 07:00-19:00")
        assert v["note"] == "Short Street is closed to cabs."
        assert "Back Lane" in [s["name"] for s in v["route"]["steps"]]
        assert v["route"]["steps"][-1]["name"] == "Destination"
        assert v["route"]["distance"] > run[side]["distance"]


def test_restricted_endpoint_road_is_access_only_with_no_second_line():
    run, _ = _build(_ban(10, "High Street"))
    [v] = run["route"]["variants"]
    assert v["kind"] == "access" and v["route"] is None
    assert v["note"] == ("High Street is closed to cabs, but it is the only way to "
                         "where this run starts or ends.")


def test_boxed_in_start_uses_the_only_street_and_still_avoids_the_rest(monkeypatch):
    # Start shut in by High Street; Short Street, further on, is shut as well.
    G = _graph()
    # The restricted way is one street on from the start's own road.
    G.add_node(6, x=-0.1005, y=51.5000)
    for u, v in ((6, 1), (1, 6)):
        G.add_edge(u, v, osmid=50, name="Yard", length=35.0)
    base = {**copy.deepcopy(BASE), "route": {"nodes": [6, 1, 2, 3, 4]}}
    base["start"]["coordinates"] = [-0.1005, 51.5000]
    rules = [_ban(10, "High Street"), _ban(20, "Short Street")]
    monkeypatch.setattr(road_rules, "ACCESS_RADIUS_M", 385.0)
    run, _ = build_run(G, base, RuleIndex(G, rules), set(), _Rules(), CHECKED)
    [v] = run["route"]["variants"]
    assert v["kind"] == "access"
    assert v["note"] == (
        "Short Street is closed to cabs. High Street is closed to cabs, but it is the "
        "only way to where this run starts or ends.")
    assert "Back Lane" in [s["name"] for s in v["route"]["steps"]]


def test_no_way_through_is_said_plainly():
    run, _ = _build(_ban(20, "Short Street"), _ban(40, "Back Lane"))
    [v] = run["route"]["variants"]
    assert v["kind"] == "none" and v["route"] is None
    assert v["note"].endswith("There is no legal way through at these times.")


def test_road_closed_for_now_moves_the_route_and_leaves_a_notice():
    run, qa = _build(_ban(20, "Short Street", when=None, raw="", kind="closure"))
    assert qa["passed"], qa
    assert 5 in run["route"]["nodes"]
    assert run["route_notice"] == "Short Street is closed, so this run goes another way."


@pytest.mark.parametrize("when, term, expected", [
    ("Mon-Sun 07:00-19:00", False, "Every day 07:00-19:00"),
    ("Mon-Fri 08:15-09:15", True, "Mon-Fri 08:15-09:15 (school term)"),
    ("Mon-Fri 08:15-09:15 (seasonal)", False, "Mon-Fri 08:15-09:15 (part of the year)"),
])
def test_times_read_naturally(when, term, expected):
    assert describe_when(when, term_time=term) == expected


def test_reasons_read_naturally_and_never_show_raw_ids():
    assert describe_avoids(["A Street", "way/12", "B Street"]) == "A Street and B Street are closed to cabs."
    assert describe_avoids(["way/12"]) == "A road on the usual route is closed to cabs."
    assert describe_avoids(["no right turn (Portland Place -> Devonshire Street)"]) == (
        "No right turn from Portland Place into Devonshire Street.")


def test_gate_refuses_partial_foreign_failed_and_listed_runs():
    run, qa = _build()
    good = {"1": qa}
    assert validate_own([run], good, expected=1) == []
    assert "missing" in validate_own([run], good, expected=2)[0]
    assert "not our own" in validate_own([{**run, "route_source": "blue_book"}], good, 1)[0]
    assert "road list" in validate_own([{**run, "road_list": {}}], good, 1)[0]
    assert "failing QA" in validate_own([run], {"1": {**qa, "passed": False}}, 1)[0]
    assert "check date" in validate_own([{**run, "rules_checked_on": None}], good, 1)[0]
    assert "raw id" in validate_own([{**run, "route_notice": "way/12 is closed"}], good, 1)[0]


def test_subset_build_keeps_the_other_runs(tmp_path, monkeypatch):
    G = _graph()
    monkeypatch.setattr(own_routes, "load_graph", lambda **_: G)
    monkeypatch.setattr(own_routes, "load_turn_restrictions", lambda *_a, **_k: set())
    monkeypatch.setattr(own_routes, "load_taxi_rules", _Rules)
    from knowledge_run_generator.road_rules import RuleSet
    monkeypatch.setattr(own_routes, "load_or_fetch_rules",
                        lambda *_a, **_k: RuleSet(checked_on=CHECKED, rules=[], unparsed=[]))
    import json
    base = tmp_path / "base.json"
    base.write_text(json.dumps([BASE, {**BASE, "id": 2}]))
    args = (base, tmp_path / "own.json", tmp_path / "qa.json", tmp_path / "rules.json")
    runs, _ = own_routes.build_own_runs(*args, echo=lambda _: None)
    assert [r["id"] for r in runs] == [1, 2]
    runs, qa = own_routes.build_own_runs(*args, select_ids={2}, echo=lambda _: None)
    assert [r["id"] for r in runs] == [1, 2]
    assert qa["_provenance"]["rules_checked_on"] == CHECKED


def test_streets_shut_on_different_days_are_not_reported_as_shut_together():
    G = _graph()
    weekday, sunday = ((0, 420, 1140),), ((6, 420, 1140),)
    rules = [_ban(20, "Short Street", when=weekday),
             _ban(10, "High Street", when=weekday + sunday)]
    split = road_rules.split_by_active_rules(rules)
    assert sorted(split) == [([(0, 420, 1140)], False), ([(6, 420, 1140)], False)]
    run, _ = build_run(G, copy.deepcopy(BASE), RuleIndex(G, rules), set(), _Rules(), CHECKED)
    by_day = {v["when"]: v["note"] for v in run["route"]["variants"]}
    assert "Short Street" in by_day["Mon 07:00-19:00"]
    assert "Short Street" not in by_day["Sun 07:00-19:00"]
