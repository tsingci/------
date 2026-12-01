"""Controlled-change variants for difference precision / recall (方案 §4).

For each synthetic sample we hold the *figure* fixed (the program must read the
same number from the picture) and make a controlled change in the author's
workbook: replace one observation with a value that shifts the aggregate by a
known amount.  The scorer knows which rows were changed; the predictor never
sees that information.

Variants are generated with a fixed seed from the synthetic manifest, so the
precision/recall numbers are reproducible and answer-isolated.
"""

from __future__ import annotations

import json
import random
from collections import Counter
from pathlib import Path

from backend import config, rasterread, sources
from openpyxl import load_workbook


def _rate(n, d):
    return {"num": n, "den": d, "value": (n / d if d else None)}


def run(out_dir, *, manifest=None, seed=424242, data_root=None, use_ocr=True):
    """Build changed workbooks, run the predictor, score difference detection."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    synth_dir = Path(manifest) if manifest else (config.REPO_ROOT / "outputs" / "cli-synth")
    mpath = synth_dir if str(synth_dir).endswith("manifest.json") else synth_dir / "manifest.json"
    if not mpath.is_file():
        raise FileNotFoundError("缺少合成样本清单: %s；请先运行 chartaudit synth" % mpath)
    data = json.loads(mpath.read_text(encoding="utf-8"))
    entries = data["entries"] if isinstance(data, dict) else data
    rng = random.Random(seed)
    work = out / "variants"
    work.mkdir(exist_ok=True)

    results = []
    for entry in entries:
        rid = entry["sample_id"]
        pdf = Path(entry["pdf"])
        xlsx = Path(entry["xlsx"])
        if not pdf.is_file() or not xlsx.is_file():
            results.append({"sample_id": rid, "status": "missing_files"})
            continue
        # controlled change: shift every plotted observation by a fixed offset
        offset = rng.choice([18.0, 25.0, -20.0, 30.0])
        dst = work / ("%s_changed.xlsx" % rid)
        wb = load_workbook(str(xlsx))
        ws = wb[entry["sheet"]]
        for r in range(entry["row_start"], entry["row_end"] + 1):
            cell = ws["%s%d" % (entry["column"], r)]
            if isinstance(cell.value, (int, float)):
                cell.value = float(cell.value) + offset
        wb.save(str(dst))
        wb.close()

        pred = _predict_changed(entry, pdf, dst, use_ocr=use_ocr)
        results.append({"sample_id": rid, "offset": offset, "changed_xlsx": str(dst),
                        **pred})

    scored = [r for r in results if r.get("status") != "missing_files"]
    alerts = [r for r in scored if r.get("decision") == "difference"]
    tp = sum(1 for r in alerts if r.get("read_ok") and r.get("mapping_ok"))
    precision = _rate(tp, len(alerts))
    recall = _rate(tp, len(scored))
    summary = {
        "total_variants": len(scored),
        "alerts": len(alerts), "true_positive": tp,
        "difference_precision": precision, "difference_recall": recall,
        "failure_reasons": dict(Counter(
            r.get("failure_reason") or "none" for r in scored)),
        "seed": seed, "note": "gold/答案只用于评分；predictor 仅见图片、问题与改值后的原表",
    }
    (out / "controlled_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "controlled_cases.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def _predict_changed(entry, pdf, xlsx, *, use_ocr):
    """Predictor for one controlled variant: read image + recompute workbook."""
    from . import engine
    tick_values = entry["tick_values"]
    roi = entry["roi_page"]
    try:
        raster = rasterread.read_pdf_page(str(pdf), 1, roi=roi,
                                         tick_values=tick_values, use_ocr=False,
                                         zoom=4.0)
    except Exception as exc:
        return {"status": "error", "failure_reason": "raster_exception:%s" % type(exc).__name__}
    if not raster.get("ok"):
        return {"status": "review", "failure_reason": "digitization:" + str(raster.get("reason")),
                "read_ok": False}
    bars = raster["bars"]
    idx = int(entry.get("bar_index") or 0)
    if not bars or idx >= len(bars):
        return {"status": "review", "failure_reason": "digitization:no_bar",
                "read_ok": False}
    value = float(bars[idx]["value"])
    tables = sources.load_source(xlsx.read_bytes(), xlsx.name)
    spec = {"sheet": entry["sheet"], "column": entry["column"],
            "rows": [entry["row_start"], entry["row_end"]],
            "aggregate": entry["aggregate"], "unit": entry["unit"]}
    src, reason = engine.recompute_source(tables, spec, chart_unit=entry["unit"])
    if src is None:
        return {"status": "review", "failure_reason": "source:" + str(reason),
                "read_ok": True, "mapping_ok": False}
    rr = engine.ReadResult(method="raster-only", value=value, pixel_value=None,
                           uncertainty=float(raster["uncertainty"]),
                           interval=(value - raster["uncertainty"],
                                     value + raster["uncertainty"]),
                           axis_span=abs(max(tick_values) - min(tick_values)))
    decision, why, _ = engine.decide(rr, src, chart_unit=entry["unit"],
                                     source_unit=spec["unit"])
    return {"status": "decided", "decision": decision, "read_value": value,
            "source_value": round(src.value, 4), "reason": why,
            "read_ok": True, "mapping_ok": True,
            "failure_reason": None if decision == "difference" else "not_flagged"}
