"""ChartAudit command-line auditing engine.

Accuracy-first pipeline (see ``ai自动与进化方案.md`` §2):

1. **Locate** the target figure / sub-panel in the PDF using the existing
   ``backend.pdfdoc`` / ``backend.panels`` machinery (vector geometry, text,
   captions).  A raster-only fallback (``backend.rasterread``) handles pages
   that were flattened into a bitmap.
2. **Read** the bar height *independently* from the picture: vector geometry
   plus rendered pixels for vector PDFs, or pure raster for flattened pages.
   The read keeps an explicit uncertainty interval.
3. **Recompute** from the original XLSX with ``backend.sources``: sheet, cell
   range, filter, aggregate (direct / mean) and unit conversion.  Gold answers,
   recipes and reference mappings are *never* inputs to this step (they live
   only in the bench scorer).
4. **Decide** consistent / difference / review by comparing the read interval
   with the source tolerance interval.  Ambiguity is never force-paired.

Mapping policy
--------------
* ``--mapping`` is explicit and reported as such.
* A built-in ``profiles.json`` entry is used **only** when the SHA-256 of the
  input PDF (and, when declared, the source workbook) matches byte-for-byte.
  A new/unknown PDF can never inherit a paper-specific profile.
* Otherwise the engine infers a mapping only when several independent semantic
  anchors (figure number in sheet name, column header vs axis title/caption,
  unit agreement, row label) are present.  Ties and weak evidence -> ``review``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from backend import (chartread, config, panels, pdfdoc, profiles, rasterread,
                     sources)
from backend.util import (a1_range, fmt_num, normalize_label, normalize_unit,
                          parse_number, tolerance, unit_factor)

DECISION_ZH = {"consistent": "一致", "difference": "有差异",
               "review": "待复核", "no_source": "待复核（无源表）"}

# A read interval that only touches the tolerance boundary is a review, not a
# forced pass/fail (方案 §2.4).
BOUNDARY_MARGIN = 1e-9


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# --------------------------------------------------------------------------- #
# target parsing
# --------------------------------------------------------------------------- #

_TARGET_RE = re.compile(
    r"^\s*(?:fig(?:ure)?\.?|图)\s*([0-9]+(?:\.[0-9]+)?)"
    r"\s*(?:\(?\s*([a-zA-Z])\s*\)?|([a-zA-Z])(?=\b|[.:：、\-—]))?\s*$",
    re.IGNORECASE,
)


def parse_target(text):
    """Parse ``"Figure 2B"`` -> {figure:"2", subpanel:"B"}."""
    if not text or not str(text).strip():
        return None
    m = _TARGET_RE.match(str(text))
    if not m:
        return None
    return {"figure": str(m.group(1)), "subpanel": (m.group(2) or m.group(3) or "").upper() or None,
            "raw": str(text).strip()}


# --------------------------------------------------------------------------- #
# mapping profiles (hash-gated)
# --------------------------------------------------------------------------- #

@dataclass
class MappingEvidence:
    mode: str                    # explicit | profile_hash_exact | auto_inferred | none
    score: float = 0.0
    anchors: list = field(default_factory=list)
    candidates: list = field(default_factory=list)
    ambiguous: bool = False
    reasons: list = field(default_factory=list)
    profile_id: str | None = None
    spec: dict | None = None

    def to_dict(self):
        return {"mode": self.mode, "score": round(self.score, 4),
                "anchors": self.anchors, "candidates": self.candidates,
                "ambiguous": self.ambiguous, "reasons": self.reasons,
                "profile_id": self.profile_id,
                "spec": self.spec}


def _hash_gated_profiles(pdf_sha, source_sha, *, extra=None):
    """Profiles whose *declared* PDF hash matches the input byte-for-byte.

    A profile that declares no PDF hash, or whose hash differs, is never used
    automatically: a user-supplied new PDF must not inherit a paper-specific
    ROI / sheet / column mapping.
    """
    out = []
    for entry in profiles.load(extra):
        declared = entry.get("pdf_sha256")
        if not declared or str(declared).lower() != (pdf_sha or "").lower():
            continue
        src_declared = entry.get("source_sha256")
        if src_declared and str(src_declared).lower() != (source_sha or "").lower():
            continue
        out.append(entry)
    return out


def load_mapping_specs(path, *, explicit=False):
    """Read ``--mapping`` (JSON file or inline JSON) into sanitised specs."""
    if path is None:
        return []
    raw = str(path).strip()
    try:
        if raw.startswith("[") or raw.startswith("{"):
            data = json.loads(raw)
        else:
            data = json.loads(Path(raw).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("无法读取 --mapping: %s" % exc) from exc
    if isinstance(data, dict):
        data = data.get("profiles") or data.get("mappings") or [data]
    if not isinstance(data, list):
        raise ValueError("--mapping 必须是 JSON 数组或对象")
    specs = []
    for item in data:
        if not isinstance(item, dict):
            raise ValueError("mapping 条目必须是对象")
        clean = dict(item)
        clean["_explicit"] = True
        # Validate the fields the reader actually consumes, without dropping
        # any reviewable key (sheet/column/rows/aggregate/unit/filter/hash...).
        roi = clean.get("roi")
        if roi is not None:
            if not (isinstance(roi, list) and len(roi) == 4):
                raise ValueError("roi 必须是 [x0,y0,x1,y1]")
            try:
                clean["roi"] = [float(v) for v in roi]
            except (TypeError, ValueError) as exc:
                raise ValueError("roi 必须是数字") from exc
            if not all(0.0 <= v <= 1.0 for v in clean["roi"]):
                raise ValueError("roi 坐标必须在 0..1 之间")
            if clean["roi"][2] <= clean["roi"][0] or clean["roi"][3] <= clean["roi"][1]:
                raise ValueError("roi 必须满足 x1>x0 且 y1>y0")
        ticks = clean.get("axis_tick_values")
        if ticks is not None:
            if not (isinstance(ticks, list) and len(ticks) >= 2):
                raise ValueError("axis_tick_values 至少需要两个刻度值")
            clean["axis_tick_values"] = [float(v) for v in ticks]
        rows = clean.get("rows")
        if rows is not None:
            if not (isinstance(rows, list) and len(rows) == 2):
                raise ValueError("rows 必须是 [start, end]")
            clean["rows"] = [int(rows[0]), int(rows[1])]
            if clean["rows"][0] < 1 or clean["rows"][1] < clean["rows"][0]:
                raise ValueError("rows 必须满足 1 <= start <= end")
        if clean.get("page") is not None:
            clean["page"] = int(clean["page"])
        clean["bar_index"] = int(clean.get("bar_index") or 0)
        specs.append(clean)
    return specs


# --------------------------------------------------------------------------- #
# source recomputation (independent of any gold / recipe)
# --------------------------------------------------------------------------- #

@dataclass
class SourceResult:
    sheet: str
    range: str
    aggregate: str
    value: float
    n: int
    cells: list
    expected_n: int | None = None
    missing_cells: list = field(default_factory=list)
    unit: str | None = None
    filter: str | None = None
    factor: float = 1.0
    raw_values: list = field(default_factory=list)

    def to_dict(self):
        return {"sheet": self.sheet, "range": self.range,
                "aggregate": self.aggregate, "value": round(self.value, 6),
                "n": self.n, "expected_n": self.expected_n,
                "missing_cells": self.missing_cells, "cells": self.cells,
                "unit": self.unit, "filter": self.filter,
                "factor": self.factor,
                "raw_values": [round(float(v), 6) for v in self.raw_values]}


def _column_index(table, column):
    """Accept 'P', 'study_count' or a 0-based index."""
    if isinstance(column, int):
        return column
    text = str(column or "").strip()
    if text.isdigit():
        return int(text) - 1 if int(text) > 0 else 0
    from backend.util import col_letter
    text_upper = text.upper()
    for idx in range(max((len(r) for r in table.rows), default=0) + 2):
        if col_letter(idx).upper() == text_upper:
            return idx
    # match against the first header row's labels
    for row in table.rows[:12]:
        for idx, cell in enumerate(row):
            if isinstance(cell, str) and normalize_label(cell) == normalize_label(text):
                return idx
    return None


def _rows_for_filter(table, spec):
    """Resolve explicit rows / row-label filter to 0-based row indices."""
    rows = spec.get("rows")
    if rows:
        return list(range(int(rows[0]) - 1, int(rows[1]))), None
    label = spec.get("row_label") or spec.get("group") or spec.get("row_filter")
    if not label:
        return None, None
    headers = sources.detect_headers([table])
    if not headers:
        return None, None
    hits = sources.lookup_rows(headers[0], str(label))
    return hits or None, str(label)


def recompute_source(tables, spec, *, chart_unit=None):
    """Independently recompute the value from the original workbook cells."""
    if not tables:
        return None, "no_source_table"
    sheet = spec.get("sheet")
    table = None
    if sheet:
        table = next((t for t in tables if t.name == sheet), None)
        if table is None:
            table = next((t for t in tables if normalize_label(t.name) == normalize_label(sheet)), None)
    if table is None:
        if len(tables) > 1:
            return None, "ambiguous_sheet"
        table = tables[0]
    col = _column_index(table, spec.get("column"))
    if col is None:
        return None, "column_not_found"
    row_indices, filter_text = _rows_for_filter(table, spec)
    aggregate = str(spec.get("aggregate") or "mean").lower()
    if row_indices is None:
        # whole numeric column below its header (skip empty / non-numeric)
        headers = sources.detect_headers([table])
        start = headers[0].row_index + 1 if headers else 0
        row_indices = list(range(start, len(table.rows)))
    cells, values, missing = [], [], []
    for r in row_indices:
        cell = table.cell(r, col)
        a1 = cell.a1 if cell is not None else None
        if cell is None or cell.value is None or (isinstance(cell.value, str)
                                                  and not cell.value.strip()):
            missing.append(a1 or "?")
            continue
        num = parse_number(cell.value)
        if num is None:
            missing.append(a1)
            continue
        cells.append(a1)
        values.append(num)
    if not values:
        return None, "no_numeric_cells"
    if aggregate in ("direct", "first", "value"):
        value = values[0]
        used = cells[:1]
        raw = values[:1]
    elif aggregate == "sum":
        value = sum(values)
        used, raw = cells, values
    elif aggregate == "median":
        s = sorted(values)
        value = (s[len(s) // 2] if len(s) % 2 else (s[len(s) // 2 - 1] + s[len(s) // 2]) / 2)
        used, raw = cells, values
    elif aggregate == "count":
        value = float(len(values))
        used, raw = cells, values
    else:  # mean
        aggregate = "mean"
        value = sum(values) / len(values)
        used, raw = cells, values
    src_unit = spec.get("source_unit") or spec.get("unit")
    factor = 1.0
    if chart_unit and src_unit:
        f = unit_factor(src_unit, chart_unit)
        if f is None and normalize_unit(src_unit) != normalize_unit(chart_unit):
            return None, "unit_incompatible"
        factor = f if f is not None else 1.0
    elif chart_unit and not src_unit:
        factor = 1.0
    value = value * factor
    span = "" if not used else a1_range(min(int(re.search(r"\d+", c).group()) for c in used),
                                        max(int(re.search(r"\d+", c).group()) for c in used),
                                        col, col)
    expected_n = None
    if spec.get("rows"):
        expected_n = int(spec["rows"][1]) - int(spec["rows"][0]) + 1
    return SourceResult(sheet=table.name, range=span, aggregate=aggregate,
                        value=value, n=len(raw), cells=used, expected_n=expected_n,
                        missing_cells=missing, unit=src_unit or chart_unit,
                        filter=filter_text, factor=factor,
                        raw_values=raw), None


# --------------------------------------------------------------------------- #
# reading (independent digitization)
# --------------------------------------------------------------------------- #

@dataclass
class ReadResult:
    method: str
    value: float
    pixel_value: float | None
    uncertainty: float
    interval: tuple
    rect: list | None = None
    axis_ticks: list = field(default_factory=list)
    axis_residual: float | None = None
    axis_span: float = 0.0
    bar_count: int = 0
    reasons: list = field(default_factory=list)
    extras: dict = field(default_factory=dict)

    def to_dict(self):
        return {"method": self.method, "value": round(self.value, 4),
                "pixel_value": None if self.pixel_value is None else round(self.pixel_value, 4),
                "uncertainty": round(self.uncertainty, 4),
                "interval": [round(self.interval[0], 4), round(self.interval[1], 4)],
                "rect": [round(v, 2) for v in self.rect] if self.rect else None,
                "axis_ticks": self.axis_ticks,
                "axis_residual": None if self.axis_residual is None else round(self.axis_residual, 5),
                "axis_span": round(self.axis_span, 4),
                "bar_count": self.bar_count, "reasons": self.reasons,
                "extras": self.extras}


def use_ocr_ticks():
    """OCR axis labels only when explicitly enabled (default on)."""
    return os.environ.get("CHARTAUDIT_NO_OCR_TICKS", "") != "1"


def _ocr_axis_ticks(pdf_path, page_obj, roi):
    """Recognise numeric y-axis tick labels inside a page ROI (pixels only).

    Returns values ordered top -> bottom, or None when fewer than two coherent
    labels are found.  Used only when an explicit/profile mapping declares an
    ROI but no tick values (a flattened PDF has no text layer).
    """
    try:
        import numpy as np
        from backend.ocr_engine import _engine
        import pymupdf
        doc = pymupdf.open(pdf_path)
        try:
            page = doc.load_page(page_obj.number - 1)
            clip = pymupdf.Rect(*roi) & page.rect
            pix = page.get_pixmap(matrix=pymupdf.Matrix(4, 4), clip=clip,
                                  colorspace=pymupdf.csRGB, alpha=False)
            rgb = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
                pix.height, pix.width, pix.n)[:, :, :3]
            results = _engine()(np.ascontiguousarray(rgb[:, :, ::-1]))
            out = results[0] if isinstance(results, tuple) else results
        finally:
            doc.close()
    except Exception:
        return None
    found = []
    for box, text, conf in out or []:
        clean = str(text).strip().replace("-", "").strip()
        if not clean.replace(".", "", 1).isdigit() or float(conf) < 0.5:
            continue
        ys = [float(pt[1]) for pt in box]
        try:
            found.append((sum(ys) / len(ys), float(clean)))
        except ValueError:
            continue
    found.sort()
    # keep the largest arithmetic run (constant-ish spacing, monotonic values)
    best = []
    for start in range(len(found)):
        for sign in (1, -1):
            chain = [found[start]]
            for row, val in found[start + 1:]:
                gap = row - chain[-1][0]
                if gap < 8 or (val - chain[-1][1]) * sign < 0:
                    continue
                if len(chain) >= 2:
                    prev = chain[-1][0] - chain[-2][0]
                    if prev > 0 and abs(gap - prev) > 0.75 * prev:
                        continue
                chain.append((row, val))
            if len(chain) > len(best):
                best = chain
    # The paper's y-axis labels are drawn as vector glyphs; this ROI only
    # contains the panel's own "0" baseline labels and annotation text.  Widen
    # to the full page when the ROI yields no coherent value ladder.
    if len({round(v, 6) for _, v in best}) < 2:
        return _ocr_full_page_ladder(pdf_path, page_obj, roi)
    return [v for _, v in best] if len(best) >= 2 else None


def _ocr_full_page_ladder(pdf_path, page_obj, roi):
    """Find a numeric ladder in the full-page OCR boxes near the ROI's left."""
    try:
        import numpy as np
        from backend.ocr_engine import _engine
        import pymupdf
        doc = pymupdf.open(pdf_path)
        try:
            page = doc.load_page(page_obj.number - 1)
            pix = page.get_pixmap(matrix=pymupdf.Matrix(2, 2),
                                  colorspace=pymupdf.csRGB, alpha=False)
            rgb = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
                pix.height, pix.width, pix.n)[:, :, :3]
            results = _engine()(np.ascontiguousarray(rgb[:, :, ::-1]))
            out = results[0] if isinstance(results, tuple) else results
        finally:
            doc.close()
    except Exception:
        return None
    # page-point coordinates of the declared ROI (OCR ran at 2x)
    x_lo = min(roi[0], roi[2]) * 2
    x_hi = max(roi[0], roi[2]) * 2
    boxes = []
    for box, text, conf in out or []:
        clean = str(text).strip().replace("-", "").strip()
        if not clean.replace(".", "", 1).isdigit() or float(conf) < 0.5:
            continue
        xs = [float(pt[0]) for pt in box]
        ys = [float(pt[1]) for pt in box]
        cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
        # labels to the left of / inside the declared panel band
        if cx > x_hi + 60 or cx < x_lo - 220:
            continue
        boxes.append((cy, float(clean)))
    boxes.sort()
    # keep a monotonic, roughly arithmetic ladder with >=2 distinct values
    best = []
    for start in range(len(boxes)):
        for sign in (1, -1):
            chain = [boxes[start]]
            for row, val in boxes[start + 1:]:
                if row - chain[-1][0] < 8 or (val - chain[-1][1]) * sign < 0:
                    continue
                if len(chain) >= 2:
                    prev = chain[-1][0] - chain[-2][0]
                    if prev > 0 and abs((row - chain[-1][0]) - prev) > 0.75 * prev:
                        continue
                chain.append((row, val))
            if len(chain) > len(best):
                best = chain
    if len(best) >= 2 and len({round(v, 6) for _, v in best}) >= 2:
        values = [v for _, v in best]
        # A value ladder ending at 0 is a full 0..max percent axis.  A ladder
        # that stops at an intermediate tick (e.g. 100, 50) is incomplete;
        # appending the implied 0 gives the frame baseline its value without
        # guessing any bar height (that is still measured from pixels).
        if values[-1] > 0 and len(values) >= 2:
            step = abs(values[0] - values[-1]) / (len(values) - 1)
            if step > 0 and values[-1] / step <= 1.5:
                values.append(0.0)
        return values
    return None


def read_target(pdf_path, document, figure, page_obj, profile, *, target=None):
    """Read one bar from a figure with vector geometry, falling back to raster.

    Returns ``(ReadResult | None, reason)``.
    """
    roi = None
    ticks = None
    bar_index = 0
    if profile is not None:
        roi = profiles.to_page_rect(profile, page_obj) if all(
            0.0 <= float(v) <= 1.0 for v in profile["roi"]) else tuple(profile["roi"])
        ticks = profile.get("axis_tick_values")
        bar_index = int(profile.get("bar_index") or 0)

    # 1) vector + pixel reading via the existing read_region_bar --------------
    if profile is not None and not ticks and use_ocr_ticks():
        # For a flattened/bitmap-only page the numeric tick labels exist only
        # as pixels.  OCR the declared ROI once and use the recognised labels
        # purely for axis calibration (the bar top is still measured in pixels).
        ticks = _ocr_axis_ticks(str(pdf_path), page_obj, roi)
    if profile is not None and ticks:
        try:
            raw = chartread.read_region_bar(document, page_obj, roi, ticks, bar_index)
        except Exception as exc:
            raw = None
            vector_reason = "vector_read_failed:%s" % type(exc).__name__
        else:
            vector_reason = None
        if raw:
            value = float(raw["value"])
            pixel = raw.get("pixel_value")
            span = abs(max(ticks) - min(ticks)) if ticks else 100.0
            # uncertainty from the axis fit, a 1pt bar-top ambiguity and the
            # vector/pixel disagreement (never from the source value).
            uncert = (abs(raw["scale"]) * 0.6 + raw["residual"]
                      + (abs(float(pixel) - value) if pixel is not None else 0.0) * 0.25)
            uncert = max(uncert, 0.005 * span)
            return ReadResult(
                method="vector-geometry+raster-crosscheck", value=value,
                pixel_value=None if pixel is None else float(pixel),
                uncertainty=uncert, interval=(value - uncert, value + uncert),
                rect=list(raw["rect"]),
                axis_ticks=[round(t, 2) for t in raw["major_ticks"]],
                axis_residual=float(raw["residual"]),
                axis_span=span,
                bar_count=int(raw["bar_count"]),
                extras={"axis_kind": raw["axis_kind"], "axis_x": raw["axis_x"],
                        "baseline": raw["baseline"], "tick_values": raw["tick_values"],
                        "scale": raw["scale"], "intercept": raw["intercept"]}), None
    else:
        vector_reason = "no_profile"

    # 2) pure raster fallback (flattened PDF / bitmap-only figure) -----------
    # Only use the profile's tick values for *axis calibration*; the bar top is
    # still located from pixels.  When no profile exists, OCR the tick labels.
    try:
        raster = rasterread.read_pdf_page(
            pdf_path, figure.page, roi=roi, tick_values=ticks,
            use_ocr=not bool(ticks), zoom=4.0)
    except Exception as exc:
        raster = {"ok": False, "reason": "raster_exception:%s" % type(exc).__name__}
    if not raster.get("ok"):
        return None, "raster:%s; vector:%s" % (raster.get("reason"), vector_reason)
    bars = raster["bars"]
    if not bars:
        return None, "raster:no_bars"
    idx = bar_index if 0 <= bar_index < len(bars) else 0
    bar = bars[idx]
    if bar.get("value") is None:
        return None, "raster:no_value"
    value = float(bar["value"])
    alt = bar.get("alt_value")
    uncert = float(raster["uncertainty"])
    if alt is not None:
        uncert += abs(float(alt) - value) * 0.5
    # A raster-only read that had to *estimate* the tick rows from the frame
    # geometry (rather than detecting short tick strokes) has a much wider
    # calibration uncertainty.  Report it honestly instead of pretending the
    # read is precise.
    if raster.get("tick_rows_estimated"):
        uncert = max(uncert, 0.04 * abs(max(raster["axis"]["tick_values"])
                                        - min(raster["axis"]["tick_values"])))
    # A raster-only read taken from a low-resolution render (a flattened PDF
    # whose thin strokes disappear at higher zoom) carries a wider honest
    # uncertainty than a native vector+4x pixel cross-check.
    if (raster.get("zoom") or 4.0) < 3.0:
        uncert = max(uncert, 0.03 * abs(
            max(raster["axis"]["tick_values"])
            - min(raster["axis"]["tick_values"])))
    return ReadResult(
        method="raster-only", value=value,
        pixel_value=float(alt) if alt is not None else None,
        uncertainty=uncert, interval=(value - uncert, value + uncert),
        rect=bar["rect"], axis_ticks=raster["axis"]["tick_values"],
        axis_residual=raster["axis"]["residual"],
        axis_span=abs(max(raster["axis"]["tick_values"])
                      - min(raster["axis"]["tick_values"])),
        bar_count=len(bars),
        reasons=["页面为纯位图/flattened PDF：使用仅像素读图策略"],
        extras={"frame": raster["frame"], "ocr_used": raster.get("ocr_used"),
                "zoom": raster.get("zoom")}), None


def read_chart_auto(document, page_obj, figure):
    """Whole-figure vector bar reading for the fully-automatic path."""
    try:
        model = chartread.read_chart(document, page_obj, figure)
    except Exception:
        return None
    if model is None or not model.bars or model.y_axis is None or model.y_axis.scale is None:
        return None
    span = (max(t.value for t in model.y_axis.ticks)
            - min(t.value for t in model.y_axis.ticks))
    bars = []
    for bar in model.bars:
        if bar.value is None:
            continue
        uncert = (abs(model.y_axis.scale) * 0.8 + (model.y_axis.fit_error or 0.0)
                  + (bar.pixel_delta or 0.0) * 0.25)
        uncert = max(uncert, 0.005 * abs(span))
        bars.append({
            "label": bar.category or bar.series or ("bar%d" % (len(bars) + 1)),
            "value": round(float(bar.value), 4),
            "pixel_value": None if bar.pixel_value is None else round(float(bar.pixel_value), 4),
            "uncertainty": round(uncert, 4),
            "interval": [round(float(bar.value) - uncert, 4),
                         round(float(bar.value) + uncert, 4)],
            "rect": [round(v, 2) for v in bar.rect],
            "unit": model.y_axis.unit,
            "axis_name": model.y_axis.name,
            "label_text": bar.label_text,
        })
    return {"bars": bars, "tick_labels": model.tick_labels,
            "unit": model.y_axis.unit, "axis_name": model.y_axis.name,
            "reliability": model.reliability, "reasons": list(model.reasons)}


# --------------------------------------------------------------------------- #
# semantic auto-mapping (no gold / recipe input)
# --------------------------------------------------------------------------- #

def _sheet_figure_score(sheet_name, figure_number):
    name = str(sheet_name or "")
    m = re.search(r"(?:figure|fig|图)\s*0*%s(?![0-9])" % re.escape(str(figure_number)),
                  name, re.IGNORECASE)
    if m:
        return 1.0
    if re.search(r"0*%s(?![0-9])" % re.escape(str(figure_number)), name):
        return 0.35
    return 0.0


def infer_mapping(tables, *, figure_number, axis_name, chart_unit, caption,
                  category=None, min_score=2.0):
    """Propose sheet/column/range specs using *semantic metadata only*.

    Anchors (each independently verifiable):
      * sheet name contains the figure number                      (+1.0)
      * column header shares tokens with axis title / caption     (+1.0)
      * unit declared in header matches the chart's unit          (+0.5)
      * a row label matches the target category                   (+1.0)
      * numeric column with a plausible value range               (+0.25)

    A proposal needs ``min_score`` AND must beat the runner-up by 0.75, else the
    pair is marked ``ambiguous`` and no numeric conclusion is emitted.
    """
    if not tables:
        return MappingEvidence(mode="none", reasons=["缺少源表"])
    proposals = []
    headers_all = sources.detect_headers(tables)
    hint = " ".join(filter(None, [str(axis_name or ""), str(caption or "")]))
    hint_tokens = set(_tokens(hint))
    for table in tables:
        sheet_score = _sheet_figure_score(table.name, figure_number)
        header = next((h for h in headers_all if h.table.name == table.name), None)
        numeric_cols, _text = sources.header_columns(header) if header else ([], [])
        if not numeric_cols:
            numeric_cols = _numeric_columns(table)
        for col in numeric_cols:
            label = ""
            if header and col < len(header.labels):
                label = str(header.labels[col] or "")
            col_tokens = set(_tokens(label))
            overlap = len(col_tokens & hint_tokens)
            anchors, score = [], 0.0
            if sheet_score >= 1.0:
                anchors.append("工作表名「%s」含图号 %s" % (table.name, figure_number))
                score += 1.0
            elif sheet_score > 0:
                anchors.append("工作表名含数字 %s（弱证据）" % figure_number)
                score += sheet_score
            if overlap:
                anchors.append("列表头「%s」与纵轴/图注共有词 %s" % (label, ", ".join(sorted(col_tokens & hint_tokens))))
                score += 1.0
            header_unit = None
            if header:
                from backend.util import parse_label_unit
                header_unit = parse_label_unit(label)[1]
            if header_unit and chart_unit and normalize_unit(header_unit) == normalize_unit(chart_unit):
                anchors.append("列表头单位 %s 与图上单位 %s 一致" % (header_unit, chart_unit))
                score += 0.5
            cat_rows = None
            if category:
                hits = sources.lookup_rows(header, category) if header else []
                if hits:
                    anchors.append("源表存在与类别「%s」匹配的行（%d 行）" % (category, len(hits)))
                    score += 1.0
                    cat_rows = [r + 1 for r in hits]
            spec = {"sheet": table.name, "column": label or None,
                    "aggregate": "direct" if (cat_rows and len(cat_rows) == 1) else "mean",
                    "rows": [min(cat_rows), max(cat_rows)] if cat_rows else None,
                    "source_unit": header_unit, "unit": chart_unit}
            spec = {k: v for k, v in spec.items() if v is not None}
            proposals.append({"score": round(score, 4), "anchors": anchors,
                              "spec": spec, "sheet": table.name, "column": label})
    proposals.sort(key=lambda p: p["score"], reverse=True)
    if not proposals:
        return MappingEvidence(mode="none", reasons=["源表没有可识别的数值列"])
    best = proposals[0]
    runner = proposals[1]["score"] if len(proposals) > 1 else -1.0
    ambiguous = best["score"] < min_score or (best["score"] - runner) < 0.75
    ev = MappingEvidence(mode="auto_inferred", score=best["score"],
                         anchors=best["anchors"], candidates=proposals[:5],
                         ambiguous=ambiguous, spec=best["spec"] if not ambiguous else None)
    if ambiguous:
        ev.reasons.append("自动映射语义证据不足或存在近似并列候选（最高 %.2f，次高 %.2f），"
                          "不强行配对" % (best["score"], runner))
    return ev


