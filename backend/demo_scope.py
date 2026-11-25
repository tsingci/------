"""Demo scopes for the two packaged ChartAudit showcase cases.

The demo assets under `outputs/chartaudit-demo-20261125` are copies: the paper
PDF and the published Excel workbook are never modified, and the scoped cases
only *read* a narrower part of them.

Two scopes exist:

`complete`
    The original open-access paper plus `ChartAudit-完整通过样例.xlsx`.  Only
    Figure 2 sub-panel B (page 6, T60 cmk-1(lf)) is audited, because that is the
    single panel with a calibrated, independently readable bar.  `profiles.load`
    and `checks.run_audit` run unchanged; only `document.figures` is narrowed.

`incomplete`
    `ChartAudit-残缺AI复核配套.pdf` plus `ChartAudit-残缺AI复核样例.xlsx`.  The
    target bar of sub-panel B was physically removed from page 6 of that PDF and
    the matching block of source values was cleared, so no value may be read and
    none may be claimed.  The program measures the concrete blank cells from the
    real workbook and anchors the visual gap on page 6; the item stays
    `awaiting_review` and the existing human/AI resolve flow handles it.
"""

from __future__ import annotations

import os
from pathlib import Path

from . import config, pdfdoc
from .util import col_letter

#: Only this figure (page, number) is in scope for both demo cases.
SCOPE_PAGE = 6
SCOPE_NUMBER = "2"

#: Where the physical gap sits on page 6 of the incomplete PDF (normalised).
GAP_PAGE = 6
GAP_RECT = (0.333, 0.302, 0.365, 0.432)

#: The source block the gap corresponds to, in the incomplete workbook.
GAP_SHEET = "Figure 2a"
GAP_COLUMN = "P"
GAP_ROWS = (4, 109)

COMPLETE = "complete"
INCOMPLETE = "incomplete"
SCOPED_CASES = (COMPLETE, INCOMPLETE)

_DEFAULT_ASSET_DIR = config.REPO_ROOT / "outputs" / "chartaudit-demo-20261125"

_WORKBOOKS = {
    COMPLETE: "ChartAudit-完整通过样例.xlsx",
    INCOMPLETE: "ChartAudit-残缺AI复核样例.xlsx",
}
_PDFS = {
    INCOMPLETE: "ChartAudit-残缺AI复核配套.pdf",
}


class DemoAssetsError(RuntimeError):
    """Raised when a packaged demo asset is missing from this machine."""


def asset_dir() -> Path:
    raw = os.environ.get("CHARTAUDIT_DEMO_DIR")
    if raw and str(raw).strip():
        path = Path(os.path.expandvars(str(raw).strip())).expanduser()
        if not path.is_absolute():
            path = (config.REPO_ROOT / path).resolve()
        return path
    return _DEFAULT_ASSET_DIR


def _original_paper() -> Path:
    raw = os.environ.get("CHARTAUDIT_DEMO_PDF")
    if raw and str(raw).strip():
        return Path(os.path.expandvars(str(raw).strip())).expanduser()
    return config.REPO_ROOT / "论文" / "Rudgalvyte-et-al-eLife-103497.pdf"


def case_assets(case: str) -> dict:
    """Resolve (and verify) the packaged files for one demo case."""
    if case not in SCOPED_CASES:
        raise DemoAssetsError("未知演示类型：%s" % case)
    folder = asset_dir()
    if case == COMPLETE:
        pdf = _original_paper()
        pdf_name = pdf.name
    else:
        pdf = folder / _PDFS[INCOMPLETE]
        pdf_name = _PDFS[INCOMPLETE]
    source = folder / _WORKBOOKS[case]
    if not pdf.is_file():
        raise DemoAssetsError("缺少演示 PDF：%s" % pdf)
    if not source.is_file():
        raise DemoAssetsError("缺少演示源表：%s" % source)
    return {
        "case": case,
        "pdf": pdf,
        "source": source,
        "pdf_name": pdf_name,
        "source_name": source.name,
    }


def download_path(case: str, kind: str):
    """Resolve one offered demo download without requiring its partner file.

    The route decides whether the file actually exists, so a missing original
    paper never blocks downloading the packaged workbook (and vice versa).
    """
    if case not in SCOPED_CASES or kind not in ("pdf", "xlsx"):
        return None
    folder = asset_dir()
    if kind == "pdf":
        if case != INCOMPLETE:
            return None
        path = folder / _PDFS[case]
    else:
        path = folder / _WORKBOOKS[case]
    return path if path.is_file() else None


# --------------------------------------------------------------------------- #
# scoping
# --------------------------------------------------------------------------- #

def scope_document(document):
    """Narrow a parsed document to Figure 2 on page 6 without touching its pages."""
    if document is None:
        return document
    figures = [
        figure for figure in document.figures
        if int(figure.page) == SCOPE_PAGE and str(figure.number) == SCOPE_NUMBER
    ]
    if len(figures) == len(document.figures):
        return document
    return pdfdoc.Document(
        path=document.path,
        page_count=document.page_count,
        pages=document.pages,
        figures=figures,
    )


def scope_event(case: str) -> dict:
    if case == COMPLETE:
        detail = ("核对第 6 页图 2 子图 B 的 T60 cmk-1(lf) 目标柱，"
                  "论文 PDF 与源表均未修改。")
    else:
        detail = ("仅定位图 2 子图 B（第 6 页）的实物缺口；不读取任何柱值，"
                  "也不给出未经验证的数值。")
    return {"actor": "program", "state": "done", "title": "演示范围已收窄", "detail": detail}


