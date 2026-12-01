"""Write a ChartAudit CLI report as JSON, CSV and boxed evidence crops.

Never overwrites an existing report: the output directory gets a fresh suffix
when occupied, and every input file stays read-only.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pymupdf

CSV_FIELDS = [
    "item_id", "decision", "decision_zh", "decision_reason",
    "figure", "subpanel", "page", "category", "specified_by",
    "read_method", "read_value", "read_pixel_value", "read_uncertainty",
    "read_interval_low", "read_interval_high", "read_rect",
    "chart_unit", "source_unit", "unit_factor",
    "source_sheet", "source_range", "source_aggregate", "source_n",
    "source_expected_n", "source_value", "source_missing_cells",
    "mapping_mode", "mapping_score", "mapping_anchors", "mapping_ambiguous",
    "evidence_anchors", "ambiguous", "ambiguity_reasons", "reason_kind",
    "evidence_image",
]


def _flatten(item):
    read = item.get("read_uncertainty") or {}
    src = item.get("source") or {}
    mapping = item.get("mapping") or {}
    target = item.get("target") or {}
    unit = item.get("unit") or {}
    interval = read.get("interval") or [None, None]
    extras = item.get("extras") or {}
    evidence = item.get("evidence_anchors") or []
    return {
        "item_id": item.get("item_id"),
        "decision": item.get("decision"),
        "decision_zh": item.get("decision_zh"),
        "decision_reason": item.get("decision_reason"),
        "figure": target.get("figure"),
        "subpanel": target.get("subpanel"),
        "page": target.get("page"),
        "category": target.get("category"),
        "specified_by": target.get("specified_by"),
        "read_method": read.get("method"),
        "read_value": read.get("value"),
        "read_pixel_value": read.get("pixel_value"),
        "read_uncertainty": read.get("uncertainty"),
        "read_interval_low": interval[0] if len(interval) == 2 else None,
        "read_interval_high": interval[1] if len(interval) == 2 else None,
        "read_rect": json.dumps(read.get("rect"), ensure_ascii=False) if read.get("rect") else "",
        "chart_unit": unit.get("chart"),
        "source_unit": unit.get("source"),
        "unit_factor": unit.get("factor"),
        "source_sheet": src.get("sheet"),
        "source_range": src.get("range"),
        "source_aggregate": src.get("aggregate"),
        "source_n": src.get("n"),
        "source_expected_n": src.get("expected_n"),
        "source_value": src.get("value"),
        "source_missing_cells": ";".join(src.get("missing_cells") or []),
        "mapping_mode": mapping.get("mode"),
        "mapping_score": mapping.get("score"),
        "mapping_anchors": " | ".join(mapping.get("anchors") or []),
        "mapping_ambiguous": mapping.get("ambiguous"),
        "evidence_anchors": json.dumps(evidence, ensure_ascii=False),
        "ambiguous": item.get("ambiguous"),
        "ambiguity_reasons": " | ".join(item.get("ambiguity_reasons") or []),
        "reason_kind": extras.get("reason_kind"),
        "evidence_image": item.get("evidence_image") or "",
    }


def _cell(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return value


def write_report(report, out_dir, *, pdf_path=None, emit_images=True, overwrite=False):
    """Materialise a report.  Returns the directory actually used."""
    out = Path(out_dir)
    if out.exists() and any(out.iterdir()) and not overwrite:
        i = 2
        while (out.parent / ("%s-%d" % (out.name, i))).exists():
            i += 1
        out = out.parent / ("%s-%d" % (out.name, i))
    out.mkdir(parents=True, exist_ok=True)
    (out / "evidence").mkdir(exist_ok=True)

    clean = {k: v for k, v in report.items() if not k.startswith("_")}
    if emit_images and pdf_path:
        clean = _with_images(clean, report, Path(pdf_path), out)

    (out / "report.json").write_text(
        json.dumps(clean, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    with (out / "report.csv").open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for item in clean["items"]:
            writer.writerow({k: _cell(v) for k, v in _flatten(item).items()})

    summary = {
        "format": "chartaudit.cli.summary", "version": 1,
        "inputs": clean["inputs"],
        "target": clean["target"],
        "mapping_mode": clean["mapping_mode"],
        "summary": clean["summary"],
        "decision_definitions": {
            "consistent": "一致", "difference": "有差异", "review": "待复核",
            "no_source": "待复核（无源表）",
        },
    }
    (out / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    return out


def _with_images(clean, report, pdf_path, out):
    """Render each item's PDF rect with a coloured box + label into a PNG."""
    items = [dict(item) for item in clean["items"]]
    doc = pymupdf.open(str(pdf_path))
    cache = {}
    try:
        for item in items:
            anchors = [a for a in (item.get("evidence_anchors") or [])
                       if a.get("kind") == "pdf_rect" and a.get("rect")]
            if not anchors:
                continue
            page_no = int(anchors[0]["page"])
            if page_no not in cache:
                page = doc.load_page(page_no - 1)
                cache[page_no] = page.get_pixmap(matrix=pymupdf.Matrix(2.0, 2.0),
                                                 alpha=False)
            pix = cache[page_no]
            from PIL import Image, ImageDraw
            im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            draw = ImageDraw.Draw(im)
            scale = 2.0
            for k, anchor in enumerate(anchors):
                rect = anchor["rect"]
                color = (220, 30, 30) if k == 0 else (30, 110, 220)
                box = [rect[0] * scale, rect[1] * scale,
                       rect[2] * scale, rect[3] * scale]
                for w in (4, 2):
                    draw.rectangle(box, outline=color, width=w)
                label = str(anchor.get("label") or ("框 %d" % (k + 1)))
                draw.text((box[0] + 3, max(0, box[1] - 14)), label, fill=color)
            name = "evidence/%s_%s.png" % (item["item_id"],
                                          (item.get("decision") or "item"))
            im.save(str(out / name))
            item["evidence_image"] = name
    finally:
        doc.close()
    clean["items"] = items
    return clean


def load_report(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))
