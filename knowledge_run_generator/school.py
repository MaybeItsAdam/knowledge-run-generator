"""Road lists from outside the bundled export: school run sheets and LLM drafts.

The files stay outside this repository (they are other people's work, or
unchecked). Point ``KRG_SCHOOL_DIR`` at a folder of run-sheet PDFs named
``001.pdf`` ... and ``KRG_LLM_ROADS`` at a JSON file of LLM road lists
``{"137": ["GREEN LANES", ...]}``. A school sheet wins over an LLM list, and
an LLM list wins over the bundled export.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from knowledge_run_generator.annex_b import annex_titles

SCHOOL = "school"
GENERATOR = "generator"
LLM = "llm"

# "001a   Manor House Station to Gibson Square"
_TITLE_RE = re.compile(r"^\s*(\d{3})([ab])\s{2,}(\S.*?)\s*$")
# A road row starts in column 0: turn call, a gap, then the road.
_ROW_RE = re.compile(r"^\s{0,3}(\S.{0,14}?)\s{2,}(\S.*)$")


def clean_road(text: str) -> str:
    """A sheet's road cell reduced to the road name, upper-cased.

    Drops the second column, footnote numbers (and the points text after
    them), bracketed notes, ``*`` markers and ``Slip``.
    """
    road = re.split(r"\s{3,}", text.strip())[0]
    road = re.sub(r"\s*\(.*$", "", road)
    road = re.sub(r"\s+\d(?=\s|$).*$", "", road)
    road = road.replace("*", "").replace("\u2019", "'").strip(" .")
    road = re.sub(r"\s+slip$", "", road, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", road).upper()


def _sheet_blocks(text: str) -> list:
    """Every run on a sheet as ``{"id", "title", "lines"}``, in sheet order."""
    blocks = []
    in_title = False
    for line in text.splitlines():
        title = _TITLE_RE.match(line)
        if title:
            blocks.append({"id": int(title.group(1)), "title": title.group(3).strip(),
                           "lines": []})
            in_title = True
            continue
        if not blocks:
            continue
        if in_title:
            # A long title wraps onto an indented second line.
            if line.startswith("    ") and line.strip():
                blocks[-1]["title"] += " " + line.strip()
                continue
            in_title = False
        row = _ROW_RE.match(line)
        if not row or row.group(1)[0].isdigit():
            continue
        turn, road = row.group(1).strip(), clean_road(row.group(2))
        if not road or re.match(r"^(NOTES|RUN ©|_)", turn.upper()):
            continue
        blocks[-1]["lines"].append({"turn": turn, "road": road})
    return blocks


def _title_key(text: str) -> str:
    text = re.sub(r"\b[A-Z]{1,2}\d{1,2}[A-Z]?\b", "", text.upper())
    return re.sub(r"[^A-Z]", "", text)


def parse_sheet_text(text: str, expected=None) -> dict:
    """The Blue Book run on a sheet's ``pdftotext -layout`` text.

    A sheet holds the Blue Book run and its link run. Some sheets mislabel the
    halves, so with *expected* (``(origin, destination)``) the block whose
    title matches best is taken; otherwise the first. Returns
    ``{"id", "title", "lines": [{"turn", "road"}]}`` or ``{}``.
    """
    blocks = [b for b in _sheet_blocks(text) if b["lines"]]
    if not blocks:
        return {}
    if expected is None:
        return blocks[0]
    def ends(block):
        origin, _, destination = block["title"].rpartition(" to ")
        return sorted((difflib.SequenceMatcher(None, _title_key(a), _title_key(b)).ratio()
                       for a, b in zip((origin, destination), expected)), reverse=True)

    best = max(blocks, key=ends)
    first, second = ends(best)
    if first < 0.75:
        return {}
    return {**best, "endpoints_differ": second < 0.75}


def read_pdf_text(path: Path) -> str:
    """Column-preserving text, via poppler's ``pdftotext -layout``."""
    if not shutil.which("pdftotext"):
        raise RuntimeError("Reading school run sheets needs poppler-utils (pdftotext).")
    return subprocess.run(["pdftotext", "-layout", str(path), "-"],
                          capture_output=True, text=True, check=True).stdout


def load_school_runs(directory) -> dict:
    """``{run_id: sheet}`` for every ``NNN.pdf`` in *directory*."""
    titles = annex_titles()
    runs = {}
    for path in sorted(Path(directory).glob("[0-9][0-9][0-9].pdf")):
        sheet = parse_sheet_text(read_pdf_text(path), titles.get(int(path.stem)))
        if not sheet or sheet["id"] != int(path.stem) or len(sheet["lines"]) < 2:
            print(f"Warning: could not read the run sheet {path.name}")
            continue
        runs[sheet["id"]] = sheet
    return runs


def load_llm_runs(path) -> dict:
    raw = json.loads(Path(path).read_text())
    return {int(k): [str(r).upper() for r in v] for k, v in raw.items() if v}


def apply_road_lists(run_lines: dict, school_dir=None, llm_file=None) -> dict:
    """Overlay school and LLM road lists on *run_lines* (changed in place).

    Returns ``{run_id: source}`` for every run.
    """
    school_dir = school_dir or os.environ.get("KRG_SCHOOL_DIR")
    llm_file = llm_file or os.environ.get("KRG_LLM_ROADS")
    sources = {run_id: GENERATOR for run_id in run_lines}
    if llm_file and Path(llm_file).exists():
        for run_id, roads in load_llm_runs(llm_file).items():
            if run_id in sources:
                run_lines[run_id] = roads
                sources[run_id] = LLM
    if school_dir:
        for run_id, sheet in load_school_runs(school_dir).items():
            if run_id in sources:
                run_lines[run_id] = [row["road"] for row in sheet["lines"]]
                sources[run_id] = SCHOOL
    return sources
