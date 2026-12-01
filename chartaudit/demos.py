"""Reproducible phase-1 acceptance cases built from the *original* eLife files.

The three cases (方案 §5 ①):

* ``pass``       original paper PDF + published workbook -> 一致
* ``difference`` same PDF + a **controlled modified copy** of the workbook
                 (a systematic +20 offset on the 106 P4:P109 observations)
                 -> 有差异
* ``review``     same PDF + a copy with 23 observations removed from the
                 declared P4:P109 block -> 待复核 (missing source observations)

Copies are written into a fresh output directory; no tracked/user file is ever
modified.  The modification parameters are recorded in ``cases.json``.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from backend import config
from openpyxl import load_workbook

PAPER = config.REPO_ROOT / "论文" / "Rudgalvyte-et-al-eLife-103497.pdf"
WORKBOOK = (config.REPO_ROOT / "outputs" / "chartaudit-demo-20261125"
            / "ChartAudit-完整通过样例.xlsx")
DIFF_OFFSET = 20.0
MISSING_START, MISSING_END = 30, 52     # 23 observations
SHEET, COLUMN, ROW_START, ROW_END = "Figure 2a", "P", 4, 109


def _modified_book(src: Path, dst: Path, *, offset=None, blank=None):
    wb = load_workbook(str(src))
    ws = wb[SHEET]
    for row in range(ROW_START, ROW_END + 1):
        cell = ws["%s%d" % (COLUMN, row)]
        if blank and blank[0] <= row <= blank[1]:
            cell.value = None
        elif offset is not None and isinstance(cell.value, (int, float)):
            cell.value = float(cell.value) + offset
    wb.save(str(dst))
    wb.close()


def prepare(out_dir):
    """Create the three case input pairs; return {case: {pdf, source}}."""
    if not PAPER.is_file():
        raise FileNotFoundError("缺少原始论文 PDF: %s" % PAPER)
    if not WORKBOOK.is_file():
        raise FileNotFoundError("缺少出版方源表: %s" % WORKBOOK)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    cases = {}
    for name in ("pass", "difference", "review"):
        src = out / ("%s.xlsx" % name)
        if name == "pass":
            shutil.copy2(WORKBOOK, src)
            params = {"modification": "none"}
        elif name == "difference":
            _modified_book(WORKBOOK, src, offset=DIFF_OFFSET)
            params = {"modification": "systematic_offset",
                      "offset": DIFF_OFFSET,
                      "cells": "%s%d:%s%d" % (COLUMN, ROW_START, COLUMN, ROW_END)}
        else:
            _modified_book(WORKBOOK, src, blank=(MISSING_START, MISSING_END))
            params = {"modification": "deleted_observations",
                      "removed_range": "%s%d:%s%d" % (COLUMN, MISSING_START,
                                                      COLUMN, MISSING_END),
                      "removed_count": MISSING_END - MISSING_START + 1,
                      "declared_range": "%s%d:%s%d" % (COLUMN, ROW_START, COLUMN, ROW_END)}
        cases[name] = {"pdf": str(PAPER), "source": str(src), "params": params}
    (out / "cases.json").write_text(
        json.dumps({"paper": str(PAPER), "workbook": str(WORKBOOK),
                    "cases": cases}, ensure_ascii=False, indent=2), encoding="utf-8")
    return cases


def run(out_dir):
    """Prepare and audit all three cases; return the observed decisions."""
    from . import engine, report
    cases = prepare(out_dir)
    results = {}
    for name, spec in cases.items():
        dest = Path(out_dir) / ("audit-" + name)
        r = engine.audit(spec["pdf"], spec["source"], out_dir=dest,
                         target="Figure 2B", emit_images=True)
        report.write_report(r, dest, pdf_path=spec["pdf"], emit_images=True)
        counts = r["summary"]["counts"]
        results[name] = {"out": str(dest), "counts": counts,
                         "items": [{"decision": i["decision"],
                                    "reason": i["decision_reason"]}
                                   for i in r["items"]]}
    expected = {"pass": "consistent", "difference": "difference", "review": "review"}
    ok = all(results[name]["items"] and
             results[name]["items"][0]["decision"] == expected[name]
             for name in expected)
    summary = {"ok": ok, "expected": expected, "results": results}
    (Path(out_dir) / "acceptance.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary
