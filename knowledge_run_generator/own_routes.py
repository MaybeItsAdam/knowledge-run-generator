"""Our own runs: the shortest legal taxi route for each of the 320 pairs.

The run list (numbers, names, order) is TfL Annex B's. The route is ours: it
is worked out from OpenStreetMap alone and never reads a road list, so the
output carries none. Both directions are routed on their own.

A road that is only shut at certain times gets one extra route, a *variant*,
saying when it applies, which roads it avoids and how to go instead. The rules
behind it (``road_rules``) are data with a source and the date they were
checked.

Input is the ``runPoints.json`` of ``krg generate runs``, used only for where
each run starts and ends. Output is the same schema, so a consumer reads it
the same way, plus ``route.variants`` and ``rules_checked_on``.

App-facing strings here must not contain em dashes.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from .blue_book_demo.run_pipeline import _estimate_duration
from .cache import cache_dir
from .caller import generate_call
from .road_rules import RuleIndex, load_or_fetch_rules, route_with_rules
from .router import _route_length, load_graph, load_taxi_rules, nodes_to_coords_geometry
from .validator import (
    BLUE_BOOK_RADIUS_ALLOWANCE_M,
    check_route_sanity,
    check_run_shape,
    check_turn_legality,
    load_turn_restrictions,
)
from .verify import double_backs

OWN = "own"
QA_SCHEMA_VERSION = 1

# Runs whose shortest legal route leaves the six-mile radius by more than the
# standard tolerance: the Blue Book ones, plus those only ours takes out there.
RADIUS_ALLOWANCE_M = {
    **BLUE_BOOK_RADIUS_ALLOWANCE_M,
    45: 1000.0,  # 660 m (AB) outside, round Crystal Palace from Crown Dale SE19
}

_TURN_BAN = re.compile(r"^(no .+ turn|no u turn|no straight on) \((.+) -> (.+)\)$", re.I)
_WAY_ID = re.compile(r"^(way|relation)/\d+$|\(relation/\d+\)$")


# ---------------------------------------------------------------------------
# Plain English
# ---------------------------------------------------------------------------

def _join(names: list[str]) -> str:
    if len(names) < 2:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def describe_when(when: str, *, term_time: bool = False) -> str:
    """``Mon-Sun 07:00-19:00`` as a person would say it."""
    text = when.replace("Mon-Sun ", "Every day ").replace(" (seasonal)", "")
    if term_time:
        text += " (school term)"
    elif "(seasonal)" in when:
        text += " (part of the year)"
    return text


def describe_avoids(avoids: list[str]) -> str:
    """One or two sentences naming what can't be used at those times."""
    roads, turns = [], []
    for name in avoids:
        turn = _TURN_BAN.match(name)
        if turn:
            turns.append(f"{turn[1].capitalize()} from {turn[2]} into {turn[3]}.")
        elif not _WAY_ID.search(name):
            roads.append(name)
        # An unnamed way has nothing to call it by; it is mentioned only when
        # nothing else explains the change.
    if not roads and not turns:
        return "A road on the usual route is closed to cabs."
    out = []
    if roads:
        out.append(f"{_join(roads)} {'is' if len(roads) == 1 else 'are'} closed to cabs.")
    return " ".join(out + turns)


def describe_access(via: list[str]) -> str:
    roads = [n for n in via if not _WAY_ID.search(n)]
    if not roads:
        return ("A road that is closed to cabs at these times is the only way to "
                "where this run starts or ends.")
    one = len(roads) == 1
    return (f"{_join(roads)} {'is' if one else 'are'} closed to cabs, but "
            f"{'it is' if one else 'they are'} the only way to where this run "
            "starts or ends.")


def _is_term_time(avoids: list[str], affected_by: list[dict]) -> bool:
    raws = [a.get("raw_condition") or "" for a in affected_by if a["name"] in avoids]
    return bool(raws) and all("SH off" in raw for raw in raws)


def variant_record(v: dict, affected_by: list[dict], main_nodes: list[int]) -> dict:
    """The consumer's view of one ``route_with_rules`` variant.

    ``kind`` says what the reader should do:

    * ``detour``: go this way instead.
    * ``access``: the run starts or ends on the restricted road. The route
      uses it for access only.
    * ``none``: there is no legal way at these times.
    """
    when = describe_when(v["when"], term_time=_is_term_time(v["avoids"], affected_by))
    via = [] if "error" in v else v.get("access_via", [])
    # Streets the route still has to use are explained apart from the ones it
    # goes round.
    avoided = [n for n in v["avoids"] if n not in via]
    note = describe_avoids(avoided) if avoided or not via else ""
    if "error" in v:
        return {"kind": "none", "when": when, "avoids": v["avoids"],
                "note": f"{note} There is no legal way through at these times.",
                "route": None}
    kind = "access" if v.get("access_only") else "detour"
    if kind == "access":
        note = f"{note} {describe_access(via)}".strip()
    same = v["nodes"] == list(main_nodes)
    return {
        "kind": kind, "when": when, "avoids": v["avoids"], "note": note,
        # An access variant that drives the usual route has nothing new to show.
        "route": None if same else {
            "geometry": v["geometry"],
            "duration": _estimate_duration(v["length_m"]),
            "distance": v["length_m"],
            "steps": v["steps"],
            "nodes": v["nodes"],
        },
    }


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------

