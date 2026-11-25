"""Configurable sub-chart ROI and mapping profiles.

Some published figures draw their panel letters, tick numbers and category
labels as vector glyphs, so there is no text layer to read them from.  For those
figures the mapping (which page, which sub-chart region, which sheet and column
range a group corresponds to) is configuration, while the value itself is still
measured from the graphics: the bar top is located in the vector geometry or the
rendered raster and converted through the calibrated axis.

Profiles may be supplied three ways, later ones winning:

1. built-in defaults below (the open-access demo pair);
2. a profiles.json file inside CHARTAUDIT_DATA_DIR;
3. the mapping multipart field when creating an audit (JSON array).
"""

from __future__ import annotations

import json

from . import config

# Axis calibration: value of each major tick, ordered top -> bottom on the page.
# The tick rows are detected from the drawing; these values only calibrate them.
BUILTIN = [
    {
        "id": "elife-103497-fig2b-t60",
        "pdf_sha256": "63ad4393a4e48f6c5c927a6e25e6153ba72259b98380c239d595d64dcf21b81f",
        "figure_number": "2",
        "page": 6,
        "roi": [0.2794, 0.2753, 0.4248, 0.4444],
        "axis_tick_values": [100, 50, 0],
        "bar_index": 1,
        "group": "cmk-1(syb1633)",
        "group_label": "cmk-1(gf) (T60)",
        "caption_sub": "B",
        "sheet": "Figure 2a",
        "column": "P",
        "rows": [4, 109],
        "unit": "%",
        "note": "Figure 2a T60 cmk-1(gf) 组（n=106），源值取 P4:P109 均值",
    }
]


class ProfileError(ValueError):
    pass


def _sanitise(profile):
    if not isinstance(profile, dict):
        raise ProfileError("mapping 条目必须是对象")
    roi = profile.get("roi")
    if not (isinstance(roi, list) and len(roi) == 4):
        raise ProfileError("roi 必须是 [x0, y0, x1, y1] 归一化坐标")
    try:
        x0, y0, x1, y1 = [float(v) for v in roi]
    except (TypeError, ValueError):
        raise ProfileError("roi 必须是数字")
    for value in (x0, y0, x1, y1):
        if not (0.0 <= value <= 1.0):
            raise ProfileError("roi 坐标必须在 0..1 之间")
    if x1 <= x0 or y1 <= y0:
        raise ProfileError("roi 必须满足 x1 > x0 且 y1 > y0")
    ticks = profile.get("axis_tick_values")
    if not (isinstance(ticks, list) and len(ticks) >= 2):
        raise ProfileError("axis_tick_values 至少需要两个刻度值")
    try:
        ticks = [float(v) for v in ticks]
    except (TypeError, ValueError):
        raise ProfileError("axis_tick_values 必须是数字")
    rows = profile.get("rows")
    if rows is not None:
        if not (isinstance(rows, list) and len(rows) == 2):
            raise ProfileError("rows 必须是 [start, end]")
        rows = [int(rows[0]), int(rows[1])]
        if rows[0] < 1 or rows[1] < rows[0]:
            raise ProfileError("rows 必须满足 1 <= start <= end")
    page = profile.get("page")
    page = int(page) if page is not None else None
    return {
        "id": str(profile.get("id") or "profile"),
        "pdf_sha256": (str(profile["pdf_sha256"]).lower()
                       if profile.get("pdf_sha256") else None),
        "figure_number": str(profile.get("figure_number") or "").strip() or None,
        "page": page,
        "roi": [x0, y0, x1, y1],
        "axis_tick_values": ticks,
        "bar_index": int(profile.get("bar_index") or 0),
        "group": profile.get("group"),
        "group_label": profile.get("group_label") or profile.get("group"),
        "caption_sub": (profile.get("caption_sub") or "").upper() or None,
        "sheet": profile.get("sheet"),
        "column": profile.get("column"),
        "rows": rows,
        "unit": profile.get("unit"),
        "note": profile.get("note"),
    }


def _from_file():
    path = config.DATA_DIR / "profiles.json"
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if isinstance(raw, dict):
        raw = raw.get("profiles") or []
    if not isinstance(raw, list):
        return []
    out = []
    for item in raw:
        try:
            out.append(_sanitise(item))
        except ProfileError:
            continue
    return out


def load(extra=None):
    profiles = [_sanitise(item) for item in BUILTIN]
    profiles.extend(_from_file())
    if extra:
        if not isinstance(extra, list):
            raise ProfileError("mapping 必须是数组")
        profiles.extend(_sanitise(item) for item in extra)
    return profiles


def match(profiles, pdf_sha256, figure):
    """Profile for this exact document (by hash) and figure, if any."""
    for profile in profiles:
        if profile.get("pdf_sha256") and profile["pdf_sha256"] != (pdf_sha256 or ""):
            continue
        if profile.get("figure_number") and profile["figure_number"] != str(figure.number):
            continue
        if profile.get("page") and int(profile["page"]) != int(figure.page):
            continue
        return profile
    return None


def to_page_rect(profile, page):
    x0, y0, x1, y1 = profile["roi"]
    return (x0 * page.width, y0 * page.height, x1 * page.width, y1 * page.height)