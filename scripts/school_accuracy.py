#!/usr/bin/env python3
"""Compare a build's drawn forward routes with school run sheets.

For each run, *recall* is the share of the sheet's roads the drawn route
passes through in order; *precision* is the share of drawn roads that are on
the sheet (in order). Usage: school_accuracy.py SHEET_DIR runPoints.json...
"""

import difflib
import json
import sys
from pathlib import Path

from knowledge_run_generator.aliases import normalise
from knowledge_run_generator.constraints import is_roundabout_line
from knowledge_run_generator.school import load_school_runs

JUNCTIONS = ("CIRCUS", "CORNER", "INTERCHANGE", "JUNCTION", "FLYOVER", "GYRATORY")


def road_names(names) -> list:
    out = []
    for name in names:
        upper = name.upper().replace(" CONTINUED", "")
        if (not upper or upper == "DESTINATION" or is_roundabout_line(upper)
                or upper.endswith(JUNCTIONS) or upper[1:].isdigit()):
            continue
        key = normalise(upper).replace(" ", "").replace("'", "").replace(".", "")
        if not out or out[-1] != key:
            out.append(key)
    return out


def score(sheet_roads, drawn_roads) -> tuple:
    a, b = road_names(sheet_roads), road_names(drawn_roads)
    if not a or not b:
        return 0.0, 0.0
    matched = sum(m.size for m in difflib.SequenceMatcher(
        None, a, b, autojunk=False).get_matching_blocks())
    return matched / len(a), matched / len(b)


def main() -> None:
    sheets = load_school_runs(sys.argv[1])
    for path in sys.argv[2:]:
        rows = []
        for run in json.loads(Path(path).read_text()):
            sheet = sheets.get(int(run["id"]))
            if not sheet or sheet.get("endpoints_differ"):
                continue
            recall, precision = score(
                [r["road"] for r in sheet["lines"]],
                [s.get("name") or "" for s in run["route"]["steps"]])
            rows.append((recall, precision, int(run["id"])))
        n = len(rows)
        print(f"{path}\n  runs {n}  recall {sum(r[0] for r in rows) / n:.3f}  "
              f"precision {sum(r[1] for r in rows) / n:.3f}  "
              f"recall>=0.95: {sum(r[0] >= .95 for r in rows)}  "
              f"recall<0.8: {sum(r[0] < .8 for r in rows)}")


if __name__ == "__main__":
    main()
