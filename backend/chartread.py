"""Read a vertical bar chart straight from the page geometry.

Two independent readings are produced for every bar:

* vector geometry - the filled rectangles reported by the PDF content stream;
* raster pixels   - the rendered page bitmap, sampled inside the bar.

Ticks come from the text spans, the scale is fitted over every readable tick,
and each read keeps the page-space rectangle it came from so the report can
highlight it in the original PDF.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

import pymupdf

from .pdfdoc import CAPTION_RE, TABLE_CAPTION_RE
from .util import nfkc, parse_label_unit, parse_number

SCALE_TOL = 2.0
COLOR_TOL = 0.07


def _dist(a, b):
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]), abs(a[2] - b[2]))


def color_key(rgb):
    """Coarse colour name, used for human-readable evidence."""
    if rgb is None:
        return "none"
    r, g, b = rgb
    mx, mn = max(r, g, b), min(r, g, b)
    if mx - mn < 0.10:
        if mx > 0.92:
            return "white"
        if mx < 0.30:
            return "black"
        return "gray"
    if b >= max(r, g):
        if r > 0.55 and g < 0.55:
            return "purple"
        if g > 0.60 and r < 0.40:
            return "cyan"
        return "blue"
    if g >= max(r, b):
        if r > 0.55:
            return "olive"
        return "green"
    if g > b + 0.10:
        return "orange" if r > 0.72 and g < 0.80 else "yellow"
    return "red"


@dataclass
class TextBox:
    text: str
    rect: tuple
    size: float = 0.0
    page: int = 1


@dataclass
class Tick:
    value: float
    coord: float
    rect: tuple
    text: str


@dataclass
class Axis:
    kind: str
    pos: float = 0.0
    name: str = ""
    unit: str | None = None
    label_rect: tuple | None = None
    ticks: list = field(default_factory=list)
    scale: float | None = None
    intercept: float | None = None
    fit_error: float | None = None

    def value_at(self, coord):
        if self.scale is None:
            return None
        return self.scale * coord + self.intercept

    def to_dict(self):
        return {
            "kind": self.kind, "name": self.name, "unit": self.unit,
            "pos": round(self.pos, 2) if self.pos is not None else None,
            "ticks": [{"value": t.value, "coord": round(t.coord, 2),
                       "text": t.text} for t in self.ticks],
            "scale": self.scale, "intercept": self.intercept,
            "fit_error": None if self.fit_error is None else round(self.fit_error, 4),
        }


@dataclass
class Bar:
    rect: tuple
    color: tuple
    category: str | None = None
    series: str | None = None
    value: float | None = None
    pixel_top: float | None = None
    pixel_value: float | None = None
    pixel_delta: float | None = None
    label_text: str | None = None
    label_rect: tuple | None = None
    label_value: float | None = None


@dataclass
class ChartModel:
    figure_id: str
    page: int
    region: tuple
    chart_area: tuple | None = None
    y_axis: Axis | None = None
    x_axis: Axis | None = None
    bars: list = field(default_factory=list)
    legend: list = field(default_factory=list)
    categories: list = field(default_factory=list)
    axis_title: str | None = None
    reliability: str = "ok"
    reasons: list = field(default_factory=list)
    kind: str = "bar"
    tick_labels: list = field(default_factory=list)
    title: str | None = None

    def series_names(self):
        names = [item["label"] for item in self.legend if item.get("label")]
        if names:
            return names
        seen = []
        for bar in self.bars:
            if bar.series and bar.series not in seen:
                seen.append(bar.series)
        return seen

    def by_series(self):
        out = {}
        for bar in self.bars:
            if bar.series is None or bar.value is None:
                continue
            out.setdefault(bar.series, []).append(bar)
        return out

    def bar_labels(self):
        names = []
        for bar in self.bars:
            for name in (bar.category, bar.series):
                if name and name not in names:
                    names.append(name)
        return names

    def to_provenance(self):
        return {
            "figure_id": self.figure_id,
            "page": self.page,
            "region": [round(v, 2) for v in self.region],
            "chart_area": [round(v, 2) for v in self.chart_area] if self.chart_area else None,
            "y_axis": self.y_axis.to_dict() if self.y_axis else None,
            "x_axis": self.x_axis.to_dict() if self.x_axis else None,
            "legend": [{"label": i.get("label"), "color": color_key(i.get("color"))}
                       for i in self.legend],
            "categories": [c["label"] for c in self.categories],
            "bars": [{
                "rect": [round(v, 2) for v in b.rect],
                "color": color_key(b.color),
                "category": b.category,
                "series": b.series,
                "value": None if b.value is None else round(b.value, 4),
                "pixel_top": None if b.pixel_top is None else round(b.pixel_top, 2),
                "pixel_value": None if b.pixel_value is None else round(b.pixel_value, 4),
                "pixel_delta": None if b.pixel_delta is None else round(b.pixel_delta, 4),
                "label_text": b.label_text,
            } for b in self.bars],
            "reliability": self.reliability,
            "reasons": self.reasons,
        }


# --------------------------------------------------------------------------- #
# text elements
# --------------------------------------------------------------------------- #

def _center(rect):
    return ((rect[0] + rect[2]) / 2.0, (rect[1] + rect[3]) / 2.0)


def _center_inside(rect, region, slack=0.0):
    cx, cy = _center(rect)
    return (region[0] - slack <= cx <= region[2] + slack
            and region[1] - slack <= cy <= region[3] + slack)


def _text_boxes(page, region, extra_lines=()):
    boxes = []
    for line in (*page.lines, *extra_lines):
        spans = line.spans or [{"text": line.text, "rect": line.rect}]
        for span in spans:
            rect = span["rect"]
            if not _center_inside(rect, region, slack=1.0):
                continue
            text = nfkc(span["text"]).strip()
            if not text:
                continue
            boxes.append(TextBox(text, rect, span.get("size") or 0.0, page.number))
    return boxes


def _is_caption_text(text):
    return bool(CAPTION_RE.match(text) or TABLE_CAPTION_RE.match(text))


def _tick_value(text):
    t = nfkc(text).strip()
    t = re.sub(r"[%％]$", "", t).strip()
    if not t:
        return None
    return parse_number(t)


# --------------------------------------------------------------------------- #
# frame and plot area
# --------------------------------------------------------------------------- #

def _axis_lines(page, region):
    x0, y0, x1, y1 = region
    w, h = x1 - x0, y1 - y0
    horizontals, verticals = [], []
    for d in page.drawings:
        bw = d.rect[2] - d.rect[0]
        bh = d.rect[3] - d.rect[1]
        if not _center_inside(d.rect, region, slack=3.0):
            continue
        if bw >= 0.45 * w and bh <= SCALE_TOL:
            horizontals.append(d.rect)
        if bh >= 0.35 * h and bw <= SCALE_TOL:
            verticals.append(d.rect)
    return horizontals, verticals


def _baseline_cluster(bottoms, tol=3.0):
    groups = []
    for value in sorted(bottoms):
        if groups and abs(value - groups[-1][-1]) <= tol:
            groups[-1].append(value)
        else:
            groups.append([value])
    if not groups:
        return None
    best = max(groups, key=len)
    return sum(best) / len(best)


def _filled_rects(page, region):
    out = []
    for d in page.drawings:
        if d.fill is None:
            continue
        color = d.norm_color()
        if color is None:
            continue
        if min(color) > 0.97:
            continue
        if not _center_inside(d.rect, region, slack=3.0):
            continue
        out.append((d.rect, color, d))
    return out


# --------------------------------------------------------------------------- #
# legend
# --------------------------------------------------------------------------- #

def _legend_entries(page, boxes, region):
    """A legend is a row of small filled swatches, each followed by its label."""
    glyphs = []
    for rect, color, _d in _filled_rects(page, region):
        w = rect[2] - rect[0]
        h = rect[3] - rect[1]
        if 3.0 <= w <= 30.0 and 3.0 <= h <= 18.0:
            glyphs.append((rect, color))
    if len(glyphs) < 2:
        return []
    rows = {}
    for rect, color in glyphs:
        key = round(((rect[1] + rect[3]) / 2.0) / 6.0)
        rows.setdefault(key, []).append((rect, color))
    best_row = None
    for key in sorted(rows):
        row = sorted(rows[key], key=lambda item: item[0][0])
        if len(row) >= 2 and (best_row is None or len(row) > len(best_row)):
            best_row = row
    if best_row is None:
        return []
    entries = []
    for rect, color in best_row:
        best = None
        for b in boxes:
            if b.rect[3] <= rect[1] or b.rect[1] >= rect[3]:
                continue
            if b.rect[0] < rect[2] - 1:
                continue
            if b.rect[0] - rect[2] > 16:
                continue
            if best is None or b.rect[0] < best.rect[0]:
                best = b
        entries.append({"label": best.text if best else None, "color": color,
                        "rect": rect, "label_rect": best.rect if best else None})
    return entries


def _series_for_color(entries, rgb):
    best = None
    for entry in entries:
        if entry.get("color") is None:
            continue
        d = _dist(entry["color"], rgb)
        if d <= COLOR_TOL and (best is None or d < best[0]):
            best = (d, entry.get("label"))
    return best[1] if best else None


# --------------------------------------------------------------------------- #
# bars
# --------------------------------------------------------------------------- #

def _bar_candidates(page, region, baseline):
    out = []
    for rect, color, _d in _filled_rects(page, region):
        x0, y0, x1, y1 = rect
        w, h = x1 - x0, y1 - y0
        if w < 2.5 or h < 2.5:
            continue
        if w <= 30.0 and h <= 18.0:
            # too small to be a data bar; legend swatches land here
            continue
        if baseline is not None and abs(y1 - baseline) > 3.5 and abs(y0 - baseline) > 3.5:
            continue
        if baseline is None and h < 8:
            continue
        out.append(Bar(rect=rect, color=color))
    out.sort(key=lambda b: (round(b.rect[0], 1), round(b.rect[1], 1)))
    merged = []
    for bar in out:
        if merged:
            last = merged[-1]
            if (abs(last.rect[0] - bar.rect[0]) <= 1.2
                    and abs(last.rect[2] - bar.rect[2]) <= 1.2
                    and _dist(last.color, bar.color) < 0.03):
                merged[-1] = Bar(
                    rect=(min(last.rect[0], bar.rect[0]), min(last.rect[1], bar.rect[1]),
                          max(last.rect[2], bar.rect[2]), max(last.rect[3], bar.rect[3])),
                    color=last.color)
                continue
        merged.append(bar)
    return merged


def _attach_labels(boxes, bars):
    for bar in bars:
        best = None
        for b in boxes:
            value = _tick_value(b.text)
            if value is None:
                continue
            cx = (b.rect[0] + b.rect[2]) / 2.0
            if not (bar.rect[0] - 4 <= cx <= bar.rect[2] + 4):
                continue
            gap = bar.rect[1] - b.rect[3]
            if -3 <= gap <= 18:
                if best is None or gap < best[0]:
                    best = (gap, b, value)
        if best is not None:
            bar.label_text = best[1].text
            bar.label_rect = best[1].rect
            bar.label_value = best[2]


# --------------------------------------------------------------------------- #
# raster cross-check
# --------------------------------------------------------------------------- #

def _render(pdf_path, page_number, chart_area, zoom=2.0):
    pdf = pymupdf.open(pdf_path)
    try:
        page = pdf.load_page(page_number - 1)
        clip = pymupdf.Rect(*chart_area)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, alpha=False)
    finally:
        pdf.close()
    return pix, zoom


def _px(pix, row, col):
    idx = row * pix.stride + col * pix.n
    return (pix.samples[idx] / 255.0, pix.samples[idx + 1] / 255.0,
            pix.samples[idx + 2] / 255.0)


def _frame_axis(page, roi, tick_values):
    """Axis derived from a framed plot plus its numeric text labels."""
    from . import panels

    x0, y0, x1, y1 = roi
    best = None
    for drawing in getattr(page, "drawings_raw", []) or []:
        rect = drawing.get("rect")
        if rect is None:
            continue
        if rect.width < (x1 - x0) * 0.35 or rect.height < (y1 - y0) * 0.25:
            continue
        if rect.x0 < x0 - 4 or rect.x1 > x1 + 4:
            continue
        if rect.y0 < y0 - 4 or rect.y1 > y1 + 4:
            continue
        if best is None or rect.width * rect.height > best.width * best.height:
            best = rect
    if best is None:
        return None
    axis_x = best.x0
    rows = []
    for line in page.lines:
        for span in line.spans or []:
            rect = span["rect"]
            cx = (rect[0] + rect[2]) / 2.0
            if not (axis_x - 70 <= cx <= axis_x - 1):
                continue
            if not (best.y0 - 4 <= (rect[1] + rect[3]) / 2.0 <= best.y1 + 4):
                continue
            if _tick_value(span["text"]) is None:
                continue
            rows.append((rect[1] + rect[3]) / 2.0)
    rows = sorted({round(r, 1) for r in rows})
    rows = panels._merge_close(rows, tol=3.0)
    if len(rows) != len(tick_values):
        return None
    return panels.AxisInfo(x=axis_x, top=min(rows), bottom=max(rows),
                           major_ticks=rows, minor_ticks=[])


def _frame_bars(page, roi, baseline):
    """Bars inside a framed plot: filled rectangles resting on the frame floor."""
    bars = []
    seen = set()
    for drawing in getattr(page, "drawings_raw", []) or []:
        rect = drawing.get("rect")
        fill = drawing.get("fill")
        if rect is None or fill is None:
            continue
        if rect.width < 3.0 or rect.width > 80 or rect.height < 3.0:
            continue
        if abs(rect.y1 - baseline) > 3.5:
            continue
        if not (roi[0] - 6 <= (rect.x0 + rect.x1) / 2.0 <= roi[2] + 6):
            continue
        rgb = tuple(round(float(c), 3) for c in (fill if len(fill) >= 3 else (fill[0],) * 3))
        key = (round(rect.x0, 1), round(rect.y0, 1), round(rect.x1, 1), rgb)
        if key in seen:
            continue
        seen.add(key)
        bars.append({"rect": (float(rect.x0), float(rect.y0),
                              float(rect.x1), float(rect.y1)), "color": rgb})
    bars.sort(key=lambda b: b["rect"][0])
    # drop bars that are really the frame itself
    bars = [b for b in bars if b["rect"][1] < baseline - 3]
    return bars


def _is_background(color, light=0.88, sat=0.07):
    return min(color) >= light and (max(color) - min(color)) <= sat


def _bar_top_pixels(pix, zoom, origin, baseline, rect, seed_ratio=0.55):
    """Top edge of a bar found purely in the raster.

    The seed row is taken inside the bar (a fraction of the way up from the
    baseline), the column is the bar centre, and the scan walks upward until the
    pixels stop being the bar and become page background.  Error bars and tick
    marks are dark rather than background, so they do not end the scan.
    """
    width, height = pix.width, pix.height
    cx = int((((rect[0] + rect[2]) / 2.0) - origin[0]) * zoom)
    if not (0 <= cx < width):
        return None
    base_row = int((baseline - origin[1]) * zoom) - 2
    top_row = int((rect[1] - origin[1]) * zoom) + 2
    if base_row <= 0:
        return None
    top_row = max(0, min(top_row, base_row - 1))
    seed = int(top_row + (base_row - top_row) * seed_ratio)
    seed = max(0, min(height - 1, seed))
    ref = _px(pix, seed, cx)
    if _is_background(ref):
        return None
    top = None
    for row in range(seed, -1, -1):
        if _is_background(_px(pix, row, cx)):
            top = row + 1
            break
    if top is None:
        top = 0
    return origin[1] + top / zoom


def _pixel_read(pix, zoom, chart_area, bar):
    """Find the top edge of a bar in the rendered bitmap.

    Scans upward from just above the baseline while the pixel still matches the
    colour found at the baseline.  Nothing from the vector geometry is used
    except the column to sample and the reference colour.
    """
    return _bar_top_pixels(pix, zoom, chart_area, chart_area[3], bar.rect)


# --------------------------------------------------------------------------- #
# axis titles / categories
# --------------------------------------------------------------------------- #

def _overlaps(a, b, pad=1.0):
    return not (a[2] < b[0] - pad or a[0] > b[2] + pad
                or a[3] < b[1] - pad or a[1] > b[3] + pad)


def _axis_title(boxes, chart_area, keep_out):
    if chart_area is None:
        return "", None, None
    ax0, ay0, ax1, ay1 = chart_area
    candidates = []
    for b in boxes:
        if _tick_value(b.text) is not None:
            continue
        if _is_caption_text(b.text):
            continue
        if any(_overlaps(b.rect, r) for r in keep_out):
            continue
        _cx, cy = _center(b.rect)
        if b.rect[2] <= ax0 + 2 and (ay0 - 90) <= cy <= (ay1 + 12):
            candidates.append(b)
    if not candidates:
        return "", None, None
    title = max(candidates, key=lambda b: (len(b.text), -b.rect[0]))
    name, unit, _raw = parse_label_unit(title.text)
    return name, unit, title.rect


def _category_labels(boxes, chart_area, skip_rects):
    if chart_area is None:
        return []
    left, _top, right, bottom = chart_area
    out = []
    for b in boxes:
        if _tick_value(b.text) is not None:
            continue
        if _is_caption_text(b.text):
            continue
        if len(b.text) > 40:
            continue
        if any(_overlaps(b.rect, r) for r in skip_rects):
            continue
        cx, _cy = _center(b.rect)
        if b.rect[1] < bottom - 2:
            continue
        if b.rect[1] - bottom > 55:
            continue
        if not (left - 30 <= cx <= right + 30):
            continue
        out.append(b)
    return sorted(out, key=lambda b: b.rect[0])


def _horizontal_axis(boxes, plot, keep_out):
    left, _, right, bottom = plot
    candidates, ticks = [], []
    for box in boxes:
        x, y = _center(box.rect)
        if not (left - 12 <= x <= right + 26 and bottom + 2 <= y <= bottom + 58):
            continue
        if _is_caption_text(box.text) or any(_overlaps(box.rect, rect) for rect in keep_out):
            continue
        name, unit, _ = parse_label_unit(box.text)
        if unit and name and box.rect[1] >= bottom + 8:
            candidates.append((name, unit, box))
        elif (value := _tick_value(box.text)) is not None:
            ticks.append(Tick(value=value, coord=x, rect=box.rect, text=box.text))
    if len(candidates) != 1:
        return None
    name, unit, title = candidates[0]
    ticks = sorted((t for t in ticks if t.rect[3] < title.rect[3]), key=lambda t: t.coord)
    return Axis(kind="x", pos=bottom, name=name, unit=unit, label_rect=title.rect, ticks=ticks)


def _fit_axis(axis):
    pts = [(t.coord, t.value) for t in axis.ticks]
    if len(pts) < 2:
        axis.scale = None
        return
    n = len(pts)
    sx = sum(p[0] for p in pts)
    sy = sum(p[1] for p in pts)
    sxx = sum(p[0] * p[0] for p in pts)
    sxy = sum(p[0] * p[1] for p in pts)
    denom = n * sxx - sx * sx
    if abs(denom) < 1e-9:
        axis.scale = None
        return
    scale = (n * sxy - sx * sy) / denom
    intercept = (sy - scale * sx) / n
    if not math.isfinite(scale) or abs(scale) < 1e-12:
        axis.scale = None
        return
    axis.scale = scale
    axis.intercept = intercept
    axis.fit_error = max(abs(scale * x + intercept - y) for x, y in pts)


# --------------------------------------------------------------------------- #
# public entry point
# --------------------------------------------------------------------------- #

def read_chart(doc, page, figure):
    """Return a ChartModel for a figure, or None when it is not a bar chart."""
    region = figure.rect
    boxes = _text_boxes(page, region, figure.ocr_lines)
    if not boxes and not figure.drawings:
        return None

    horizontals, verticals = _axis_lines(page, region)
    baseline = max((r[3] for r in horizontals), default=None) if horizontals else None
    axis_x = min((r[0] for r in verticals), default=None) if verticals else None

    bars = _bar_candidates(page, region, baseline)
    if not bars:
        return None
    if baseline is None:
        baseline = _baseline_cluster([b.rect[3] for b in bars])
    if baseline is None:
        return None

    bx0 = min(b.rect[0] for b in bars)
    bx1 = max(b.rect[2] for b in bars)
    by0 = min(b.rect[1] for b in bars)
    chart_left = min(bx0, axis_x) if axis_x is not None else bx0
    chart_area = (chart_left - 2, by0 - 2, bx1 + 2, baseline)
    model = ChartModel(figure_id=figure.id, page=figure.page, region=region,
                       chart_area=chart_area)

    numeric = [b for b in boxes if _tick_value(b.text) is not None]
    gutter = [b for b in numeric
              if _center(b.rect)[0] < chart_left - 1 and b.rect[3] < baseline - 2]
    ticks = []
    for b in gutter:
        ticks.append(Tick(value=_tick_value(b.text), coord=_center(b.rect)[1],
                          rect=b.rect, text=b.text))
    ticks.sort(key=lambda t: t.coord)
    deduped = []
    for tick in ticks:
        if deduped and abs(deduped[-1].coord - tick.coord) < 2.5:
            continue
        deduped.append(tick)
    ticks = deduped
    model.tick_labels = [t.text for t in ticks]

    if len(ticks) < 2:
        model.reliability = "degraded"
        model.reasons.append("可读刻度少于 2 个，无法标定数值轴")
        model.bars = bars
        return model

    y_axis = Axis(kind="y", pos=chart_left, ticks=ticks)
    _fit_axis(y_axis)
    if y_axis.scale is None:
        model.reliability = "degraded"
        model.reasons.append("刻度无法线性拟合")
        model.bars = bars
        return model
    values = [t.value for t in ticks]
    span = max(values) - min(values)
    if y_axis.fit_error is not None and span > 0 and y_axis.fit_error > span * 0.03:
        model.reliability = "degraded"
        model.reasons.append("刻度线性拟合误差 %.3g 超过轴跨度 3%%" % y_axis.fit_error)
    model.y_axis = y_axis

    legend = _legend_entries(page, boxes, region)
    model.legend = legend
    legend_rects = [e["rect"] for e in legend]
    legend_rects += [e["label_rect"] for e in legend if e.get("label_rect")]

    name, unit, title_rect = _axis_title(boxes, chart_area, legend_rects)
    y_axis.name, y_axis.unit, y_axis.label_rect = name, unit, title_rect
    model.axis_title = name or None

    model.x_axis = _horizontal_axis(boxes, chart_area, legend_rects)
    non_category = legend_rects + ([model.x_axis.label_rect] if model.x_axis else [])
    categories = _category_labels(boxes, chart_area, non_category)
    model.categories = [{"label": c.text, "rect": c.rect} for c in categories]

    for bar in bars:
        bar.value = y_axis.value_at(bar.rect[1])
    _attach_labels(boxes, bars)

    if categories:
        centers = [(_center(c.rect)[0], c.text) for c in categories]
        for bar in bars:
            mid = _center(bar.rect)[0]
            best = min(centers, key=lambda c: abs(c[0] - mid))
            if abs(best[0] - mid) <= max(70.0, (bar.rect[2] - bar.rect[0]) * 2.5):
                bar.category = best[1]
    if legend:
        for bar in bars:
            bar.series = _series_for_color(legend, bar.color)
        for bar in bars:
            if bar.series is None:
                bar.series = color_key(bar.color)
    elif len({color_key(b.color) for b in bars}) > 1:
        model.reliability = "degraded"
        model.reasons.append("柱子颜色不一致但未识别到图例，系列归属无法确定")

    try:
        pix, zoom = _render(doc.path, figure.page, chart_area)
    except Exception:
        pix, zoom = None, 2.0
    if pix is not None:
        for bar in bars:
            top_pt = _pixel_read(pix, zoom, chart_area, bar)
            if top_pt is None:
                continue
            bar.pixel_top = top_pt
            bar.pixel_value = y_axis.value_at(top_pt)
            if bar.value is not None and bar.pixel_value is not None:
                bar.pixel_delta = abs(bar.pixel_value - bar.value)

    model.bars = bars
    return model
# --------------------------------------------------------------------------- #
# sub-chart reads inside a configured ROI
# --------------------------------------------------------------------------- #

def read_region_bar(doc, page, roi, tick_values, bar_index=0):
    """Read one bar inside a sub-chart region.

    tick_values are the values of the major ticks, in page order (top first).
    The tick rows come from the drawing; the value of a bar is then measured
    from its top edge through the calibrated axis, and independently
    re-measured from the rendered pixels. Neither number is supplied by the
    caller.
    """
    from . import panels

    x0, y0, x1, y1 = roi
    axes = [a for a in panels.find_axes(page, roi) if x0 - 2 <= a.x <= x1 + 2]
    axis = max(axes, key=lambda a: a.height) if axes else None
    axis_kind = "tick-strokes"
    if axis is None:
        # A framed plot (e.g. generated by drawing a box) has no separate axis
        # stroke, so use the frame edge and the numeric labels in the text layer.
        axis = _frame_axis(page, roi, tick_values)
        axis_kind = "frame"
    if axis is None:
        return None
    scale = panels.axis_scale(axis, tick_values)
    if scale is None:
        return None

    panel = panels.Panel(letter="", rect=roi, axes=[axis])
    bars = [b for b in panels.panel_bars(page, panel)
            if x0 - 6 <= (b["rect"][0] + b["rect"][2]) / 2.0 <= x1 + 6]
    if not bars:
        bars = _frame_bars(page, roi, axis.bottom)
    if not bars:
        return None
    if bar_index < 0 or bar_index >= len(bars):
        return None
    bar = bars[bar_index]
    rect = bar["rect"]
    vector_value = scale["scale"] * rect[1] + scale["intercept"]

    pixel_value = None
    pixel_top = None
    try:
        pix, zoom = _render(doc.path, page.number, roi, zoom=4.0)
        found = _bar_top_pixels(pix, zoom, roi, axis.bottom, rect)
        if found is not None:
            pixel_top = found
            pixel_value = scale["scale"] * pixel_top + scale["intercept"]
    except Exception:
        pixel_value = None

    return {
        "axis_kind": axis_kind,
        "rect": tuple(float(v) for v in rect),
        "value": float(vector_value),
        "pixel_value": None if pixel_value is None else float(pixel_value),
        "pixel_top": None if pixel_top is None else float(pixel_top),
        "axis_x": float(axis.x),
        "baseline": float(axis.bottom),
        "major_ticks": [float(t) for t in axis.major_ticks],
        "tick_values": [float(v) for v in tick_values],
        "scale": float(scale["scale"]),
        "intercept": float(scale["intercept"]),
        "residual": float(scale["residual"]),
        "bar_count": len(bars),
    }