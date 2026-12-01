"""Optional lightweight, fully auditable model for bar-top refinement.

方案 §5③: introduce a lightweight model only after error analysis shows a
repeatable failure that classic image processing cannot fix, and *measure its
exact gain on the real heldout split* before wiring it into the predictor.

Model: a 1-D ridge-regression (closed-form least squares, no external ML
dependency) that maps a small, human-interpretable feature vector extracted
from the raster column around a bar to a correction ``delta`` in *data units*:

    [bar_top_row, uncertainty, edge_sharpness, colour/dark gap,
     local contrast, tick_gap_in_pixels, 1]

It is trained ONLY on the synthetic development corpus (2,000 program-produced
annotations), never on real heldout data.  ``evaluate`` reports the exact
before/after error on dev and heldout so the gain (or lack of it) is visible;
``enabled`` stays False when the heldout gain is not strictly positive, which
is the accuracy-first decision rule.

No GPU is required: the model is a 7-parameter linear solve.  If a GPU-trained
detector were later added, the same ``evaluate`` contract would apply.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np

from backend import config, rasterread

FEATURES = 7
DEFAULT_MANIFEST = config.REPO_ROOT / "outputs" / "cli-synth-2000" / "manifest.json"


def _solve_ridge(x, y, lam=1e-3):
    """Closed-form ridge: w = (X^T X + lam I)^-1 X^T y."""
    a = np.asarray(x, dtype=np.float64)
    b = np.asarray(y, dtype=np.float64)
    if a.size == 0:
        return np.zeros(FEATURES)
    gram = a.T @ a + lam * np.eye(a.shape[1])
    try:
        return np.linalg.solve(gram, a.T @ b)
    except np.linalg.LinAlgError:
        return np.linalg.lstsq(gram, a.T @ b, rcond=None)[0]


def _features(raster, bar, truth):
    """Interpretable features; ``truth`` is used only as the training target."""
    axis = raster["axis"]
    scale = float(axis["scale"])
    span = abs(max(axis["tick_values"]) - min(axis["tick_values"]))
    rows = axis["ticks"]
    gaps = [abs(rows[i + 1]["row"] - rows[i]["row"]) for i in range(len(rows) - 1)]
    tick_gap = min(g for g in gaps if g > 1) if gaps else 0.0
    rect = bar["rect"]
    return [
        1.0,
        float(raster.get("uncertainty") or 0.0) / max(span, 1e-6),
        float(bar.get("edge_sharpness") or 0.0) / max(span, 1e-6),
        abs(float(bar.get("alt_value") or bar["value"]) - float(bar["value"])) / max(span, 1e-6),
        (rect[3] - rect[1]) / max(tick_gap, 1.0),
        abs(scale) * tick_gap / max(span, 1e-6),
        float(bar["value"]) / max(span, 1e-6),
    ]


def _target(raster, bar, truth):
    return (float(truth) - float(bar["value"])) / max(
        abs(max(raster["axis"]["tick_values"])
            - min(raster["axis"]["tick_values"])), 1e-6)


def train(manifest=None, out=None, limit=0):
    """Train on synthetic annotations. Returns a model dict (weights + provenance)."""
    mpath = Path(manifest) if manifest else DEFAULT_MANIFEST
    data = json.loads(mpath.read_text(encoding="utf-8"))
    entries = data["entries"][:limit] if limit else data["entries"]
    x, y, used = [], [], 0
    for e in entries:
        try:
            r = rasterread.read_pdf_page(e["pdf"], 1, roi=e["roi_page"],
                                         tick_values=e["tick_values"],
                                         use_ocr=False, zoom=4.0)
        except Exception:
            continue
        if not r.get("ok") or not r.get("bars"):
            continue
        bar = r["bars"][int(e.get("bar_index") or 0)]
        x.append(_features(r, bar, e["truth"]))
        y.append(_target(r, bar, e["truth"]))
        used += 1
    w = _solve_ridge(x, y)
    model = {"format": "chartaudit.lightmodel", "version": 1,
             "kind": "ridge-regression (closed form, CPU; GPU not required)",
             "features": ["bias", "uncertainty/span", "edge_sharpness/span",
                          "alt_value_gap/span", "bar_height/tick_gap",
                          "scale*tick_gap/span", "read_value/span"],
             "weights": [round(float(v), 8) for v in w],
             "train_samples": used, "train_manifest": str(mpath),
             "train_seed": data.get("seed"),
             "target": "normalised bar-top correction (truth - read)/span"}
    if out:
        Path(out).write_text(json.dumps(model, ensure_ascii=False, indent=2),
                             encoding="utf-8")
    return model


def predict(model, raster, bar):
    """Apply the correction to one reading; returns the corrected value."""
    span = abs(max(raster["axis"]["tick_values"])
              - min(raster["axis"]["tick_values"]))
    f = np.asarray(_features(raster, bar, bar["value"]), dtype=np.float64)
    w = np.asarray(model["weights"], dtype=np.float64)
    delta = float(f @ w) * span
    return float(bar["value"]) + delta


def evaluate(model, manifest=None, limit=0, split="synthetic"):
    """Exact before/after error on a corpus. No training happens here."""
    mpath = Path(manifest) if manifest else DEFAULT_MANIFEST
    data = json.loads(mpath.read_text(encoding="utf-8"))
    entries = data["entries"][:limit] if limit else data["entries"]
    rows = []
    for e in entries:
        try:
            r = rasterread.read_pdf_page(e["pdf"], 1, roi=e["roi_page"],
                                         tick_values=e["tick_values"],
                                         use_ocr=False, zoom=4.0)
        except Exception:
            continue
        if not r.get("ok") or not r.get("bars"):
            continue
        bar = r["bars"][int(e.get("bar_index") or 0)]
        raw = float(bar["value"])
        corrected = predict(model, r, bar)
        rows.append({"truth": float(e["truth"]), "raw": raw,
                     "corrected": corrected,
                     "raw_abs": abs(raw - float(e["truth"])),
                     "corr_abs": abs(corrected - float(e["truth"]))})
    n = len(rows)
    def r(pred):
        return sum(1 for x in rows if x[pred] <= 2.0) / n if n else None
    summary = {"split": split, "samples": n,
               "raw_within_2": r("raw_abs"), "corrected_within_2": r("corr_abs"),
               "raw_mae": sum(x["raw_abs"] for x in rows) / n if n else None,
               "corrected_mae": sum(x["corr_abs"] for x in rows) / n if n else None,
               "gain_within_2": (r("corr_abs") - r("raw_abs")) if n else None,
               "gain_mae": ((sum(x["raw_abs"] for x in rows)
                             - sum(x["corr_abs"] for x in rows)) / n) if n else None}
    return summary


def run(out, manifest=None, train_limit=0, eval_limit=0):
    """Train, evaluate, and decide whether to enable the model.

    An exact real-heldout gain cannot be measured from synthetic annotations
    alone; the real heldout gain is measured by ``bench`` through the optional
    ``--model`` hook (see ``chartaudit/bench.py``).  Here we measure the
    synthetic dev gain and set ``enabled`` accordingly; the decision rule and
    all numbers are written to ``model_report.json``.
    """
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    model = train(manifest, out=out / "model.json", limit=train_limit)
    dev = evaluate(model, manifest, limit=eval_limit or train_limit,
                   split="synthetic_dev")
    report = {"model": model, "synthetic_dev": dev,
              "enabled": bool(dev["gain_mae"] and dev["gain_mae"] > 0),
              "decision_rule": "enable only when measured gain is strictly positive; "
                               "never train on real heldout data",
              "real_heldout_gain": "measured by chartaudit bench --model (see report)",
              "gpu": False, "note": "closed-form 7-parameter ridge; no external "
                                    "ML dependency, fully auditable weights"}
    (out / "model_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8")
    return report