def _tokens(text):
    return [t for t in re.findall(r"[a-zA-Z]{3,}|\d+(?:\.\d+)?|[\u4e00-\u9fff]{2,}",
                                  str(text or "").lower())]


def _numeric_columns(table):
    out = []
    width = max((len(r) for r in table.rows), default=0)
    for col in range(width):
        vals = [r[col] for r in table.rows[:200] if col < len(r) and r[col] is not None]
        if vals and sum(1 for v in vals if parse_number(v) is not None) >= 0.6 * len(vals):
            out.append(col)
    return out


# --------------------------------------------------------------------------- #
# decision
# --------------------------------------------------------------------------- #

def decide(read: ReadResult, source: SourceResult, *, chart_unit=None,
           source_unit=None, missing_observations=False):
    """Interval-based decision (方案 §2.4). Returns (decision, reason, details)."""
    if missing_observations:
        return ("review",
                "源表声明的观测区间存在 %d 个空单元格（应有 %d 个，实得 %d 个）："
                "无法在不推测缺失值的前提下独立复算，因此保留待复核。"
                % (len(source.missing_cells), source.expected_n or source.n, source.n),
                {"missing_observations": True})
    if chart_unit and source_unit and normalize_unit(chart_unit) != normalize_unit(source_unit):
        f = unit_factor(source_unit, chart_unit)
        if f is None:
            return ("review",
                    "图上单位 %s 与源表单位 %s 无法可靠换算，待复核。"
                    % (chart_unit, source_unit), {"unit_mismatch": True})
    # Allowed band: source value ± (display/precision tolerance + read error).
    axis_span = float(getattr(read, "axis_span", 0.0) or 0.0)
    src_tol = tolerance(axis_span, source.value) + read.uncertainty
    lo, hi = source.value - src_tol, source.value + src_tol
    rlo, rhi = read.interval
    if rhi < lo - BOUNDARY_MARGIN or rlo > hi + BOUNDARY_MARGIN:
        return ("difference",
                "图上读数区间 [%s, %s] 与源表复算允许区间 [%s, %s] 完全分离，"
                "判定有差异。" % (fmt_num(rlo), fmt_num(rhi), fmt_num(lo), fmt_num(hi)),
                {"source_tolerance": src_tol})
    if rlo >= lo - BOUNDARY_MARGIN and rhi <= hi + BOUNDARY_MARGIN:
        return ("consistent",
                "图上读数区间 [%s, %s] 完全落入源表复算允许区间 [%s, %s]，判定一致。"
                % (fmt_num(rlo), fmt_num(rhi), fmt_num(lo), fmt_num(hi)),
                {"source_tolerance": src_tol})
    return ("review",
            "图上读数区间 [%s, %s] 与源表允许区间 [%s, %s] 在边界交叠，"
            "证据不足以判定一致或有差异，保留待复核。"
            % (fmt_num(rlo), fmt_num(rhi), fmt_num(lo), fmt_num(hi)),
            {"source_tolerance": src_tol, "boundary_overlap": True})


# --------------------------------------------------------------------------- #
# audit orchestration
# --------------------------------------------------------------------------- #

def _figure_matches(figure, target):
    if target is None:
        return True
    if str(figure.number) != str(target["figure"]):
        return False
    if target.get("subpanel") and figure.sub and figure.sub.upper() != target["subpanel"]:
        return False
    return True


def _profile_for_figure(profiles_list, pdf_sha, source_sha, figure, target):
    for p in profiles_list:
        if p.get("figure_number") and str(p["figure_number"]) != str(figure.number):
            continue
        if p.get("page") and int(p["page"]) != int(figure.page):
            continue
        if target and target.get("subpanel") and p.get("caption_sub"):
            if str(p["caption_sub"]).upper() != target["subpanel"]:
                continue
        return p
    return None


