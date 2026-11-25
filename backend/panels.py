"""Split a composite figure into panels and find plot axes.

Real journal figures are rarely one chart: a single Figure 2 holds A/B/C/D, each
with its own axes, and the tick labels are vector glyphs instead of a text layer.
This module recovers the structure that does not depend on OCR:

* axes   - thin vertical strokes that carry major and minor tick marks;
* panels - axes grouped by proximity, with a bounding region;
* letters- the bold panel letter nearest to the panel's top-left corner.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class AxisInfo:
    x: float
    top: float
    bottom: float
    major_ticks: list
    minor_ticks: list

    @property
    def height(self):
        return self.bottom - self.top


@dataclass
class Panel:
    letter: str
    rect: tuple
    axes: list = field(default_factory=list)
    letter_rect: tuple | None = None
    title: str = ""

    @property
    def axis(self):
        return self.axes[0] if self.axes else None


def _tick_segments(drawing):
    out = []
    for item in drawing.get("items") or []:
        if item[0] != "l":
            continue
        p1, p2 = item[1], item[2]
        if abs(p1.y - p2.y) > 0.5:
            continue
        length = abs(p1.x - p2.x)
        if length < 0.8:
            continue
        out.append((float(p1.y), float(length)))
    return out


def _separate_ticks(page, axis_x, top, bottom):
    """Ticks drawn as their own short strokes next to the axis line."""
    out = []
    for drawing in getattr(page, "drawings_raw", []) or []:
        rect = drawing.get("rect")
        if rect is None:
            continue
        if rect.height > 3.0 or rect.width < 0.8 or rect.width > 20.0:
            continue
        if not (axis_x - 1.5 <= rect.x0 <= axis_x + 22.0):
            continue
        cy = (rect.y0 + rect.y1) / 2.0
        if not (top - 2 <= cy <= bottom + 2):
            continue
        out.append((cy, float(rect.width)))
    return out


def find_axes(page, region, min_height=35.0):
    x0, y0, x1, y1 = region
    axes = []
    for drawing in getattr(page, "drawings_raw", []) or []:
        rect = drawing.get("rect")
        if rect is None:
            continue
        if rect.width > 14 or rect.height < min_height:
            continue
        cx = (rect.x0 + rect.x1) / 2.0
        if not (x0 - 2 <= cx <= x1 + 2 and y0 - 2 <= rect.y0 <= y1 + 2):
            continue
        ticks = _tick_segments(drawing)
        if len(ticks) < 2:
            ticks = _separate_ticks(page, rect.x0, rect.y0, rect.y1)
        if len(ticks) < 2:
            continue
        lengths = sorted({round(t[1], 1) for t in ticks})
        if not lengths:
            continue
        longest = max(lengths)
        major = sorted(t[0] for t in ticks if abs(t[1] - longest) < 0.5)
        minor = sorted(t[0] for t in ticks if abs(t[1] - longest) >= 0.5)
        major = _merge_close(major)
        minor = _merge_close(minor)
        if len(major) < 2:
            continue
        axes.append(AxisInfo(x=rect.x0, top=min(major), bottom=max(major),
                             major_ticks=major, minor_ticks=minor))
    axes.sort(key=lambda a: (round(a.x / 20.0), a.top))
    return axes


def _merge_close(values, tol=1.2):
    merged = []
    for value in sorted(values):
        if merged and abs(value - merged[-1]) <= tol:
            continue
        merged.append(value)
    return merged


def _letters(page, region, max_size=20.0):
    out = []
    for line in page.lines:
        text = (line.text or "").strip()
        if len(text) != 1 or not text.isalpha() or not text.isupper():
            continue
        cx = (line.rect[0] + line.rect[2]) / 2.0
        cy = (line.rect[1] + line.rect[3]) / 2.0
        if not (region[0] <= cx <= region[2] and region[1] <= cy <= region[3]):
            continue
        size = max((s.get("size") or 0.0) for s in (line.spans or [])) if line.spans else 0.0
        if size > max_size:
            continue
        out.append((text, line.rect))
    return out


def build_panels(page, region):
    axes = find_axes(page, region)
    if not axes:
        return []
    groups = []
    for axis in axes:
        placed = False
        for group in groups:
            ref = group[0]
            if abs(axis.top - ref.top) < 60 and abs(axis.x - ref.x) < 190:
                group.append(axis)
                placed = True
                break
        if not placed:
            groups.append([axis])

    letters = _letters(page, region)
    panels = []
    for group in groups:
        left = min(a.x for a in group)
        right = max(a.x for a in group) + 150
        top = min(a.top for a in group) - 30
        bottom = max(a.bottom for a in group) + 55
        rect = (max(region[0], left - 45), max(region[1], top - 34),
                min(region[2], right), min(region[3], bottom))
        best = None
        for text, lrect in letters:
            if not (rect[0] - 60 <= lrect[0] <= rect[2]
                    and rect[1] - 70 <= lrect[1] <= rect[1] + 46):
                continue
            dist = abs(lrect[0] - rect[0]) + abs(lrect[1] - rect[1])
            if best is None or dist < best[0]:
                best = (dist, text, lrect)
        panels.append(Panel(letter=best[1] if best else "", rect=rect,
                            axes=group, letter_rect=best[2] if best else None))
    panels.sort(key=lambda p: (round(p.rect[1] / 40.0), p.rect[0]))
    used = set()
    index = 0
    for panel in panels:
        if panel.letter and panel.letter not in used:
            used.add(panel.letter)
            continue
        while index < 26 and chr(ord("A") + index) in used:
            index += 1
        if index < 26:
            panel.letter = chr(ord("A") + index)
            used.add(panel.letter)
            index += 1
    return panels


def panel_bars(page, panel):
    axis = panel.axis
    if axis is None:
        return []
    x0, y0, x1, y1 = panel.rect
    baseline = axis.bottom
    height = max(axis.height, 1.0)
    bars = []
    seen = set()
    for drawing in getattr(page, "drawings_raw", []) or []:
        rect = drawing.get("rect")
        fill = drawing.get("fill")
        if rect is None or fill is None:
            continue
        if rect.width < 3.5 or rect.width > 60:
            continue
        if rect.height < 4:
            continue
        if abs(rect.y1 - baseline) > 3.0:
            continue
        if rect.height > height * 1.05:
            continue
        cx = (rect.x0 + rect.x1) / 2.0
        if not (axis.x - 12 <= cx <= x1 + 2):
            continue
        rgb = tuple(round(float(c), 3) for c in (fill if len(fill) >= 3 else (fill[0],) * 3))
        key = (round(rect.x0, 1), round(rect.y0, 1), round(rect.x1, 1), rgb)
        if key in seen:
            continue
        seen.add(key)
        bars.append({"rect": (float(rect.x0), float(rect.y0),
                              float(rect.x1), float(rect.y1)), "color": rgb})
    bars.sort(key=lambda b: b["rect"][0])
    return bars


def axis_scale(axis, values):
    """Least-squares value = scale * y + intercept over the major tick rows."""
    if len(values) != len(axis.major_ticks) or len(values) < 2:
        return None
    pts = list(zip(axis.major_ticks, values))
    n = len(pts)
    sx = sum(p[0] for p in pts)
    sy = sum(p[1] for p in pts)
    sxx = sum(p[0] * p[0] for p in pts)
    sxy = sum(p[0] * p[1] for p in pts)
    denom = n * sxx - sx * sx
    if abs(denom) < 1e-9:
        return None
    scale = (n * sxy - sx * sy) / denom
    intercept = (sy - scale * sx) / n
    residual = max(abs(scale * x + intercept - y) for x, y in pts)
    return {"scale": scale, "intercept": intercept, "residual": residual}