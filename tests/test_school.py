"""Run-sheet parsing, road-list overlay and route checks (synthetic data)."""

import json

import networkx as nx

from knowledge_run_generator import school
from knowledge_run_generator.verify import NEEDS_REVIEW, check_route, double_backs, verdict

SHEET = """
                        Putting you in the right direction

001a             Alpha Station to Beta
                 Square

                 Alpha Station

L on L           First Road
Comply           Roundabout
B/L              Second Street Slip 1                 1 Some Point, Elsewhere
R                *Third Lane (east side)

                 Beta Square Facing

001b             Beta Square to Gamma

F                Link Road
"""


def test_parses_the_blue_book_half_with_wrapped_title():
    sheet = school.parse_sheet_text(SHEET, ("ALPHA STATION N1", "BETA SQUARE N1"))
    assert [row["road"] for row in sheet["lines"]] == [
        "FIRST ROAD", "ROUNDABOUT", "SECOND STREET", "THIRD LANE"]
    assert sheet["endpoints_differ"] is False


def test_rejects_a_sheet_for_another_run():
    assert school.parse_sheet_text(SHEET, ("OMEGA WHARF E1", "DELTA MEWS W1")) == {}


def test_llm_list_replaces_the_export_and_is_labelled(tmp_path, monkeypatch):
    monkeypatch.delenv("KRG_SCHOOL_DIR", raising=False)
    path = tmp_path / "llm.json"
    path.write_text(json.dumps({"2": ["new road"]}))
    lines = {1: ["A"], 2: ["B"]}
    assert school.apply_road_lists(lines, llm_file=path) == {1: "generator", 2: "llm"}
    assert lines == {1: ["A"], 2: ["NEW ROAD"]}


def _graph(names, length=600.0):
    G = nx.MultiDiGraph()
    for i, name in enumerate(names):
        G.add_edge(i, i + 1, name=name, length=length)
    return G


def test_flags_wrong_way_and_double_back():
    G = _graph(["High Road", "Side Street", "Other Street", "High Road"])
    assert len(double_backs(G, [0, 1, 2, 3, 4])) == 1
    assert double_backs(G, [0, 1, 2, 3, 4], ["High Road", "Side Street", "High Road"]) == []
    assert any("one-way" in p for p in check_route(G, [1, 0]))


def test_clean_route_is_machine_checked_only():
    assert verdict([], [], follows_road_list=True)["status"] == "machine_checked"
    assert verdict([], [], follows_road_list=False)["status"] == NEEDS_REVIEW