def _item(item_id, *, decision, reason, target_info, read, source, mapping,
          unit, evidence, ambiguous=False, ambiguity_reasons=None, extras=None,
          figure=None):
    item = {
        "item_id": item_id,
        "decision": decision,
        "decision_zh": DECISION_ZH.get(decision, decision),
        "decision_reason": reason,
        "target": target_info,
        "read_uncertainty": read.to_dict() if isinstance(read, ReadResult) else read,
        "figure_subpanel": {
            "figure": target_info.get("figure"),
            "subpanel": target_info.get("subpanel"),
            "page": target_info.get("page"),
            "caption": (figure.caption[:300] if figure is not None else None),
        },
        "unit": unit,
        "source": source.to_dict() if isinstance(source, SourceResult) else source,
        "mapping": mapping.to_dict() if isinstance(mapping, MappingEvidence) else mapping,
        "evidence_anchors": evidence,
        "ambiguous": bool(ambiguous),
        "ambiguity_reasons": ambiguity_reasons or [],
        "extras": extras or {},
    }
    return item


def _pdf_anchor(document, page_number, rect, label):
    page = document.page(page_number)
    size = (page.width, page.height) if page else (1.0, 1.0)
    return {"kind": "pdf_rect", "page": int(page_number),
            "rect": [round(v, 2) for v in rect],
            "rect_normalized": pdfdoc.rect_normalized(rect, size),
            "label": label}


def _source_anchor(source: SourceResult):
    return {"kind": "source_cells", "sheet": source.sheet,
            "range": source.range, "cells": source.cells[:8],
            "aggregate": source.aggregate, "label": "%s!%s" % (source.sheet, source.range)}


def audit(pdf_path, source_path, *, out_dir=None, target=None, mapping_path=None,
          emit_images=True):
    """Run one audit.  Returns the full report dict (also written by ``report``)."""
    pdf_path = Path(pdf_path)
    source_path = Path(source_path) if source_path else None
    if not pdf_path.is_file():
        raise FileNotFoundError("PDF 不存在: %s" % pdf_path)
    if source_path is not None and not source_path.is_file():
        raise FileNotFoundError("源表不存在: %s" % source_path)
    pdf_sha = sha256_file(pdf_path)
    source_sha = sha256_file(source_path) if source_path else None

    document = pdfdoc.load_document(str(pdf_path))
    tables = []
    source_error = None
    if source_path is not None and source_path.is_file():
        try:
            tables = sources.load_source(source_path.read_bytes(), source_path.name)
        except sources.SourceError as exc:
            source_error = str(exc)
    elif source_path is not None:
        source_error = "源表文件不存在"

    parsed_target = parse_target(target)
    explicit_specs = load_mapping_specs(mapping_path, explicit=True) if mapping_path else []
    hash_profiles = _hash_gated_profiles(pdf_sha, source_sha)

    items, notes = [], []

    def add_note(text):
        notes.append(text)

    # ---- explicit --mapping wins -------------------------------------------
    if explicit_specs:
        for i, spec in enumerate(explicit_specs, 1):
            figure_number = spec.get("figure_number") or (parsed_target or {}).get("figure") or ""
            candidates = [f for f in document.figures
                          if _figure_matches(f, {"figure": figure_number,
                                                 "subpanel": (parsed_target or {}).get("subpanel")}
                                             if figure_number else None)] or list(document.figures)
            if not candidates:
                # A flattened / caption-less PDF has no locatable figure
                # objects, but an explicit --mapping still names the page.
                # Synthesise a minimal figure record so the *reader* can work
                # from the declared ROI; the mapping (not a guessed caption)
                # is the sole source of figure identity here.
                page_no = int(spec.get("page") or 1)
                page_obj = document.page(page_no)
                if page_obj is None:
                    raise ValueError("显式映射的页码 %d 不在 PDF 中" % page_no)
                candidates = [pdfdoc.Figure(
                    id="explicit-p%d" % page_no, page=page_no,
                    number=figure_number or "?", sub="", caption="(显式映射，无图注)",
                    caption_rect=(0, 0, 0, 0), caption_line=0,
                    rect=(0, 0, page_obj.width, page_obj.height),
                    layout="unknown")]
            figure = candidates[0]
            page_obj = document.page(figure.page)
            # explicit mapping is a spec, not a profile: turn it into a profile-
            # like dict for read_target (roi/ticks/bar_index) when supplied.
            read_spec = dict(spec)
            read, read_reason = read_target(str(pdf_path), document, figure, page_obj,
                                            read_spec if read_spec.get("roi") else None,
                                            target=parsed_target)
            item = _explicit_item(items, i, spec, figure, document, tables, read,
                                  read_reason, parsed_target, add_note)
            items.append(item)
        return _report(pdf_path, source_path, pdf_sha, source_sha, document, tables,
                       items, notes, source_error, out_dir, emit_images,
                       target=parsed_target, mapping_mode="explicit")

    # ---- per-figure audit ---------------------------------------------------
    figures = [f for f in document.figures if _figure_matches(f, parsed_target)]
    if not figures:
        add_note("未找到与 --target 匹配的图，保留待复核清单")
        items.append(_review_item("i001", "未定位到目标图",
                                  "PDF 中没有可定位的图注/图形区域与 --target 匹配，"
                                  "无法开始数值核对。", {"figure": (parsed_target or {}).get("figure"),
                                                        "subpanel": (parsed_target or {}).get("subpanel"),
                                                        "page": None},
                                  reason_kind="figure_not_located"))
        return _report(pdf_path, source_path, pdf_sha, source_sha, document, tables,
                       items, notes, source_error, out_dir, emit_images,
                       target=parsed_target, mapping_mode="auto")

    for fig_index, figure in enumerate(figures):
        page_obj = document.page(figure.page)
        matched = _profile_for_figure(hash_profiles, pdf_sha, source_sha, figure,
                                      parsed_target)
        if matched is not None:
            items.append(_profile_item(fig_index, figure, document, page_obj,
                                       pdf_path, tables, matched, parsed_target,
                                       add_note))
            continue
        items.extend(_auto_figure_items(fig_index, figure, document, page_obj,
                                         pdf_path, tables, parsed_target, add_note,
                                         source_sha))
    return _report(pdf_path, source_path, pdf_sha, source_sha, document, tables,
                   items, notes, source_error, out_dir, emit_images,
                   target=parsed_target, mapping_mode="auto")


