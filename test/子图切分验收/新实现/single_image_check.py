"""Single-image whitespace-gutter split check (minimal acceptance)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import numpy as np
from PIL import Image, ImageDraw

from backend.panel_layout import load_image, _ink_bbox, _gutters, _has_axes, _ocr_letters

ROOT = Path(__file__).resolve().parents[3]
IMAGE = ROOT / "数据集/figures/271171v2_fig5.png"
OUT = Path(__file__).resolve().parent / "单图空白切分"


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    data = IMAGE.read_bytes()
    arr = load_image(data)
    h, w = arr.shape[:2]
    bbox = _ink_bbox(arr)
    parent = (max(0, bbox[0] - 6), max(0, bbox[1] - 6),
              min(w, bbox[2] + 6), min(h, bbox[3] + 6))
    sub = arr[parent[1]:parent[3], parent[0]:parent[2]]
    mask = sub.mean(axis=2) < 200
    xg = [(parent[0] + a, parent[0] + b) for a, b in _gutters(mask, "x", 14)]
    yg = [(parent[1] + a, parent[1] + b) for a, b in _gutters(mask, "y", 14)]
    # choose the widest interior vertical gutter (dominant layout separator)
    interior = [g for g in xg if g[0] > parent[0] + 0.15 * (parent[2] - parent[0])
                and g[1] < parent[2] - 0.15 * (parent[2] - parent[0])]
    main_gap = max(interior, key=lambda g: g[1] - g[0])
    rects = [(parent[0], parent[1], main_gap[0], parent[3]),
             (main_gap[1], parent[1], parent[2], parent[3])]

    overview = Image.fromarray(arr).convert("RGB")
    draw = ImageDraw.Draw(overview)
    for i, (x0, y0, x1, y1) in enumerate(rects, 1):
        draw.rectangle((x0, y0, x1, y1), outline=(30, 110, 210), width=4)
        draw.text((x0 + 8, y0 + 8), "P%d" % i, fill=(200, 40, 40))
    draw.rectangle((main_gap[0], parent[1], main_gap[1], parent[3]),
                   fill=(255, 240, 180), outline=(200, 120, 20))
    overview_path = OUT / "overview_boundaries.png"
    overview.save(overview_path)

    crops = []
    for i, (x0, y0, x1, y1) in enumerate(rects, 1):
        crop = Image.fromarray(arr[y0:y1, x0:x1])
        p = OUT / ("crop_P%d.png" % i)
        crop.save(p)
        cell = arr[y0:y1, x0:x1]
        has, score = _has_axes(cell)
        letters = _ocr_letters(arr, (x0, y0, x1, y1), yg)
        crops.append({
            "name": "P%d" % i,
            "rect": [int(x0), int(y0), int(x1), int(y1)],
            "image": str(p),
            "has_plot_axes": has,
            "axes_score": score,
            "letters": [l["text"] for l in letters],
            "checklist": {
                "label": "无 A/B/C 字母，按位置编号；需人工确认" if not letters else "有字母",
                "axes": "检出长横+竖轴" if has else "未检出完整轴",
                "axis_text": "需在叠框/裁图上人工确认横纵轴文字",
                "legend": "右侧窄白带可能为共享图例区，需人工确认归属",
            },
        })

    payload = {
        "image": str(IMAGE),
        "image_size": [w, h],
        "ink_bbox": [int(v) for v in bbox],
        "white_gutter_candidates": {"vertical": [list(map(int, g)) for g in xg],
                                    "horizontal": [list(map(int, g)) for g in yg]},
        "selected_main_gutter": [int(main_gap[0]), int(main_gap[1])],
        "gutter_width_px": int(main_gap[1] - main_gap[0]),
        "subimage_count": len(crops),
        "overview": str(overview_path),
        "crops": crops,
        "status": "review_required",
        "conclusion": "按最大垂直白色间隙得到 2 块候选；无字母且右侧窄带疑似共享图例，未宣称完整切分，保留待复核。",
    }
    (OUT / "results.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: payload[k] for k in ("image", "selected_main_gutter", "gutter_width_px",
                                              "subimage_count", "status", "conclusion")},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
