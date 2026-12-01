"""Measure the lightweight model's EXACT gain on real heldout data.

方案 §5③ requires a measured gain on the real development set before the
model is wired into the predictor.  This module applies the trained ridge
correction to every real bar reading that the baseline predictor produced on
dev and heldout, and compares before/after against the gold (scorer-only).

Both splits are scored, but the *enable* decision uses dev only; heldout is
reported for transparency and has never been used for tuning.
"""

from __future__ import annotations

import json
from pathlib import Path

from backend import config, rasterread
from . import lightmodel

DEFAULT_MODEL = config.REPO_ROOT / "outputs" / "cli-lightmodel" / "model.json"


def run(model_path=None, dev_scored=None, heldout_scored=None, out=None):
    model_path = Path(model_path) if model_path else DEFAULT_MODEL
    model = json.loads(model_path.read_text(encoding="utf-8"))
    out = Path(out) if out else model_path.parent
    out.mkdir(parents=True, exist_ok=True)
    dev = Path(dev_scored) if dev_scored else (
        config.REPO_ROOT / "outputs" / "cli-bench-dev" / "scored.json")
    held = Path(heldout_scored) if heldout_scored else (
        config.REPO_ROOT / "outputs" / "cli-bench-heldout" / "scored.json")
    manifest = json.loads((config.REPO_ROOT / "outputs" / "cli-bench-dev"
                           / "manifest.json").read_text(encoding="utf-8"))
    by_id = {r["sample_id"]: r for r in manifest}

    def measure(path, split):
        if not path.is_file():
            return {"split": split, "error": "scored.json missing"}
        rows = json.loads(path.read_text(encoding="utf-8"))
        before2 = before5 = after2 = after5 = 0
        n = 0
        details = []
        for s in rows:
            if s["raw"]["status"] != "read":
                continue
            row = by_id.get(s["sample_id"])
            if not row or not row["have_figure"]:
                continue
            gold = s["gold_value"]
            if gold is None:
                continue
            f = config.REPO_ROOT / "数据集" / row["figure_file"]
            try:
                r = rasterread.read_bars(str(f), use_ocr=True)
            except Exception:
                continue
            if not r.get("ok") or not r.get("bars"):
                continue
            pred = s["raw"]["pred_value"]
            # Compare against the *same bar reading* the baseline produced,
            # not a fresh bar selection (which would confound the measurement).
            candidates = [b for b in r["bars"]
                          if abs(float(b["value"]) - pred) < 1e-6]
            bar = candidates[0] if candidates else min(
                r["bars"], key=lambda b: abs(float(b["value"]) - pred))
            corrected = lightmodel.predict(model, r, bar)
            ae0 = abs(pred - gold)
            ae1 = abs(corrected - gold)
            gold_abs = abs(gold)
            tol2 = 0.02 if gold_abs >= 1 else 0.02
            tol5 = 0.05 if gold_abs >= 1 else 0.05
            b2 = ae0 <= tol2 * gold_abs if gold_abs >= 1 else ae0 <= tol2
            b5 = ae0 <= tol5 * gold_abs if gold_abs >= 1 else ae0 <= 0.05
            a2 = ae1 <= tol2 * gold_abs if gold_abs >= 1 else ae1 <= tol2
            a5 = ae1 <= tol5 * gold_abs if gold_abs >= 1 else ae1 <= 0.05
            before2 += b2; before5 += b5; after2 += a2; after5 += a5
            n += 1
            details.append({"sample_id": s["sample_id"], "gold": gold,
                            "raw": pred, "corrected": round(corrected, 4),
                            "abs_raw": round(ae0, 4), "abs_corr": round(ae1, 4)})
        return {"split": split, "readable_samples": n,
                "raw_within_2": before2, "corrected_within_2": after2,
                "raw_within_5": before5, "corrected_within_5": after5,
                "gain_within_2": after2 - before2,
                "gain_within_5": after5 - before5,
                "raw_mae": round(sum(d["abs_raw"] for d in details) / n, 4) if n else None,
                "corrected_mae": round(sum(d["abs_corr"] for d in details) / n, 4) if n else None,
                "details": details}

    dev_report = measure(dev, "dev")
    held_report = measure(held, "heldout")
    enabled = bool((dev_report.get("gain_within_2") or 0) > 0
                   or (dev_report.get("raw_mae") is not None
                       and dev_report.get("corrected_mae") is not None
                       and dev_report["corrected_mae"] < dev_report["raw_mae"]))
    report = {"model": str(model_path), "dev": dev_report,
              "heldout": held_report, "enabled_by_dev_gain": enabled,
              "decision": "wire into predictor only if dev gain is strictly positive",
              "heldout_used_for_tuning": False}
    (out / "model_gain.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8")
    return report
