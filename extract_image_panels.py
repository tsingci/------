"""PNG/JPEG panel discovery entry point (layout-first, no model).

Usage:
  python extract_image_panels.py IMAGE [IMAGE ...] -o OUTDIR

For each image writes:
  OUTDIR/NAME.png                 original copy
  OUTDIR/NAME_overlay.png         parent + candidate rectangles overlay
  OUTDIR/NAME_P1.png ...          accepted sub-images (only when status=split)
  OUTDIR/results.json             coordinates, status, reason, evidence

The existing PDF path in extract_figures.py is untouched.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

import numpy as np
from PIL import Image

from backend import panel_layout


def analyze_image_file(path, out_dir):
    path = Path(path)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    data = path.read_bytes()
    arr = panel_layout.load_image(data)
    result = panel_layout.analyze_layout(data)

    stem = path.stem
    original = out_dir / (stem + ".png")
    if path.resolve() != original.resolve():
        shutil.copyfile(path, original)

    overlay_path = out_dir / (stem + "_overlay.png")
    panel_layout.overlay(arr, result).save(overlay_path)

    entries = []
    if result.status in ("split", "review_required"):
        for c in result.candidates:
            x0, y0, x1, y1 = [int(v) for v in c.rect]
            h, w = arr.shape[:2]
            x0, y0 = max(0, x0), max(0, y0)
            x1, y1 = min(w, max(x0 + 1, x1)), min(h, max(y0 + 1, y1))
            crop = Image.fromarray(arr[y0:y1, x0:x1])
            p = out_dir / ("%s_%s.png" % (stem, c.name))
            crop.save(p)
            entry = c.to_dict()
            entry["image"] = str(p)
            entries.append(entry)
    payload = result.to_dict(str(path))
    payload.update({"original_image": str(original),
                    "overlay_image": str(overlay_path),
                    "sub_images": entries})
    return payload


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("images", nargs="+", help="PNG/JPEG 图片（可多张）")
    parser.add_argument("-o", "--output", required=True, help="输出目录")
    args = parser.parse_args(argv)
    results = []
    for image in args.images:
        try:
            results.append(analyze_image_file(image, args.output))
        except Exception as exc:
            results.append({"source": image, "status": "error", "reason": str(exc)})
    out = Path(args.output) / "results.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    for r in results:
        print("%-40s %-16s %s" % (Path(r["source"]).name, r.get("status"), r.get("reason", "")[:80]))
    print("results ->", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
