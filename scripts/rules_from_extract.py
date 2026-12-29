"""Build rules.json from a saved OSM extract instead of live Overpass.

usage: python scripts/rules_from_extract.py EXTRACT.osm.pbf [OUT_DIR]

OUT_DIR defaults to constants/, where ``krg generate own`` reads the rules.
Needs pyosmium (``pip install osmium``), which nothing else here uses.
"""
import datetime
import json
import sys
from pathlib import Path

import osmium

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from knowledge_run_generator.road_rules import load_or_fetch_rules  # noqa: E402
from knowledge_run_generator.router import load_graph  # noqa: E402

WAY_KEYS = ("access:conditional", "vehicle:conditional",
            "motor_vehicle:conditional", "motorcar:conditional")
TYPES = {"n": "node", "w": "way", "r": "relation"}


def main(extract: str, out_dir: str = str(ROOT / "constants")) -> None:
    ways, relations = {}, []
    for obj in osmium.FileProcessor(extract):
        if obj.is_way() and any(k in obj.tags for k in WAY_KEYS):
            ways[obj.id] = {"type": "way", "id": obj.id, "tags": dict(obj.tags)}
        elif obj.is_relation() and "restriction:conditional" in obj.tags:
            relations.append({
                "type": "relation", "id": obj.id, "tags": dict(obj.tags),
                "members": [{"type": TYPES[m.type], "ref": m.ref, "role": m.role}
                            for m in obj.members],
            })

    def fetcher(query: str) -> dict:
        if query.lstrip().startswith("[out:json]") and "relation[" in query:
            return {"elements": relations}
        ids = query.split("way(id:")[1].split(")")[0].split(",")
        return {"elements": [ways[int(i)] for i in ids if int(i) in ways]}

    out = Path(out_dir) / "road_rules.json"
    rules = load_or_fetch_rules(load_graph(network_type="taxi"), out,
                                refresh=True, fetcher=fetcher)
    data = rules.to_dict()
    stamp = datetime.date.fromtimestamp(Path(extract).stat().st_mtime).isoformat()
    # The rules are as old as the extract, not as today.
    data["checked_on"] = stamp
    for rule in data["rules"]:
        rule["checked_on"] = stamp
        if rule.get("kind") != "closure":
            rule["source"] = f"OpenStreetMap extract (Geofabrik, downloaded {stamp})"
    out.write_text(json.dumps(data, indent=1), encoding="utf-8")
    print(len(data["rules"]), "rules,", len(data["unparsed"]), "unparsed")


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    main(*sys.argv[1:])