def scoped_document_selected(document) -> bool:
    return any(int(f.page) == SCOPE_PAGE and str(f.number) == SCOPE_NUMBER
               for f in (document.figures if document is not None else []))


# --------------------------------------------------------------------------- #
# blank cells in the real workbook
# --------------------------------------------------------------------------- #

def _blank(value) -> bool:
    if value is None:
        return True
    return isinstance(value, str) and not value.strip()


def blank_runs(tables, sheet=GAP_SHEET, column=GAP_COLUMN, rows=GAP_ROWS) -> list[dict]:
    """Contiguous blank cell runs in one column range, measured from the table."""
    table = None
    for candidate in tables or []:
        if candidate.name == sheet:
            table = candidate
            break
    if table is None:
        return []
    col = None
    for idx in range(max((len(r) for r in table.rows), default=0) + 1):
        if col_letter(idx) == str(column).upper():
            col = idx
            break
    if col is None:
        return []
    runs: list[dict] = []
    start = None
    for row in range(int(rows[0]), int(rows[1]) + 1):
        cell = table.cell(row - 1, col)
        empty = _blank(cell.value if cell is not None else None)
        if empty and start is None:
            start = row
        elif not empty and start is not None:
            runs.append(_run(start, row - 1, column))
            start = None
    if start is not None:
        runs.append(_run(start, int(rows[1]), column))
    return runs


def _run(start: int, end: int, column: str) -> dict:
    col = str(column).upper()
    return {
        "column": col,
        "start": start,
        "end": end,
        "count": end - start + 1,
        "range": "%s%d:%s%d" % (col, start, col, end),
        "label": "%s · %s%d:%s%d" % (GAP_SHEET, col, start, col, end),
    }


def blank_summary(runs) -> str:
    if not runs:
        return ""
    return "；".join("%s 共 %d 个单元格为空" % (run["range"], run["count"])
                    for run in runs)


# --------------------------------------------------------------------------- #
# findings
# --------------------------------------------------------------------------- #

def _next_id(findings) -> str:
    highest = 0
    for finding in findings or []:
        ident = str(finding.get("id") or "")
        if ident.startswith("f") and ident[1:].isdigit():
            highest = max(highest, int(ident[1:]))
    return "f%03d" % (highest + 1)


def enrich_incomplete(findings, tables, page_number=GAP_PAGE, rect=GAP_RECT):
    """Show the evidence-backed source gap first in the incomplete demo."""
    findings = list(findings or [])
    for finding in findings:
        details = finding.get("details") or {}
        if details.get("demo_gap") == "incomplete":
            return findings
    runs = blank_runs(tables)
    blank_text = blank_summary(runs)
    rect_list = [round(float(v), 5) for v in rect]
    pdf_refs = [{
        "page": int(page_number),
        "rect": rect_list,
        "label": "图 2 子图 B 实物缺口",
    }]
    src_refs = [{
        "sheet": GAP_SHEET,
        "range": run["range"],
        "label": run["label"],
    } for run in runs]

    details = {
        "demo_gap": "incomplete",
        "gap_rect_normalized": rect_list,
        "gap_page": int(page_number),
        "source_sheet": GAP_SHEET,
        "source_column": GAP_COLUMN,
        "source_rows": [int(GAP_ROWS[0]), int(GAP_ROWS[1])],
        "blank_runs": runs,
        "blank_cells": sum(run["count"] for run in runs),
        "values_read": False,
    }
    checks = [
        "图 2 子图 B 的实物缺口（第 6 页，T60 的 cmk-1(lf) / ok287 组）",
        "源表 %s 的空白单元格实际范围" % GAP_SHEET,
        "未读取柱高，未据此判定数值一致或不一致",
    ]
    if blank_text:
        summary = ("第 6 页子图 B 的目标柱位置存在实物缺口，柱高无法读出；"
                   "源表 %s 中 %s。缺少这段数据，既不能得出该组数值，"
                   "也不能判定与源表一致或不一致。" % (GAP_SHEET, blank_text))
    else:
        summary = ("第 6 页子图 B 的目标柱位置存在实物缺口，柱高无法读出；"
                   "源表对应区间也未提供可用数值，因此不给出任何结论数值。")

    findings.insert(0, {
        "id": _next_id(findings),
        "title": "图 2 子图 B：实物缺口与源表缺数据",
        "kind": "missing_data",
        "status": "review",
        "summary": summary,
        "pdf": pdf_refs,
        "source": src_refs,
        "details": details,
        "checks": checks,
        "options": [
            {"id": "refill_source", "label": "补齐源表 P4:P109 后重跑"},
            {"id": "confirm_gap", "label": "确认该组数据缺失，接受待复核"},
            {"id": "skip_this_panel", "label": "本轮跳过该子图"},
        ],
    })
    return findings


def incomplete_event(findings) -> dict:
    count = 0
    for finding in findings or []:
        details = finding.get("details") or {}
        if details.get("demo_gap") == "incomplete":
            count = int(details.get("blank_cells") or 0)
            break
    detail = ("已从真实源表数出空白单元格（共 %d 个），并以第 6 页实物缺口为图侧依据；"
              "未生成任何无依据的数值。" % count) if count else (
              "已记录第 6 页实物缺口；未生成任何无依据的数值。")
    return {"actor": "program", "state": "review", "title": "残缺复核实物缺口",
            "detail": detail}
