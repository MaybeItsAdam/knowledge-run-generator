"""Road-data checks for one shipped route, and the status they earn.

``machine_checked`` means the route passed every check below against today's
road data. It does not mean a person has confirmed it is the run: only a
human edit may mark a run ``human_verified``.
"""

from __future__ import annotations

from knowledge_run_generator.aliases import normalise
from knowledge_run_generator.validator import check_turn_legality

MACHINE_CHECKED = "machine_checked"
NEEDS_REVIEW = "needs_review"

#: A road rejoined after driving this far elsewhere is a loop worth a look.
DOUBLE_BACK_M = 1000.0
#: Longest acceptable route relative to the shortest legal one.
DETOUR_RATIO = 1.5


def _edge(G, u, v):
    data = G.get_edge_data(u, v) or {}
    return min(data.values(), key=lambda d: d.get("length", 0.0), default=None)


def _names(edge):
    name = edge.get("name", [])
    return [normalise(n) for n in ([name] if isinstance(name, str) else name)]


def double_backs(G, nodes, road_list=()) -> list:
    """Roads left and rejoined more than :data:`DOUBLE_BACK_M` later.

    A road the road list itself names twice is prescribed, not a loop.
    """
    listed = [normalise(r) for r in road_list]
    repeats = {r for i, r in enumerate(listed)
               if r in listed[:i] and listed[i - 1] != r}
    last_seen, travelled, found = {}, 0.0, []
    for u, v in zip(nodes, nodes[1:]):
        edge = _edge(G, u, v)
        if edge is None:
            continue
        for name in _names(edge):
            if (name in last_seen and travelled - last_seen[name] > DOUBLE_BACK_M
                    and name not in repeats and name not in found):
                found.append(name)
        travelled += edge.get("length", 0.0)
        for name in _names(edge):
            last_seen[name] = travelled
    return found


def check_route(G, nodes, *, road_list=(), prohibited_turns=None, exempted_turns=None,
                taxi_rules=None, shortest_m=None) -> list:
    """Plain-English problems with one direction of a route; empty when clean."""
    if not nodes or len(nodes) < 2:
        return ["no route"]
    problems = []
    broken = sum(1 for u, v in zip(nodes, nodes[1:]) if not G.has_edge(u, v))
    if broken:
        problems.append(f"{broken} step(s) not connected, or against a one-way")
    legal, turns = check_turn_legality(
        nodes, prohibited_turns or set(), exempted_turns=exempted_turns)
    if not legal:
        problems.append(f"{len(turns)} banned turn(s)")
    for violation in (taxi_rules.check_route(G, nodes) if taxi_rules else []):
        problems.append(f"not open to taxis: {violation.get('name')}")
    loops = double_backs(G, nodes, road_list)
    if loops:
        problems.append("doubles back onto " + ", ".join(loops[:3]))
    if shortest_m:
        length = sum((_edge(G, u, v) or {}).get("length", 0.0)
                     for u, v in zip(nodes, nodes[1:]))
        if length > shortest_m * DETOUR_RATIO:
            problems.append(f"{length / shortest_m:.1f}x the shortest legal route")
    return problems


def verdict(forward: list, reverse: list, *, follows_road_list: bool) -> dict:
    """The ``verification`` record written on a run."""
    problems = [f"AB: {p}" for p in forward] + [f"BA: {p}" for p in reverse]
    if not follows_road_list:
        problems.insert(0, "AB: does not drive its road list in order")
    return {"status": NEEDS_REVIEW if problems else MACHINE_CHECKED,
            "problems": problems}
