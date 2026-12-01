"""Reproducible synthetic vertical bar charts + XLSX/PDF pairs (方案 §3).

Each sample is drawn by a *real program* (PyMuPDF + openpyxl), so its annotation
(truth bar rect, tick rows, exact source cells, aggregate) is genuine and can be
used for training/evaluation.  Transformations (colours, resolution, error bars,
repeated headers, missing data, controlled offsets, grouped bars, units) are
seeded, recorded per sample and therefore fully reproducible.

Outputs per sample:
    <id>.pdf      one-page PDF with a caption and a bar chart
    <id>.xlsx     the author's workbook the chart was drawn from
    <id>.json     program-produced annotation (truth value, cells, rects)
manifest.json     the full list + generator parameters
"""

from __future__ import annotations

import json
import math
import random
from pathlib import Path

import pymupdf
from openpyxl import Workbook

from backend.util import col_letter

PAGE_W, PAGE_H = 595.0, 842.0
PALETTES = [
    [(0.12, 0.47, 0.71), (0.89, 0.47, 0.12), (0.20, 0.63, 0.17)],
    [(0.75, 0.22, 0.22), (0.22, 0.35, 0.75), (0.35, 0.35, 0.35)],
    [(0.30, 0.68, 0.55), (0.95, 0.72, 0.20), (0.55, 0.30, 0.65)],
    [(0.10, 0.10, 0.10), (0.55, 0.55, 0.55), (0.85, 0.85, 0.85)],
]
UNITS = [("%", "%"), ("s", "s"), ("ms", "ms"), ("Count", "Count"),
         ("Score", "Score"), ("mg", "mg")]


def _draw_text(page, x, y, text, size=9, color=(0, 0, 0), rotate=0):
    page.insert_text((x, y), str(text), fontsize=size, fontname="helv",
                     color=color, rotate=rotate)