def _route_direction(G, origin, dest, rule_index, prohibited_turns, taxi_rules,
                     radius_allowance_m=0.0):
    """Route one direction. Returns ``(route, qa, result)``."""
    res = route_with_rules(
        G, origin, dest, rule_index,
        prohibited_turns=prohibited_turns, taxi_rules=taxi_rules,
        steps_fn=generate_call,
    )
    if "error" in res:
        return None, {"legal": False, "taxi_legal": False, "sane": False,
                      "problems": [res["error"]]}, res
    G_main, nodes = res["G_main"], [int(n) for n in res["main_nodes"]]
    length = round(_route_length(G_main, nodes), 1)
    connected = all(G_main.has_edge(u, v) for u, v in zip(nodes, nodes[1:]))
    turns_ok, _ = check_turn_legality(nodes, res["main_turns"])
    violations = taxi_rules.check_route(G_main, nodes)
    # Shortest by construction, so only the straight line and the radius can fail.
    sane, metrics, reasons = check_route_sanity(
        G_main, nodes, nodes[0], nodes[-1], radius_allowance_m=radius_allowance_m)
    variants = [variant_record(v, res["affected_by"], nodes) for v in res["variants"]]
    route = {
        "geometry": {"type": "LineString",
                     "coordinates": nodes_to_coords_geometry(G_main, nodes)},
        "duration": _estimate_duration(length),
        "distance": length,
        "steps": generate_call(G_main, nodes),
        "nodes": nodes,
        "variants": variants,
    }
    qa = {
        "legal": connected and turns_ok,
        "taxi_legal": not violations,
        "taxi_violations": violations,
        "sane": sane,
        "sanity_reasons": reasons,
        "straight_ratio": metrics.get("straight_ratio"),
        "distance_m": length,
        # A road left and rejoined over 1 km later. The route is still the
        # shortest legal one, so this asks for a look and does not fail it.
        "double_backs": double_backs(G_main, nodes),
        "variants": [v["kind"] for v in variants],
        "variant_problems": [p for v in res["variants"] if "error" not in v
                             for p in v["problems"] if not p.startswith("doubles back")],
        "problems": [],
    }
    return route, qa, res


def _closure_notice(results: list[dict]) -> str | None:
    """Say so when a road closed at all times has moved the route."""
    names = []
    moved = False
    for res in results:
        if not res.get("closure_changed"):
            continue
        moved = moved or bool(res.get("endpoint_moved"))
        for a in res["affected_by"]:
            if a["when"] == "Always" and a["name"] not in names:
                names.append(a["name"])
    if not names:
        return None
    text = f"{_join(names)} {'is' if len(names) == 1 else 'are'} closed, "
    return text + ("so this run uses the nearest open road." if moved
                   else "so this run goes another way.")


def build_run(G, base: dict, rule_index, prohibited_turns, taxi_rules,
              checked_on: str) -> tuple[dict, dict]:
    """One run in the consumer schema, and its QA record."""
    run_id = int(base["id"])
    origin, dest = int(base["route"]["nodes"][0]), int(base["route"]["nodes"][-1])
    allowance = RADIUS_ALLOWANCE_M.get(run_id, 0.0)
    fwd, fwd_qa, fwd_res = _route_direction(
        G, origin, dest, rule_index, prohibited_turns, taxi_rules, allowance)
    rev, rev_qa, rev_res = _route_direction(
        G, dest, origin, rule_index, prohibited_turns, taxi_rules, allowance)

    run = {
        "id": run_id,
        "title": base["title"],
        "route_source": OWN,
        "route_source_reason": None,
        "route_notice": _closure_notice([fwd_res, rev_res]),
        "rules_checked_on": checked_on,
        "waypoints": [],
        "start": dict(base["start"]),
        "end": dict(base["end"]),
        "route": fwd,
        "routeReverse": rev,
    }
    # An endpoint on a closed road moves to the nearest open one; the point
    # moves with it, so the line still starts where the run says it does.
    if fwd:
        if "start moved" in (fwd_res.get("endpoint_moved") or ""):
            run["start"]["coordinates"] = list(fwd["geometry"]["coordinates"][0])
        if "end moved" in (fwd_res.get("endpoint_moved") or ""):
            run["end"]["coordinates"] = list(fwd["geometry"]["coordinates"][-1])

    shape = check_run_shape(run)
    sides = {"AB": fwd_qa, "BA": rev_qa}
    problems = [f"{d}: {p}" for d, q in sides.items()
                for p in q["problems"] + q.get("sanity_reasons", [])
                + q.get("variant_problems", [])]
    qa = {
        "status": "failed" if shape else "ok",
        "shape_problems": shape,
        "passed": bool(not shape and all(
            q["legal"] and q["taxi_legal"] and q["sane"] and not q.get("variant_problems")
            for q in sides.values())),
        "route_source": OWN,
        "route_source_reason": None,
        "route_notice": run["route_notice"],
        "legal": fwd_qa["legal"],
        "rev_legal": rev_qa["legal"],
        "taxi_legal": fwd_qa["taxi_legal"] and rev_qa["taxi_legal"],
        "sane": fwd_qa["sane"] and rev_qa["sane"],
        "problems": problems,
        "endpoint_moved": fwd_res.get("endpoint_moved"),
        "directions": sides,
    }
    return run, qa