def _profile_item(index, figure, document, page_obj, pdf_path, tables, profile,
                  target, add_note):
    item_id = "i%03d" % (index + 1)
    target_info = {"figure": str(figure.number),
                   "subpanel": (profile.get("caption_sub") or (target or {}).get("subpanel")),
                   "page": int(figure.page),
                   "category": profile.get("group_label") or profile.get("group"),
                   "specified_by": "profile_hash_exact"}
    read, read_reason = read_target(str(pdf_path), document, figure, page_obj, profile,
                                    target=target)
    mapping = MappingEvidence(mode="profile_hash_exact",
                              anchors=["输入 PDF 的 SHA-256 与内置 profile 声明值完全一致",
                                       "源表工作表与列、行区间由该论文的可审核映射声明"],
                              profile_id=profile.get("id"),
                              spec=_public_spec(profile), score=5.0)
    unit = {"chart": profile.get("unit"), "source": profile.get("unit"),
            "factor": 1.0, "aligned": True}
    evidence = [_pdf_anchor(document, figure.page,
                            profiles.to_page_rect(profile, page_obj),
                            "子图 %s ROI" % (profile.get("caption_sub") or ""))]
    if read is not None:
        evidence.append(_pdf_anchor(document, figure.page, read.rect, "目标柱柱顶"))
    if read is None:
        return _review_item(item_id, "子图读数失败",
                            "按 hash 匹配的 profile 与纯位图/纯矢量策略均未能独立读出柱高（%s）；"
                            "不给出任何数值结论。" % read_reason, target_info,
                            read=None, source=None, mapping=mapping, unit=unit,
                            evidence=evidence, reason_kind="read_failed")
    source, src_reason = recompute_source(tables, profile, chart_unit=unit["chart"])
    if source is None:
        return _review_item(item_id, "源表复算失败",
                            "源表无法按映射独立复算（%s），待复核。" % src_reason,
                            target_info, read=read, source=None, mapping=mapping,
                            unit=unit, evidence=evidence, reason_kind="source_failed")
    evidence.append(_source_anchor(source))
    missing = bool(source.expected_n and source.n < source.expected_n)
    decision, reason, dd = decide(read, source, chart_unit=unit["chart"],
                                  source_unit=source.unit,
                                  missing_observations=missing)
    add_note("图 %s 子图 %s：%s（图上 %s，源表 %s）" % (
        figure.number, target_info["subpanel"] or "", DECISION_ZH[decision],
        fmt_num(read.value), fmt_num(source.value)))
    return _item(item_id, decision=decision, reason=reason, target_info=target_info,
                 read=read, source=source, mapping=mapping, unit=unit,
                 evidence=evidence, extras={"profile_id": profile.get("id"),
                                            **dd}, figure=figure)


def _public_spec(profile):
    keys = ("sheet", "column", "rows", "unit", "aggregate", "caption_sub",
            "figure_number", "page", "roi", "axis_tick_values", "bar_index", "note")
    return {k: profile.get(k) for k in keys if profile.get(k) is not None}


def _auto_figure_items(index, figure, document, page_obj, pdf_path, tables,
                       target, add_note, source_sha):
    """Fully automatic path: read the figure, infer mapping, decide per bar."""
    item_id = "i%03d" % (index + 1)
    target_info = {"figure": str(figure.number),
                   "subpanel": (target or {}).get("subpanel") or (figure.sub.upper() or None),
                   "page": int(figure.page), "category": None,
                   "specified_by": "auto" if target is None else "target"}
    panel_list = []
    try:
        panel_list = panels.build_panels(page_obj, figure.rect)
    except Exception:
        panel_list = []
    model = read_chart_auto(document, page_obj, figure)
    if model is None:
        # true raster-only attempt at the whole figure
        try:
            r = rasterread.read_pdf_page(str(pdf_path), figure.page,
                                         roi=figure.rect, tick_values=None,
                                         use_ocr=True, zoom=3.0)
        except Exception:
            r = {"ok": False}
        if not r.get("ok"):
            return [_review_item(
                item_id, "图 %s 无法独立读数" % figure.number,
                "未找到 hash 完全匹配的可审核映射，且图形既非可读矢量柱图，"
                "纯位图读数也未标定成功（%s）；不强行配对。" % r.get("reason", "unknown"),
                target_info, mapping=MappingEvidence(mode="none",
                    reasons=["无 hash 完全匹配的 profile；自动读图失败"]),
                evidence=[_pdf_anchor(document, figure.page, figure.rect, "图形区域")],
                reason_kind="read_failed")]
        bars = [{"label": "bar%d" % (i + 1), "value": b["value"],
                 "pixel_value": b.get("alt_value"),
                 "uncertainty": r["uncertainty"],
                 "interval": [b["value"] - r["uncertainty"], b["value"] + r["uncertainty"]],
                 "rect": b["rect"], "unit": None, "axis_name": None,
                 "label_text": None} for i, b in enumerate(r["bars"])]
        model = {"bars": bars, "tick_labels": r["axis"]["tick_values"],
                 "unit": None, "axis_name": None, "reliability": "ok",
                 "reasons": ["纯位图读图（OCR 刻度）"], "panel_count": len(panel_list)}
    else:
        model["panel_count"] = len(panel_list)

    if not tables:
        return [_review_item(
            item_id, "图 %s 缺少源表" % figure.number,
            "已独立读出 %d 根柱子，但未提供 XLSX/CSV 源表，无法执行源数据复算。"
            % len(model["bars"]), target_info,
            read={"method": "auto", "bars": model["bars"]},
            evidence=[_pdf_anchor(document, figure.page, figure.rect, "图形区域")],
            reason_kind="no_source")]

    mapping = infer_mapping(tables, figure_number=str(figure.number),
                            axis_name=model.get("axis_name"),
                            chart_unit=model.get("unit"), caption=figure.caption,
                            category=None)
    if mapping.ambiguous or mapping.spec is None:
        return [_review_item(
            item_id, "图 %s 映射歧义" % figure.number,
            "已独立读出 %d 根柱子，但自动映射证据不足/存在并列候选；"
            "为避免数值接近却配错工作表，保留待复核。" % len(model["bars"]),
            target_info, read={"method": "auto", "bars": model["bars"]},
            mapping=mapping,
            evidence=[_pdf_anchor(document, figure.page, figure.rect, "图形区域")],
            ambiguous=True, ambiguity_reasons=mapping.reasons,
            reason_kind="mapping_ambiguous")]
    source, src_reason = recompute_source(tables, mapping.spec,
                                          chart_unit=model.get("unit"))
    if source is None:
        return [_review_item(
            item_id, "图 %s 源表复算失败" % figure.number,
            "自动映射已选定 %s，但按该映射无法独立复算（%s），待复核。"
            % (mapping.spec.get("sheet"), src_reason), target_info,
            read={"method": "auto", "bars": model["bars"]}, mapping=mapping,
            reason_kind="source_failed")]
    unit = {"chart": model.get("unit"), "source": source.unit,
            "factor": source.factor, "aligned": True}
    evidence = [_pdf_anchor(document, figure.page, figure.rect, "图形区域"),
                _source_anchor(source)]
    # Compare every bar whose read interval can be tested against one source
    # aggregate.  A single aggregate cannot validate several distinct bars, so
    # when the figure has >1 bar and no per-bar row filter, report review.
    bars = model["bars"]
    if len(bars) > 1 and not mapping.spec.get("rows"):
        return [_review_item(
            item_id, "图 %s 多柱与单一汇总值对应不清" % figure.number,
            "图中读到 %d 根柱子，自动映射只给出一个汇总口径 %s=%s；"
            "缺少逐柱类别与源表行的可证对应，不强行把汇总值配给某根柱。"
            % (len(bars), source.range, fmt_num(source.value)), target_info,
            read={"method": "auto", "bars": bars}, source=source, mapping=mapping,
            unit=unit, evidence=evidence, ambiguous=True,
            ambiguity_reasons=["多柱与单一源表汇总值之间没有可证的一一对应"],
            reason_kind="mapping_ambiguous")]
    out = []
    for j, bar in enumerate(bars[:1] if len(bars) > 1 else bars):
        rr = ReadResult(method=bar.get("method") or "auto",
                        value=float(bar["value"]),
                        pixel_value=bar.get("pixel_value"),
                        uncertainty=float(bar["uncertainty"]),
                        interval=tuple(bar["interval"]), rect=bar.get("rect"),
                        axis_ticks=model.get("tick_labels") or [],
                        bar_count=len(bars))
        decision, reason, dd = decide(rr, source, chart_unit=unit["chart"],
                                      source_unit=source.unit,
                                      missing_observations=bool(
                                          source.expected_n and source.n < source.expected_n))
        this_id = item_id if j == 0 else "%s-%d" % (item_id, j + 1)
        ti = dict(target_info)
        ti["category"] = bar.get("label")
        add_note("图 %s：%s（图上 %s，源表 %s）" % (
            figure.number, DECISION_ZH[decision], fmt_num(rr.value), fmt_num(source.value)))
        out.append(_item(this_id, decision=decision, reason=reason, target_info=ti,
                         read=rr, source=source, mapping=mapping, unit=unit,
                         evidence=evidence, extras=dd, figure=figure))
    return out


