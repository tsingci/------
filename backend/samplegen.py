"""Synthetic acceptance samples drawn with PyMuPDF, plus a JSON ground truth.

The generator writes a PDF exactly like the one described in the task: filled
bars, an outlined frame, tick labels with a constant step, a caption, body text
that states a direction, and (optionally) a matching source workbook.
"""

from __future__ import annotations

import pymupdf

PAGE_W, PAGE_H = 595.0, 842.0


def _text(page, x, y, text, size=9, color=(0, 0, 0)):
    page.insert_text((x, y), text, fontsize=size, fontname="helv", color=color)


def _bar_chart(page, left, bottom, width, height, values, vmin, vmax, step,
               y_unit, categories, colors, title=None, value_labels=False,
               legend=False, legend_labels=None, missing=None):
    """Draw a bar chart and return its geometry in PDF points."""
    top = bottom - height
    ticks = []
    value = vmin
    while value <= vmax + 1e-9:
        yy = bottom - (value - vmin) / (vmax - vmin) * height
        _text(page, left - 26, yy + 3, ("%g" % value), size=8)
        ticks.append({"value": value, "y": yy})
        page.draw_line(pymupdf.Point(left, yy), pymupdf.Point(left + 3.5, yy), width=0.6)
        value += step
    axis_title = "Value (%s)" % y_unit if y_unit else "Value"
    page.insert_text((left - 34, top - 12), axis_title, fontsize=8, rotate=90, fontname="helv")
    if title:
        _text(page, left, top - 8, title, size=9)

    page.draw_rect(pymupdf.Rect(left, top, left + width, bottom), color=(0, 0, 0), width=0.9)

    n = len(categories)
    slot = width / float(max(1, n))
    bar_w = slot * 0.55
    bars = []
    for i, cat in enumerate(categories):
        cx = left + slot * (i + 0.5)
        x0 = cx - bar_w / 2.0
        x1 = cx + bar_w / 2.0
        _text(page, cx - 3.2, bottom + 11, cat, size=8)
        if missing and cat in missing:
            continue
        val = values[i]
        y0 = bottom - (val - vmin) / (vmax - vmin) * height
        page.draw_rect(pymupdf.Rect(x0, y0, x1, bottom), color=None, fill=colors[i])
        if value_labels:
            _text(page, cx - 6, y0 - 3, ("%g" % val), size=7.5)
        bars.append({"category": cat, "x0": x0, "x1": x1, "y0": y0, "y1": bottom,
                     "color": colors[i], "value": val})
    if legend:
        lx = left
        ly = bottom + 30
        labels = legend_labels or categories
        for label, color in zip(labels, colors[: len(labels)]):
            page.draw_rect(pymupdf.Rect(lx, ly - 6, lx + 8, ly + 2), color=None, fill=color)
            _text(page, lx + 11, ly + 1, label, size=7.5)
            lx += 26 + 4.6 * len(label)
    return {"frame": [left, top, left + width, bottom], "ticks": ticks,
            "bars": bars, "axis_title": axis_title}


COLORS = [(0.122, 0.467, 0.706), (0.890, 0.467, 0.122), (0.200, 0.627, 0.173)]

Y_UNIT = {"pass": "%", "unit": "s", "missing": "%", "direction": "%",
          "no_source": "%", "value_mismatch": "%"}
LEGEND = {"pass": ["A", "B", "C"], "unit": ["A", "B", "C"], "missing": ["A", "B"],
          "direction": ["A", "B", "C"], "no_source": ["A", "B", "C"],
          "value_mismatch": ["A", "B", "C"]}
BODY = {
    "pass": "Figure 1 shows B is higher than A.",
    "unit": "Figure 1 shows B is higher than A.",
    "missing": "Figure 1 compares groups A, B and C.",
    "direction": "Figure 1 shows B is higher than A.",
    "no_source": "Figure 1 shows B is higher than A.",
    "value_mismatch": "Figure 1 shows B is higher than A.",
}


def build_sample(path, kind="pass", source_csv=None):
    """Create one PDF sample. kind selects the scenario."""
    doc = pymupdf.open()
    page = doc.new_page(width=PAGE_W, height=PAGE_H)
    gt = {"kind": kind, "figures": []}

    if kind == "architecture":
        boxes = {
            "Frontend": pymupdf.Rect(90, 120, 210, 160),
            "Flask": pymupdf.Rect(250, 120, 350, 160),
            "Database": pymupdf.Rect(400, 120, 520, 160),
        }
        for name, rect in boxes.items():
            page.draw_rect(rect, color=(0, 0, 0), width=1.2)
            _text(page, rect.x0 + 8, rect.y0 + 26, name, size=9)
        page.draw_line(pymupdf.Point(210, 140), pymupdf.Point(250, 140),
                       color=(0, 0, 0), width=1.4)
        page.draw_line(pymupdf.Point(350, 140), pymupdf.Point(400, 140),
                       color=(0, 0, 0), width=1.4)
        page.draw_line(pymupdf.Point(244, 136), pymupdf.Point(250, 140), width=1.2)
        page.draw_line(pymupdf.Point(244, 144), pymupdf.Point(250, 140), width=1.2)
        page.draw_line(pymupdf.Point(394, 136), pymupdf.Point(400, 140), width=1.2)
        page.draw_line(pymupdf.Point(394, 144), pymupdf.Point(400, 140), width=1.2)
        page.insert_text((90, 210), "Fig. 6 System architecture", fontsize=9, fontname="helv")
        page.insert_text((90, 260),
                         "The frontend calls Flask, and Flask accesses the database.",
                         fontsize=10, fontname="helv")
        gt["figures"].append({"id": "fig-6-p1", "kind": "architecture",
                              "nodes": list(boxes.keys()),
                              "edges": [["Frontend", "Flask"], ["Flask", "Database"]]})
        doc.save(str(path))
        doc.close()
        return gt

    values = {"pass": [60, 85, 70], "unit": [600, 850, 700], "missing": [60, 85, 70],
              "direction": [85, 75, 70], "no_source": [60, 85, 70],
              "value_mismatch": [60, 80, 70]}[kind]
    vmax = {"unit": 1000}.get(kind, 100)
    step = {"unit": 200}.get(kind, 20)
    categories = ["A", "B", "C"]
    cats = categories[:2] if kind == "missing" else categories
    geom = _bar_chart(page, left=120, bottom=300, width=340, height=190,
                      values=values, vmin=0, vmax=vmax, step=step,
                      y_unit=Y_UNIT[kind], categories=cats, colors=COLORS,
                      legend=True, legend_labels=LEGEND[kind])
    page.insert_text((120, 356), "Fig. 1 Accuracy of groups A, B and C.", fontsize=9,
                     fontname="helv")
    page.insert_text((120, 392),
                     BODY[kind], fontsize=10, fontname="helv")
    gt["figures"].append({"id": "fig-1-p1", "kind": "bar",
                          "values": dict(zip(categories, values)),
                          "categories": categories, "unit": "%", "geometry": geom,
                          "source_csv": source_csv})
    doc.save(str(path))
    doc.close()
    return gt


SHEET_ROWS = [
    ["group", "accuracy (%)"],
    ["A", 60],
    ["B", 85],
    ["C", 70],
]


def write_csv(path, rows):
    import csv as _csv
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = _csv.writer(fh)
        for row in rows:
            writer.writerow(row)


def write_xlsx(path, rows, sheet="Results"):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    for row in rows:
        ws.append(row)
    wb.save(str(path))