def build_own_runs(base_path, out_path, qa_path, rules_path, *, select_ids=None,
                   refresh_rules=False, echo=print) -> tuple[list, dict]:
    """Route every run in ``base_path`` and write runs plus QA.

    With ``select_ids`` only those runs are rebuilt and the rest of an existing
    output is kept.
    """
    base = json.loads(Path(base_path).read_text(encoding="utf-8"))
    out_path, qa_path = Path(out_path), Path(qa_path)
    done, qa = {}, {}
    if select_ids is not None:
        base = [r for r in base if int(r["id"]) in select_ids]
        if out_path.exists() and qa_path.exists():
            done = {r["id"]: r for r in json.loads(out_path.read_text(encoding="utf-8"))}
            qa = json.loads(qa_path.read_text(encoding="utf-8"))

    G = load_graph(network_type="taxi")
    prohibited = load_turn_restrictions(G, cache_dir=str(cache_dir()))
    taxi_rules = load_taxi_rules()
    if taxi_rules is None:
        raise RuntimeError("The taxi graph's rules sidecar is missing; delete the "
                           "cached london_taxi_v*.graphml and rebuild.")
    ruleset = load_or_fetch_rules(G, rules_path, refresh=refresh_rules)
    index = RuleIndex(G, ruleset.rules)

    for n, run_in in enumerate(base, 1):
        run, record = build_run(G, run_in, index, prohibited, taxi_rules,
                                ruleset.checked_on)
        done[run["id"]] = run
        qa[str(run["id"])] = record
        if not record["passed"]:
            echo(f"  run {run['id']}: {record['shape_problems'] or record['problems']}")
        if n % 40 == 0:
            echo(f"  {n}/{len(base)} runs")

    runs = [done[i] for i in sorted(done)]
    qa["_provenance"] = {
        "qa_schema_version": QA_SCHEMA_VERSION,
        "route_source": OWN,
        "generated_at": int(time.time()),
        "graph_nodes": G.number_of_nodes(),
        "graph_edges": G.number_of_edges(),
        "rules": len(ruleset.rules),
        "rules_unparsed": len(ruleset.unparsed),
        "rules_checked_on": ruleset.checked_on,
        "rules_sources": sorted({_source_label(r.source) for r in ruleset.rules}),
    }
    out_path.write_text(json.dumps(runs, default=_plain), encoding="utf-8")
    qa_path.write_text(json.dumps(qa, indent=2, default=_plain), encoding="utf-8")
    return runs, qa


def _source_label(source: str) -> str:
    return "OpenStreetMap (Overpass)" if source.startswith("osm:") else source


def _plain(obj):
    if hasattr(obj, "item"):
        return obj.item()
    raise TypeError(f"{type(obj).__name__} is not JSON serialisable")


def validate_own(runs: list, qa: dict, expected: int = 320) -> list[str]:
    """Everything wrong with a build, in plain English. Empty when it can ship."""
    problems = []
    missing = sorted(set(range(1, expected + 1)) - {r.get("id") for r in runs})
    if missing:
        problems.append(f"runs missing: {missing}")
    foreign = [r["id"] for r in runs if r.get("route_source") != OWN]
    if foreign:
        problems.append(f"runs that are not our own route: {foreign}")
    listed = [r["id"] for r in runs if "road_list" in r]
    if listed:
        problems.append(f"runs carrying a third-party road list: {listed}")
    failed = [r["id"] for r in runs if not (qa.get(str(r["id"])) or {}).get("passed")]
    if failed:
        problems.append(f"runs failing QA: {failed}")
    undated = [r["id"] for r in runs if not r.get("rules_checked_on")]
    if undated:
        problems.append(f"runs without a rules check date: {undated}")

    texts = []
    for r in runs:
        texts.append((r["id"], r.get("route_notice") or ""))
        for route in (r.get("route"), r.get("routeReverse")):
            for x in [route] + [v["route"] for v in (route or {}).get("variants", [])]:
                texts += [(r["id"], s["instruction"]) for s in (x or {}).get("steps", [])]
            texts += [(r["id"], f"{v['when']} {v['note']}")
                      for v in (route or {}).get("variants", [])]
    bad = sorted({i for i, t in texts
                  if "Unknown Road" in t or "way/" in t or "relation/" in t or "\u2014" in t})
    if bad:
        problems.append(f"runs with an unnamed road or raw id in their wording: {bad}")
    return problems