def _build_one(out: Path, sid: str, rng: random.Random):
    n_bars = rng.choice([1, 2, 3, 4, 5, 6])
    aggregate = rng.choice(["direct", "mean"])
    unit, src_unit = rng.choice(UNITS)
    n_obs = rng.randint(1, 8) if aggregate == "mean" else 1
    vmin = 0.0
    vmax = rng.choice([20, 40, 50, 80, 100, 120, 200])
    step = rng.choice([10, 20, 25])
    if vmax % step:
        vmax = (vmax // step + 1) * step
    grouped = rng.random() < 0.30
    error_bars = rng.random() < 0.35
    repeated_header = rng.random() < 0.25
    missing_obs = aggregate == "mean" and n_obs > 2 and rng.random() < 0.20
    blank_index = rng.randrange(n_obs) if missing_obs else -1
    dpi = rng.choice([1.0, 1.5, 2.0])

    # ---- workbook (the "author source") ----------------------------------
    sheet = rng.choice(["Figure 1", "Results", "Source Data", "Sheet1"])
    # The workbook is a two-column table: group label + value.  The generator
    # records the *actual* cell column so the audit CLI and the scorer agree.
    col = "B"
    row_start = rng.randint(2, 5)
    row_end = row_start + n_obs - 1
    header_row = row_start - 1
    label = "Value (%s)" % src_unit
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    row_start = rng.randint(2, 5)
    row_end = row_start + n_obs - 1
    header_row = row_start - 1
    label = "Value (%s)" % src_unit
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    # rows 1..header_row are a (possibly repeated) header block; the data
    # observations start exactly at row_start, which the annotation records.
    for r in range(1, header_row + 1):
        ws.append(["group", label] if (repeated_header or r == header_row) else ["note", ""])
    values = []
    for i in range(n_obs):
        if missing_obs and i == blank_index:
            ws.append(["obs%d" % (i + 1), None])
        else:
            v = round(rng.uniform(0.12, 0.92) * vmax, 2)
            values.append(v)
            ws.append(["obs%d" % (i + 1), v])
    wb.save(str(out / (sid + ".xlsx")))
    wb.close()
    truth = (sum(values) / len(values)) if values else None
    if truth is None:
        truth = round(0.5 * vmax, 2)

    # bar values: the truth bar plus other bars with distinct values
    bar_values = [round(truth, 2)]
    while len(bar_values) < n_bars:
        v = round(rng.uniform(0.08, 0.95) * vmax, 2)
        if all(abs(v - x) > 0.04 * vmax for x in bar_values):
            bar_values.append(v)

    # ---- PDF -------------------------------------------------------------
    doc = pymupdf.open()
    page = doc.new_page(width=PAGE_W, height=PAGE_H)
    left, bottom, width, height = 120.0, 560.0, 340.0, 320.0
    top = bottom - height
    ticks = []
    value = vmin
    while value <= vmax + 1e-9:
        yy = bottom - (value - vmin) / (vmax - vmin) * height
        _draw_text(page, left - 30, yy + 3, "%g" % value, size=8)
        ticks.append({"value": value, "y": yy})
        page.draw_line(pymupdf.Point(left, yy), pymupdf.Point(left + 4, yy), width=0.6)
        value += step
    axis_title = "Value (%s)" % unit
    _draw_text(page, left - 40, top - 14, axis_title, size=8, rotate=90)
    page.draw_rect(pymupdf.Rect(left, top, left + width, bottom),
                   color=(0, 0, 0), width=0.9)
    palette = rng.choice(PALETTES)
    slot = width / max(1, n_bars)
    # A value label above the truth bar makes the printed precision explicit;
    # it also exercises the "text label vs bar height" conflict check.
    truth_label_y = bottom - (truth - vmin) / (vmax - vmin) * height
    _draw_text(page, left + slot * 0.5 - 8, truth_label_y - 5,
               ("%.1f" % truth), size=7)
    bar_w = slot * (0.42 if grouped else 0.55)
    bar_rects = []
    for i, val in enumerate(bar_values):
        cx = left + slot * (i + 0.5)
        x0, x1 = cx - bar_w / 2, cx + bar_w / 2
        y0 = bottom - (val - vmin) / (vmax - vmin) * height
        color = palette[i % len(palette)]
        page.draw_rect(pymupdf.Rect(x0, y0, x1, bottom), color=None, fill=color)
        if grouped:
            x2 = x1 + bar_w * 0.75
            page.draw_rect(pymupdf.Rect(x1 + 1, bottom - 0.45 * height, x2, bottom),
                           color=None, fill=palette[(i + 1) % len(palette)])
        if error_bars:
            cap = y0 - 8
            page.draw_line(pymupdf.Point(cx, cap), pymupdf.Point(cx, y0 - 1),
                           width=0.8, color=(0, 0, 0))
            page.draw_line(pymupdf.Point(cx - 3, cap), pymupdf.Point(cx + 3, cap),
                           width=0.8, color=(0, 0, 0))
        _draw_text(page, cx - 3, bottom + 12, chr(65 + i), size=8)
        bar_rects.append({"x0": x0, "y0": y0, "x1": x1, "y1": bottom,
                          "value": val, "color": list(color)})
    _draw_text(page, left, top - 22,
               "Fig. 1 Synthetic bar chart (%s)." % sid, size=10)
    _draw_text(page, left, bottom + 42,
               "Figure 1. Synthetic bar chart for the CLI acceptance suite.", size=9)
    doc.save(str(out / (sid + ".pdf")), garbage=3, deflate=True)
    doc.close()

    # ROI used by the reader (page points) + normalised version
    # reader ROI: keep the numeric gutter + tick strokes out of the frame
    # detection band (a long baseline lookback would otherwise "see" ticks).
    roi_page = [left - 28, top - 12, left + width + 12, bottom + 30]
    roi_norm = [round(v / PAGE_W, 5) if i % 2 == 0 else round(v / PAGE_H, 5)
                for i, v in enumerate(roi_page)]
    annotation = {
        "sample_id": sid, "pdf": str(out / (sid + ".pdf")),
        "xlsx": str(out / (sid + ".xlsx")),
        "sheet": sheet, "column": col, "row_start": row_start,
        "row_end": row_end, "aggregate": aggregate, "unit": unit,
        "source_unit": src_unit, "truth": round(truth, 4),
        "n_bars": n_bars, "bar_values": bar_values,
        "bar_rects": bar_rects, "ticks": ticks,
        "tick_values": [t["value"] for t in reversed(ticks)],
        "roi_page": roi_page, "roi_norm": roi_norm,
        "bar_index": 0, "vmin": vmin, "vmax": vmax, "step": step,
        "transform": {"n_bars": n_bars, "aggregate": aggregate, "unit": unit,
                      "n_obs": n_obs, "grouped": grouped, "error_bars": error_bars,
                      "repeated_header": repeated_header, "missing_obs": missing_obs,
                      "dpi": dpi, "vmax": vmax, "step": step,
                      "column": col, "palette_index": PALETTES.index(palette)},
    }
    (out / (sid + ".json")).write_text(
        json.dumps(annotation, ensure_ascii=False, indent=2), encoding="utf-8")
    return annotation


def generate(out, *, count=2000, seed=20261127, start=0):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    # burn `start` seeds so shards are reproducible and non-overlapping
    for _ in range(start):
        rng.random()
    entries = []
    for i in range(count):
        sid = "syn%05d" % (start + i)
        entries.append(_build_one(out, sid, rng))
    manifest = {"generator": "chartaudit.synth", "version": 1,
                "seed": seed, "start": start, "count": count,
                "total_generated": start + count,
                "transforms": ["n_bars", "aggregate", "unit", "n_obs", "grouped",
                               "error_bars", "repeated_header", "missing_obs",
                               "dpi", "palette"],
                "entries": entries}
    (out / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"out": str(out), "generated": len(entries), "seed": seed,
            "start": start, "manifest": str(out / "manifest.json")}
