#!/usr/bin/env python3
"""Draft road lists with an LLM for runs the generator cannot do well.

Writes a ``{"run id": [road, ...]}`` file for ``KRG_LLM_ROADS``. A draft is
only a road list: the pipeline still routes it and checks it against road
data, and it stays labelled ``llm``. The prompt holds TfL's endpoints and our
own router's result, never a school's text.

    llm_road_lists.py --build build/runPoints.json --out llm_roads.json
    llm_road_lists.py --build ... --out ... --ids 137,140
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

BATCH = 3

PROMPT = """You know London's streets as a taxi driver doing the Knowledge does.
For each run below give the shortest legal cab route from start to finish as an
ordered list of road names, keeping close to the straight line, obeying today's
one-way streets, banned turns and closures. Use exact OpenStreetMap road names.
No roundabout or turn words. "current" is a machine route that has the listed
problems; fix them. Do not use any tools or files. Reply with JSON only:
{{"<id>": ["Road", "Road"], ...}}

{runs}
"""


def describe(run) -> str:
    roads = [s.get("name") for s in run["route"]["steps"]
             if s.get("name") and s.get("name") != "Destination"]
    return json.dumps({
        "id": run["id"], "start": run["start"]["name"], "finish": run["end"]["name"],
        "start_lonlat": run["start"]["coordinates"],
        "finish_lonlat": run["end"]["coordinates"],
        "current": roads,
        "problems": run.get("verification", {}).get("problems", []),
    })


def parse_reply(text: str, ids) -> dict:
    """The JSON object in *text*, keeping only the requested ids."""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return {}
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return {}
    wanted = {str(i) for i in ids}
    return {k: [str(r) for r in v] for k, v in data.items()
            if k in wanted and isinstance(v, list) and len(v) >= 2}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--build", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--ids", help="Comma-separated run ids (default: every "
                                      "generator run that needs review).")
    parser.add_argument("--model", default=None)
    args = parser.parse_args()

    runs = json.loads(args.build.read_text())
    if args.ids:
        wanted = {int(i) for i in args.ids.split(",")}
        runs = [r for r in runs if r["id"] in wanted]
    else:
        runs = [r for r in runs
                if r.get("road_list", {}).get("source") == "generator"
                and r.get("verification", {}).get("status") != "machine_checked"]
    drafts = json.loads(args.out.read_text()) if args.out.exists() else {}
    runs = [r for r in runs if str(r["id"]) not in drafts]
    print(f"{len(runs)} run(s) to draft")
    for i in range(0, len(runs), BATCH):
        batch = runs[i:i + BATCH]
        prompt = PROMPT.format(runs="\n".join(describe(r) for r in batch))
        command = ["agy", "-p", prompt, "--print-timeout", "600s"]
        if args.model:
            command += ["--model", args.model]
        reply = subprocess.run(command, capture_output=True, text=True,
                               cwd=args.out.parent)
        got = parse_reply(reply.stdout, [r["id"] for r in batch])
        if not got:
            print("No usable reply; stopping.", reply.stdout[-300:], reply.stderr[-300:])
            return 1
        drafts.update(got)
        args.out.write_text(json.dumps(drafts, indent=1))
        print(f"  drafted {len(drafts)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
