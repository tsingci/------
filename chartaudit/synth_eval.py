"""Score the synthetic corpus independently (no gold in the predictor input).

The generator's annotation is the gold; the scorer is the only place that reads
``truth``.  The predictor gets the PDF, the question-like target name and the
author's XLSX -- the same inputs the CLI audit receives.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from backend import config, rasterread, sources

from . import engine

ABS2, ABS5 = 2.0, 5.0


def _rate(n, d):
    return {"num": n, "den": d, "value": (n / d if d else None)}


def run(manifest=None, *, out=None, limit=0):
    raw = Path(manifest) if manifest else (config.REPO_ROOT / "outputs" / "cli-synth" / "manifest.json")
    mpath = raw if str(raw).endswith("manifest.json") else raw / "manifest.json"
    entries = json.loads(mpath.read_text(encoding="utf-8"))["entries"]
    if limit:
        entries = entries[:limit]
    out_dir = Path(out) if out else mpath.parent / "eval"
    out_dir.mkdir(parents=True, exist_ok=True)
    cases, failures = [], []
    read = within2 = within5 = 0
    for e in entries:
        pdf, xlsx = Path(e["pdf"]), Path(e["xlsx"])
        if not pdf.is_file() or not xlsx.is_file():
            failures.append({"sample_id": e["sample_id"], "reason": "missing_files"})
            continue
        try:
            r = rasterread.read_pdf_page(str(pdf), 1, roi=e["roi_page"],
                                         tick_values=e["tick_values"],
                                         use_ocr=False, zoom=4.0)
        except Exception as exc:
            failures.append({"sample_id": e["sample_id"],
                             "reason": "raster_exception:%s" % type(exc).__name__})
            continue
        bars = r.get("bars") or []
        idx = int(e.get("bar_index") or 0)
        if not r.get("ok") or idx >= len(bars):
            failures.append({"sample_id": e["sample_id"],
                             "reason": r.get("reason") or "no_target_bar",
                             "transform": e["transform"]})
            continue
        value = float(bars[idx]["value"])
        err = abs(value - float(e["truth"]))
        read += 1
        within2 += err <= ABS2
        within5 += err <= ABS5
        # independent source recomputation (the CLI audit path)
        tables = sources.load_source(xlsx.read_bytes(), xlsx.name)
        spec = {"sheet": e["sheet"], "column": e["column"],
                "rows": [e["row_start"], e["row_end"]],
                "aggregate": e["aggregate"], "unit": e["unit"]}
        src, reason = engine.recompute_source(tables, spec, chart_unit=e["unit"])
        decision = None
        if src is not None:
            rr = engine.ReadResult(
                method="raster-only", value=value, pixel_value=None,
                uncertainty=float(r["uncertainty"]),
                interval=(value - r["uncertainty"], value + r["uncertainty"]),
                axis_span=abs(max(e["tick_values"]) - min(e["tick_values"])))
            decision = engine.decide(rr, src, chart_unit=e["unit"],
                                     source_unit=spec["unit"])[0]
        cases.append({"sample_id": e["sample_id"], "truth": e["truth"],
                      "read": round(value, 4), "abs_error": round(err, 4),
                      "within_2": err <= ABS2, "within_5": err <= ABS5,
                      "source_value": None if src is None else round(src.value, 4),
                      "decision": decision, "transform": e["transform"]})
        if err > ABS5 or decision != "consistent":
            failures.append({"sample_id": e["sample_id"], "reason": (
                "digitization:gt5" if err > ABS5 else "decision:%s" % decision),
                "abs_error": round(err, 4), "transform": e["transform"]})
    summary = {
        "total": len(entries), "reads": read,
        "coverage": _rate(read, len(entries)),
        "within_±2": _rate(within2, len(entries)),
        "within_±5": _rate(within5, len(entries)),
        "decisions": dict(Counter(c["decision"] for c in cases)),
        "failure_reasons": dict(Counter(f["reason"] for f in failures)),
        "by_transform": {
            key: {"n": sum(1 for c in cases if c["transform"].get(key) == val),
                  "within2": sum(1 for c in cases
                                 if c["transform"].get(key) == val and c["within_2"])}
            for key in ("grouped", "error_bars", "repeated_header", "missing_obs")
            for val in (True, False)
        },
    }
    (out_dir / "synth_metrics.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    (out_dir / "synth_cases.json").write_text(
        json.dumps(cases, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "synth_failures.json").write_text(
        json.dumps(failures, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary
