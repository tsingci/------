"""Refine filled vertical bar tops using the width of the actual fill."""

import numpy as np


def refine_tops(image, result):
    """Keep the reader's candidates and calibration; reduce skinny-stroke bias."""
    axis = result.get("axis") or {}
    if axis.get("scale", 0) >= 0:
        return
    height, width = image.shape[:2]
    for bar in result["bars"]:
        left, top, right, bottom = bar["rect"]
        inset = (right - left) * 0.15
        x0, x1 = max(0, int(left + inset)), min(width, int(right - inset))
        base = min(height, int(bottom))
        if x1 - x0 < 5 or base - int(top) < 14:
            continue
        start = max(0, int(top) - 4)
        strip = image[start:base, x0:x1, :3].astype(float)
        anchor = strip[-15:-3]
        fill = np.median(anchor.reshape(-1, 3), axis=0)
        if fill.min() > 235:
            continue
        near_fill = np.linalg.norm(strip - fill, axis=2) < 26
        if near_fill[-15:-3].mean() < 0.62:
            continue
        rows = np.flatnonzero(near_fill.mean(axis=1) >= 0.62)
        spans = np.split(rows, np.where(np.diff(rows) > 3)[0] + 1)
        connected = [span for span in spans if len(span) >= 4 and span[-1] >= len(strip) - 5]
        if not connected:
            continue
        measured = start + int(connected[-1][0])
        if measured <= top + 2:
            continue
        bar["rect"] = [left, float(measured), right, bottom]
        bar["value"] = axis["scale"] * measured + axis["intercept"]