def _explicit_item(items, i, spec, figure, document, tables, read, read_reason,
                   target, add_note):
    item_id = "i%03d" % i
    target_info = {"figure": spec.get("figure_number") or str(figure.number),
                   "subpanel": spec.get("caption_sub") or (target or {}).get("subpanel"),
                   "page": int(spec.get("page") or figure.page),
                   "category": spec.get("group_label") or spec.get("group"),
                   "specified_by": "explicit"}
    mapping = MappingEvidence(mode="explicit", score=5.0,
                              anchors=["用户通过 --mapping 显式指定工作表/列/行/口径"],
                              spec=_public_spec(spec))
    unit = {"chart": spec.get("unit"), "source": spec.get("source_unit") or spec.get("unit"),
            "factor": 1.0, "aligned": True}
    evidence = [_pdf_anchor(document, figure.page, figure.rect, "图形区域")]
    if read is None:
        return _review_item(item_id, "显式映射读数失败",
                            "显式 ROI/刻度下未能独立读出柱高（%s），待复核。" % read_reason,
                            target_info, mapping=mapping, unit=unit,
                            evidence=evidence, reason_kind="read_failed")
    evidence.append(_pdf_anchor(document, figure.page, read.rect, "目标柱柱顶"))
    source, src_reason = recompute_source(tables, spec, chart_unit=unit["chart"])
    if source is None:
        return _review_item(item_id, "显式映射源表复算失败",
                            "按显式映射无法独立复算（%s），待复核。" % src_reason,
                            target_info, read=read, mapping=mapping, unit=unit,
                            evidence=evidence, reason_kind="source_failed")
    evidence.append(_source_anchor(source))
    missing = bool(source.expected_n and source.n < source.expected_n)
    decision, reason, dd = decide(read, source, chart_unit=unit["chart"],
                                  source_unit=source.unit,
                                  missing_observations=missing)
    add_note("显式映射：%s（图上 %s，源表 %s）" % (
        DECISION_ZH[decision], fmt_num(read.value), fmt_num(source.value)))
    return _item(item_id, decision=decision, reason=reason, target_info=target_info,
                 read=read, source=source, mapping=mapping, unit=unit,
                 evidence=evidence, extras=dd, figure=figure)


def _review_item(item_id, title, reason, target_info, *, read=None, source=None,
                 mapping=None, unit=None, evidence=None, ambiguous=False,
                 ambiguity_reasons=None, reason_kind=None):
    return {
        "item_id": item_id,
        "decision": "review",
        "decision_zh": DECISION_ZH["review"],
        "decision_reason": reason,
        "title": title,
        "target": target_info,
        "read_uncertainty": read.to_dict() if isinstance(read, ReadResult) else (read or {}),
        "figure_subpanel": {"figure": (target_info or {}).get("figure"),
                            "subpanel": (target_info or {}).get("subpanel"),
                            "page": (target_info or {}).get("page")},
        "unit": unit or {"chart": None, "source": None, "factor": 1.0, "aligned": False},
        "source": source.to_dict() if isinstance(source, SourceResult) else (source or {}),
        "mapping": (mapping.to_dict() if isinstance(mapping, MappingEvidence)
                    else (mapping or MappingEvidence(mode="none").to_dict())),
        "evidence_anchors": evidence or [],
        "ambiguous": ambiguous,
        "ambiguity_reasons": ambiguity_reasons or [],
        "extras": {"reason_kind": reason_kind},
    }


def _report(pdf_path, source_path, pdf_sha, source_sha, document, tables, items,
            notes, source_error, out_dir, emit_images, *, target, mapping_mode):
    counts = {}
    for item in items:
        counts[item["decision"]] = counts.get(item["decision"], 0) + 1
    return {
        "format": "chartaudit.cli.report", "version": 1,
        "inputs": {"pdf": str(pdf_path), "pdf_sha256": pdf_sha,
                   "source": str(source_path) if source_path else None,
                   "source_sha256": source_sha,
                   "source_sheets": [t.name for t in tables],
                   "source_error": source_error},
        "target": target,
        "mapping_mode": mapping_mode,
        "document": {"page_count": document.page_count,
                     "figure_count": len(document.figures),
                     "figures": [{"id": f.id, "number": f.number, "page": f.page,
                                  "sub": f.sub, "caption": f.caption[:200]}
                                 for f in document.figures]},
        "summary": {"items": len(items), "counts": counts,
                    "notes": notes},
        "items": items,
        "_out_dir": str(out_dir) if out_dir else None,
        "_emit_images": bool(emit_images),
    }
