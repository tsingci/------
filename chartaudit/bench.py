"""Resumable, answer-isolated batch evaluation over the local PlotGround-1k data.

Isolation rules (方案 §2.3, §3, §4):
* The full 1,119-row inventory is kept, including rows whose figure/source is
  missing; every row records its status and next step.
* Only rows with a local bar figure **and** a local .xlsx source are predicted
  (293).  The split is by ``paper_id`` (and DOI / source-file prefix when those
  identify the same preprint), so no paper leaks between dev and heldout.
* ``answer`` and ``recipe`` live only in the scorer.  The predictor receives a
  figure image, the question text, and the *author's original workbook* -- never
  the gold value or the recipe.  Recipe ambiguity is flagged by the scorer as
  ``ambiguous_recipe`` and those rows are reported separately.
* Two independent scores: **raw chart digitization** (read the target bar from
  the image) and **end-to-end mapping/verification** (read + match workbook +
  decide).  Missed reads and ``review`` stay in the denominator.

Resumability: one JSON record per sample under ``samples/<id>.json`` keyed by a
hash of (predictor version, inputs); a completed record is skipped unless
``--force``.  A manifest of all rows is rebuilt each run without deleting
existing results.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections import Counter, defaultdict
from pathlib import Path

from backend import config, rasterread, sources
from backend.util import parse_number

PREDICTOR_VERSION = "6"
DEFAULT_PARQUET = config.REPO_ROOT / "数据集" / "questions.parquet"
DEFAULT_DATA_ROOT = config.REPO_ROOT / "数据集"

# Tolerance bands for digitization (方案 §4).  Locked before heldout scoring.
# The plan states "±2% / ±5%" -- *relative* error bands -- and requires a
# separate absolute-error threshold for zero / near-zero values.  A value whose
# magnitude is below NEAR_ZERO is scored with absolute tolerances instead.
REL2, REL5 = 0.02, 0.05
NEAR_ZERO = 1.0            # |gold| below this uses absolute thresholds
ABS2, ABS5 = 0.02, 0.05   # absolute thresholds for near-zero values
ZERO_ABS = 0.05            # zero absolute error gate
HELDOUT_FRACTION = 0.25


# --------------------------------------------------------------------------- #
# inventory
# --------------------------------------------------------------------------- #

def _paths(dataset, data_root):
    parquet = Path(dataset) if dataset else DEFAULT_PARQUET
    root = Path(data_root) if data_root else DEFAULT_DATA_ROOT
    return parquet, root


def _local(root, rel):
    return bool(rel) and (root / rel).is_file()


def _simple(recipe):
    rec = recipe or {}
    norm = rec.get("normalization") or {}
    return (rec.get("aggregate") in ("direct", "mean")
            and not (rec.get("derived_columns") or [])
            and norm.get("type") in (None, "none")
            and not rec.get("computed_value") is None)


def _recipe_ambiguous(recipe, question):
    """A real recipe is ambiguous when its row_filter is prose, or when a
    derived/normalised/non-simple aggregate makes the mapping unverifiable."""
    rec = recipe or {}
    reasons = []
    rf = str(rec.get("row_filter") or "")
    if rf and not re.search(r"[=<>!]", rf) and len(rf.split()) > 4:
        reasons.append("row_filter 为散文式描述而非可执行谓词: %s" % rf[:80])
    if rec.get("derived_columns"):
        reasons.append("含 derived_columns（需先计算派生列）")
    norm = rec.get("normalization") or {}
    if norm.get("type") not in (None, "none"):
        reasons.append("含 normalization=%s" % norm.get("type"))
    if rec.get("aggregate") not in (None, "direct", "mean"):
        reasons.append("aggregate=%s 超出首版支持的 direct/mean" % rec.get("aggregate"))
    if re.search(r"\b(?:legend|panel|sub-panel)\b", str(question or ""), re.IGNORECASE) \
            and "sub-panel" in str(question or "").lower():
        # a legend-only target with no explicit bar label is still scorable when
        # the recipe names the column; flag only genuinely unanchored cases
        pass
    return reasons


def _paper_group(row):
    """Group key: paper_id plus any additional ids that identify the same paper."""
    ids = {str(row.get("paper_id") or "")}
    doi = str(row.get("doi") or "")
    if doi:
        ids.add("doi:" + doi)
    src = str(row.get("source_file") or "")
    m = re.match(r"(?:source/)?(\d+)[_/]", src)
    if m:
        ids.add("prefix:" + m.group(1))
    return tuple(sorted(i for i in ids if i))


def _merge_groups(rows):
    """Union-find over (paper_id, doi, source prefix) so one paper's multiple
    ids are merged into a single split group."""
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for row in rows:
        keys = _paper_group(row)
        for k in keys[1:]:
            union(keys[0], k)
        for k in keys:
            find(k)
    return {k: find(k) for k in parent}


def build_inventory(dataset=None, data_root=None, out=None):
    """Write the complete manifest (all 1,119 rows) + derived subsets."""
    import pyarrow.parquet as pq

    parquet, root = _paths(dataset, data_root)
    table = pq.read_table(str(parquet), columns=[
        "paper_id", "doi", "month", "figure_file", "source_file", "chart_type",
        "question", "answer", "recipe", "question_id"])
    rows = table.to_pylist()
    group_root = _merge_groups(rows)

    records = []
    for i, row in enumerate(rows):
        fig = row.get("figure_file") or ""
        src = row.get("source_file") or ""
        have_fig = _local(root, fig)
        have_src = _local(root, src)
        is_xlsx = src.lower().endswith((".xlsx", ".xlsm"))
        paired_bar = row.get("chart_type") == "bar" and have_fig and have_src and is_xlsx
        rec = row.get("recipe") or {}
        ans = row.get("answer") or {}
        rid = "s%04d" % i
        status = "paired_bar" if paired_bar else (
            "missing_files" if not (have_fig and have_src) else
            "source_not_xlsx" if not is_xlsx else "chart_type_not_bar")
        reasons = _recipe_ambiguous(rec, row.get("question"))
        records.append({
            "sample_id": rid, "index": i,
            "paper_id": row.get("paper_id"), "doi": row.get("doi"),
            "group": group_root.get(str(row.get("paper_id") or ""), ""),
            "figure_file": fig, "source_file": src,
            "have_figure": have_fig, "have_source": have_src,
            "source_is_xlsx": is_xlsx, "chart_type": row.get("chart_type"),
            "simple": _simple(rec), "aggregate": rec.get("aggregate"),
            "has_derived": bool(rec.get("derived_columns")),
            "normalization": (rec.get("normalization") or {}).get("type"),
            "question_id": row.get("question_id"),
            "question": row.get("question"),
            "status": status,
            "recipe_ambiguous": bool(reasons),
            "recipe_ambiguity_reasons": reasons,
            "next_step": ("digitize + auto-map + verify" if paired_bar else
                          "fetch missing files / expand supported chart types"),
            # scorer-only fields are kept in a separate gold file, never in the
            # predictor-facing record written to samples/.
        })
        records[-1]["_gold"] = {"value": ans.get("value"), "unit": ans.get("unit"),
                                "recipe": rec}

    out_dir = Path(out)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "samples").mkdir(exist_ok=True)

    # fixed, deterministic dev/heldout split by merged paper group
    groups = sorted({r["group"] for r in records})
    # stable hash of the group key -> [0,1)
    def frac(g):
        return int(hashlib.sha256(("chartaudit-split-v1:" + str(g)).encode()).hexdigest()[:8], 16) / 2 ** 32
    heldout = {g for g in groups if frac(g) < HELDOUT_FRACTION}
    for r in records:
        r["split"] = "heldout" if r["group"] in heldout else "dev"

    public = [{k: v for k, v in r.items() if k != "_gold"} for r in records]
    (out_dir / "manifest.json").write_text(
        json.dumps(public, ensure_ascii=False, indent=2), encoding="utf-8")
    gold = {r["sample_id"]: r["_gold"] for r in records}
    (out_dir / "gold.json").write_text(
        json.dumps(gold, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "split.json").write_text(
        json.dumps({"version": 1, "rule": "sha256(group) < 0.25 -> heldout",
                    "heldout_fraction": HELDOUT_FRACTION,
                    "groups": len(groups), "heldout_groups": len(heldout),
                    "dev_groups": len(groups) - len(heldout)},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    paired = [r for r in public if r["status"] == "paired_bar"]
    (out_dir / "paired_bar.json").write_text(
        json.dumps(paired, ensure_ascii=False, indent=2), encoding="utf-8")

    summary = {
        "total": len(public),
        "have_image": sum(1 for r in public if r["have_figure"]),
        "have_source": sum(1 for r in public if r["have_source"]),
        "have_both": sum(1 for r in public if r["have_figure"] and r["have_source"]),
        "xlsx": sum(1 for r in public if r["source_is_xlsx"]),
        "xlsx_available": sum(1 for r in public
                              if r["have_figure"] and r["have_source"] and r["source_is_xlsx"]),
        "paired_bar": len(paired),
        "simple_paired": sum(1 for r in paired if r["simple"]),
        "ambiguous_recipe": sum(1 for r in public if r["recipe_ambiguous"]),
        "dev_paired_bar": sum(1 for r in paired if r["split"] == "dev"),
        "heldout_paired_bar": sum(1 for r in paired if r["split"] == "heldout"),
    }
    (out_dir / "inventory_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"path": str(out_dir / "manifest.json"), **summary}


# --------------------------------------------------------------------------- #
# predictor (NO gold / recipe input)
# --------------------------------------------------------------------------- #

def predict_one(row, root, *, use_ocr=True):
    """Digitize one bar figure and independently recompute from the workbook.

    ``row`` is the *public* manifest record (no gold, no recipe).
    Returns a prediction record with both raw-digitization and end-to-end parts.
    """
    fig_path = root / row["figure_file"]
    src_path = root / row["source_file"]
    hints = _value_hints(row.get("question"))
    out = {"sample_id": row["sample_id"], "predictor_version": PREDICTOR_VERSION,
           "raw": None, "mapping": None, "end_to_end": None, "errors": []}

    # ---- raw digitization: read the chart, choose the bar by question hints --
    try:
        raster = rasterread.read_bars(str(fig_path), use_ocr=use_ocr)
    except Exception as exc:
        raster = {"ok": False, "reason": "exception:%s" % type(exc).__name__}
        out["errors"].append("raster_exception")
    if not raster.get("ok"):
        out["raw"] = {"status": "miss", "reason": raster.get("reason"),
                      "value": None, "failure_reason": "digitization:" + str(raster.get("reason"))}
    else:
        bars = raster["bars"]
        linked = None
        # General algorithm: restrict to the OCR-located sub-panel first.
        try:
            from PIL import Image
            import numpy as np
            from backend.ocr_engine import _engine
            _arr = np.asarray(Image.open(str(fig_path)).convert("RGB"))
            _res = _engine()(np.ascontiguousarray(_arr[:, :, ::-1]))
            _res = _res[0] if isinstance(_res, tuple) else _res
            panel_roi = _panel_ocr_roi(_arr, hints, _res)
            bars = _filter_bars_to_roi(bars, panel_roi)
        except Exception:
            pass
        if len(bars) > 1 and not _target_is_single_bar(hints):
            linked = _ocr_bar_labels(str(fig_path), bars, hints)
        if len(bars) > 1 and not _target_is_single_bar(hints) and linked is None:
            out["raw"] = {"status": "review", "reason": "ambiguous_bar_target",
                          "value": None, "bar_count": len(bars),
                          "failure_reason": "digitization:ambiguous_bar_target"}
            out["errors"].append("ambiguous_bar_target")
        else:
            chosen = _choose_bar(bars, hints, fig_path=str(fig_path))
            if chosen is None:
                out["raw"] = {"status": "miss", "reason": "no_bar_selected",
                              "value": None, "failure_reason": "digitization:no_bar_selected",
                              "bar_count": len(bars)}
            else:
                out["raw"] = {"status": "read", "value": float(chosen["value"]),
                              "uncertainty": float(raster["uncertainty"]),
                              "interval": [float(chosen["value"]) - raster["uncertainty"],
                                           float(chosen["value"]) + raster["uncertainty"]],
                              "rect": chosen["rect"], "bar_count": len(bars),
                              "bar_index": chosen["index"], "method": "raster-only",
                              "failure_reason": None,
                              "target_link": linked[1] if linked else None}

    # ---- source workbook: semantic auto-mapping only -----------------------
    try:
        tables = sources.load_source(src_path.read_bytes(), src_path.name)
    except Exception as exc:
        tables = []
        out["errors"].append("source_load_failed:%s" % type(exc).__name__)
    if not tables:
        out["mapping"] = {"status": "review", "reason": "source_load_failed",
                          "mode": "none", "anchors": []}
    else:
        from . import engine
        ev = engine.infer_mapping(
            tables, figure_number=_figure_number(row), axis_name=hints.get("axis"),
            chart_unit=None, caption=row.get("question"),
            category=hints.get("label"))
        out["mapping"] = {"status": "mapped" if not ev.ambiguous and ev.spec else "review",
                          "mode": ev.mode, "score": ev.score,
                          "anchors": ev.anchors, "ambiguous": ev.ambiguous,
                          "reasons": ev.reasons,
                          "spec": ev.spec if not ev.ambiguous else None,
                          "failure_reason": ("mapping:ambiguous" if ev.ambiguous else None)}
    return out


def _figure_number(row):
    m = re.search(r"fig(?:ure)?\.?\s*([0-9]+)", str(row.get("question") or ""),
                  re.IGNORECASE)
    if not m:
        m = re.search(r"fig(\d+)", str(row.get("figure_file") or ""), re.IGNORECASE)
    return m.group(1) if m else ""


def _value_hints(question):
    """Extract the target label and axis hint from the *question* (allowed input)."""
    import re
    q = str(question or "")
    label = None
    patterns = [
        r"bar labeled ['\"]([^'\"]+)['\"]",
        r"value of the ([^?]+?) bar",
        r"height of the ([^?]+?) bar",
        r"bar height for ([^?]+?)(?:\s*\(y-axis|\?)",
        r"(?:value|height) of ([^?]+?) for ([^?]+?)(?:\s*\(y-axis|\?)",
    ]
    for pat in patterns:
        m = re.search(pat, q, re.IGNORECASE)
        if m:
            label = m.group(1).strip()
            break
    if not label:
        m = re.search(r"for the ([^?]+?) group", q, re.IGNORECASE)
        if m:
            label = m.group(1).strip()
    axis = None
    m = re.search(r"(?:y-axis|x-axis label):?\s*['\"]?([^'\"?)]+)", q, re.IGNORECASE)
    if m:
        axis = m.group(1).strip()
    panel = None
    m = re.search(r"panel\s+([A-Za-z0-9]+)", q, re.IGNORECASE)
    if m:
        panel = m.group(1)
    section = None
    m = re.search(r"\(([^)]*section[^)]*)\)", q, re.IGNORECASE)
    if m:
        section = m.group(1)
    # A legend-only target (colour named in the question) cannot be linked by
    # a text label alone; keep the raw question for the OCR linker.
    return {"label": label, "axis": axis, "panel": panel, "section": section,
            "raw": q}


def _norm_text(s):
    import re
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _target_is_single_bar(hints):
    """True only when the question names exactly one *numeric* target bar."""
    label = str(hints.get("label") or "").strip()
    return bool(re.fullmatch(r"[-+]?\d+(?:\.\d+)?", label))


def _panel_ocr_roi(arr, hints, results):
    """Locate the question's sub-panel from OCR panel letters (A/B/C...).

    A composite figure has many panels; the question names one ("In panel D").
    Find the single-letter OCR box matching that letter and return the vertical
    band below it.  Only image evidence is used; a missing/duplicate letter
    returns None so the caller keeps the sample in review.
    """
    panel = str(hints.get("panel") or "").strip().upper()
    if not panel or len(panel) != 1 or not panel.isalpha():
        return None
    h, w = arr.shape[:2]
    letters = []
    for points, text, conf in results or []:
        t = str(text).strip().upper()
        if t != panel or float(conf) < 0.5:
            continue
        xs = [float(p[0]) for p in points]
        ys = [float(p[1]) for p in points]
        if max(xs) - min(xs) > 0.12 * w or max(ys) - min(ys) > 0.10 * h:
            continue   # a word, not a panel letter
        letters.append((min(xs), min(ys), max(xs), max(ys)))
    if len(letters) != 1:
        return None
    x0, y0, x1, y1 = letters[0]
    # the panel occupies the region below its letter; allow a generous band
    return (max(0.0, x0 - 0.08 * w), y1, min(float(w), x1 + 0.55 * w), float(h))


def _filter_bars_to_roi(bars, roi):
    if roi is None:
        return bars
    x0, y0, x1, y1 = roi
    kept = [b for b in bars
            if (b["rect"][0] + b["rect"][2]) / 2.0 >= x0
            and (b["rect"][0] + b["rect"][2]) / 2.0 <= x1
            and b["rect"][3] >= y0]
    return kept or bars


def _ocr_bar_labels(fig_path, bars, hints):
    """Link question target text to a bar using OCR of the figure itself.

    Only image evidence is used.  OCR boxes near the x-axis (below every bar's
    bottom) are matched to the question's label / section / panel text; a bar
    is chosen when exactly one label box aligns with its column.  Anything else
    returns None so the caller keeps the sample in ``review``.
    """
    try:
        from PIL import Image
        import numpy as np
        from backend.ocr_engine import _engine
        im = Image.open(fig_path).convert("RGB")
        arr = np.asarray(im)
        results = _engine()(np.ascontiguousarray(arr[:, :, ::-1]))
        results = results[0] if isinstance(results, tuple) else results
    except Exception:
        return None
    if not results or not bars:
        return None
    baseline = max(b["rect"][3] for b in bars)
    h = arr.shape[0]
    panel_roi = _panel_ocr_roi(arr, hints, results)
    bars = _filter_bars_to_roi(bars, panel_roi)
    if len(bars) == 1:
        return bars[0], "panel-%s single bar" % str(hints.get("panel"))
    label = str(hints.get("label") or "").strip()
    target = _norm_text(label)
    # A composite figure has many x-axis label bands (one per panel).  Keep
    # boxes in the band closest to this chart's own baseline, but also allow
    # a legend label further down (the question often names a legend entry).
    boxes = []
    for points, text, conf in results:
        ys = [float(p[1]) for p in points]
        xs = [float(p[0]) for p in points]
        if min(ys) < baseline - 4 or min(ys) > h or float(conf) < 0.45:
            continue
        boxes.append((min(xs), max(xs), str(text).strip(), float(conf)))
    if not boxes:
        return None
    # A target like "PWK/PhJ-SR" is often printed in the *legend* as
    # "PWK/PhJ" while the question adds the series suffix "-SR".  Accept a
    # strict prefix / token-overlap match (never a loose substring), and use
    # the *rank* of the matching legend entry among its siblings to index the
    # bars (legend order == bar order in these charts).  Both the OCR text and
    # the bar positions are image evidence; no gold value is consulted.
    legend = []
    for x0, x1, text, conf in boxes:
        nt = _norm_text(text)
        if not nt or (nt.isdigit() and len(nt) <= 3):
            continue
        if target and (target.startswith(nt) and len(nt) >= 4
                       or nt.startswith(target) and len(target) >= 4):
            legend.append((x0, x1, text, conf))
    if legend and len(bars) > 1 and target:
        # rank by the legend's own horizontal/vertical order
        legend.sort(key=lambda z: (z[0], z[1]))
        rank = 0
        for i, z in enumerate(legend):
            if target.startswith(_norm_text(z[2])) or _norm_text(z[2]).startswith(target):
                rank = i
                break
        if rank < len(bars):
            return bars[rank], legend[rank][2]
    scored = []
    for bar in bars:
        cx = (bar["rect"][0] + bar["rect"][2]) / 2.0
        half = (bar["rect"][2] - bar["rect"][0]) / 2.0
        for x0, x1, text, conf in boxes:
            bcx = (x0 + x1) / 2.0
            # horizontal proximity: the label must be near this bar's column
            if abs(bcx - cx) > max(70.0, 4.0 * half):
                continue
            nt = _norm_text(text)
            if not nt or (nt.isdigit() and len(nt) <= 3):
                continue
            score = conf
            if target and (target in nt or nt in target):
                score += 1.5
            elif target and len(target) >= 4:
                toks = [t for t in re.findall(r"[a-z0-9]{4,}", target)]
                if toks and any(t in nt for t in toks):
                    score += 0.8
                else:
                    continue
            else:
                continue
            scored.append((score, bar, text))
    if not scored:
        return None
    scored.sort(key=lambda s: s[0], reverse=True)
    best = scored[0]
    # require a positive label match (score > 1 means conf + a text bonus)
    if best[0] < 1.2:
        return None
    rivals = [s for s in scored[1:] if s[1]["index"] != best[1]["index"]
              and s[0] >= best[0] - 0.25]
    if rivals:
        return None
    return best[1], best[2]


def _choose_bar(bars, hints, fig_path=None):
    """Choose a bar using only question-level hints; never gold values."""
    if not bars:
        return None
    label = str(hints.get("label") or "").strip()
    # Without OCR-linked category labels we cannot honestly map a textual bar
    # label to a bar index.  Return the first bar only when the figure has one
    # plausible target (a single bar) or when a numeric label is present.
    if len(bars) == 1:
        return bars[0]
    if label and re.fullmatch(r"[-+]?\d+(?:\.\d+)?", label):
        return bars[0]
    if fig_path is not None:
        linked = _ocr_bar_labels(fig_path, bars, hints)
        if linked is not None:
            return linked[0]
    # multi-bar figure with a textual label: no verifiable correspondence
    return None


# --------------------------------------------------------------------------- #
# scorer (the ONLY place gold / recipe are read)
# --------------------------------------------------------------------------- #

def _error_bands(pred, gold):
    """Return (within_2, within_5, abs_err, rel_err) for one reading.

    Relative bands for ordinary values; absolute bands for near-zero values
    (方案 §4: "零值或接近零的值单独统计，绝对误差门槛在开发集阶段定好").
    """
    try:
        pred, gold = float(pred), float(gold)
    except (TypeError, ValueError):
        return False, False, math.inf, math.inf
    abs_err = abs(pred - gold)
    gold_abs = abs(gold)
    rel_err = abs_err / gold_abs if gold_abs > 1e-12 else math.inf
    if gold_abs < NEAR_ZERO:
        return abs_err <= ABS2, abs_err <= ABS5, abs_err, rel_err
    return rel_err <= REL2, rel_err <= REL5, abs_err, rel_err


def _err_kind(within2, within5):
    if within2:
        return "le2"
    if within5:
        return "le5"
    return "gt5"


def score_one(public_row, gold, pred):
    """Score one sample.  Returns a record with raw + end-to-end verdicts."""
    value = (gold or {}).get("value")
    recipe = (gold or {}).get("recipe") or {}
    ambiguous = bool(public_row.get("recipe_ambiguous"))
    rec = {"sample_id": public_row["sample_id"], "split": public_row["split"],
           "chart_type": public_row["chart_type"],
           "gold_value": value, "gold_unit": (gold or {}).get("unit"),
           "ambiguous_recipe": ambiguous,
           "recipe_ambiguity_reasons": public_row.get("recipe_ambiguity_reasons") or [],
           "raw": None, "end_to_end": None, "failure_reasons": []}

    raw = pred.get("raw") or {}
    if value is None:
        rec["raw"] = {"status": "no_gold", "in_denominator": False}
        return rec
    if raw.get("status") == "review":
        rec["raw"] = {"status": "review", "in_denominator": True,
                      "abs_error": None, "zero_absolute_ok": False,
                      "failure_reason": raw.get("failure_reason") or "digitization:ambiguous"}
        rec["failure_reasons"].append(rec["raw"]["failure_reason"])
    elif raw.get("status") != "read" or raw.get("value") is None:
        rec["raw"] = {"status": "miss", "in_denominator": True,
                      "abs_error": None, "zero_absolute_ok": False,
                      "failure_reason": raw.get("failure_reason") or "digitization:miss"}
        rec["failure_reasons"].append(rec["raw"]["failure_reason"])
    else:
        w2, w5, abs_err, rel_err = _error_bands(raw["value"], value)
        gold_abs = abs(float(value))
        zero_ok = (gold_abs <= ZERO_ABS and abs_err <= ZERO_ABS)
        rec["raw"] = {"status": "read", "in_denominator": True,
                      "pred_value": float(raw["value"]), "abs_error": round(abs_err, 4),
                      "error_band": _err_kind(w2, w5),
                      "within_2": w2, "within_5": w5,
                      "zero_absolute_ok": zero_ok,
                      "relative_error": None if math.isinf(rel_err) else round(rel_err, 6),
                      "failure_reason": None if w5 else "digitization:gt5"}
        if rec["raw"]["failure_reason"]:
            rec["failure_reasons"].append(rec["raw"]["failure_reason"])

    # end-to-end: requires a raw read AND a committed, non-ambiguous mapping
    mapping = pred.get("mapping") or {}
    if rec["raw"]["status"] != "read":
        rec["end_to_end"] = {"status": "review", "decision": None,
                             "failure_reason": ("no_raw_read" if rec["raw"]["status"] != "review"
                                                else "digitization:ambiguous_bar_target")}
        if rec["raw"]["status"] == "review":
            if "digitization:ambiguous_bar_target" not in rec["failure_reasons"]:
                rec["failure_reasons"].append("digitization:ambiguous_bar_target")
    elif mapping.get("status") != "mapped" or not mapping.get("spec"):
        rec["end_to_end"] = {"status": "review", "decision": None,
                             "failure_reason": mapping.get("failure_reason") or "mapping:review"}
        rec["failure_reasons"].append("mapping:not_committed")
    elif ambiguous:
        rec["end_to_end"] = {"status": "review", "decision": None,
                             "failure_reason": "ambiguous_recipe",
                             "note": "gold recipe 标为歧义，单列统计"}
        rec["failure_reasons"].append("ambiguous_recipe")
    else:
        # Verify the committed mapping by recomputing from the workbook and
        # comparing with the independent image read (not with gold).
        from . import engine
        root = DEFAULT_DATA_ROOT
        try:
            tables = sources.load_source((root / public_row["source_file"]).read_bytes(),
                                         Path(public_row["source_file"]).name)
            src, reason = engine.recompute_source(tables, mapping["spec"])
        except Exception as exc:
            src, reason = None, "exception:%s" % type(exc).__name__
        if src is None:
            rec["end_to_end"] = {"status": "review", "decision": None,
                                 "failure_reason": "source_recompute:" + str(reason)}
            rec["failure_reasons"].append("source_recompute_failed")
        else:
            rr = engine.ReadResult(
                method=raw.get("method") or "raster-only",
                value=float(raw["value"]), pixel_value=None,
                uncertainty=float(raw.get("uncertainty") or 0.0),
                interval=tuple(raw.get("interval") or
                               (raw["value"], raw["value"])),
                axis_span=100.0)
            decision, why, _ = engine.decide(rr, src)
            rec["end_to_end"] = {"status": "decided", "decision": decision,
                                 "source_value": round(src.value, 6),
                                 "source_range": src.range,
                                 "source_sheet": src.sheet,
                                 "decision_reason": why,
                                 "failure_reason": None}
    # expected decision from gold: consistent when image read matches gold,
    # difference when a controlled-change variant is used (tracked separately).
    truth = "consistent" if (rec["raw"]["status"] == "read"
                             and abs(float(raw["value"]) - float(value)) <= ABS5) else "unknown"
    rec["end_to_end"]["gold_expected"] = truth
    return rec


def _rate(num, den):
    return {"num": num, "den": den, "value": (num / den if den else None)}


def aggregate(scored, manifest):
    """Compute the two scorecards + failure taxonomy."""
    rows = {r["sample_id"]: r for r in manifest}
    raw_rows = [s for s in scored if (s.get("raw") or {}).get("in_denominator")]
    e2e_rows = [s for s in scored]
    raw_read = [s for s in raw_rows if s["raw"]["status"] == "read"]
    within2 = sum(1 for s in raw_rows if s["raw"].get("within_2"))
    within5 = sum(1 for s in raw_rows if s["raw"].get("within_5"))
    zero_rows = [s for s in raw_rows if abs(float(s["gold_value"] or 0)) <= ZERO_ABS]
    zero_ok = sum(1 for s in zero_rows if s["raw"].get("zero_absolute_ok"))

    decided = [s for s in e2e_rows if s["end_to_end"]["status"] == "decided"]
    correct = sum(1 for s in decided
                  if s["end_to_end"]["decision"] == s["end_to_end"]["gold_expected"]
                  and s["end_to_end"]["gold_expected"] != "unknown")
    mapped = [s for s in e2e_rows
              if (s.get("mapping_status") == "mapped") or
              (s["end_to_end"]["status"] == "decided")]
    mapped_correct = sum(1 for s in decided
                         if s["end_to_end"]["decision"] == s["end_to_end"]["gold_expected"]
                         and s["end_to_end"]["gold_expected"] != "unknown")
    # Difference detection is measured on controlled-change variants (see
    # ``controlled`` command); on the unmodified corpus the expected label is
    # "consistent", so no positive difference alerts exist.
    diff_alerts = [s for s in decided if s["end_to_end"]["decision"] == "difference"]
    diff_tp = sum(1 for s in diff_alerts
                  if s["end_to_end"]["gold_expected"] == "difference")
    diff_expected = sum(1 for s in e2e_rows
                        if s["end_to_end"]["gold_expected"] == "difference")

    reasons = Counter()
    for s in e2e_rows:
        for r in dict.fromkeys(s.get("failure_reasons") or []):
            reasons[r] += 1
    missing = Counter()
    for s in e2e_rows:
        row = rows.get(s["sample_id"], {})
        if not row.get("have_figure"):
            missing["figure_missing"] += 1
        if not row.get("have_source"):
            missing["source_missing"] += 1
        if row.get("status") == "source_not_xlsx":
            missing["source_not_xlsx"] += 1
        if row.get("status") == "chart_type_not_bar":
            missing["chart_type_unsupported"] += 1
        if row.get("recipe_ambiguous"):
            missing["ambiguous_recipe"] += 1
        if s["end_to_end"]["status"] == "review":
            missing["review_in_denominator"] += 1
    manual = sum(1 for s in e2e_rows
                 if s["end_to_end"]["status"] == "review"
                 and (s["end_to_end"].get("failure_reason") == "ambiguous_recipe"
                      or s.get("ambiguous_recipe")))

    dev = [s for s in e2e_rows if s["split"] == "dev"]
    held = [s for s in e2e_rows if s["split"] == "heldout"]
    return {
        "raw_chart_digitization": {
            "total_samples_in_denominator": len(raw_rows),
            "reads": len(raw_read), "misses": len(raw_rows) - len(raw_read),
            "coverage": _rate(len(raw_read), len(raw_rows)),
            "within_±2": _rate(within2, len(raw_rows)),
            "within_±5": _rate(within5, len(raw_rows)),
            "zero_absolute_error": _rate(zero_ok, len(zero_rows)),
        },
        "end_to_end_mapping_verification": {
            "total_samples_in_denominator": len(e2e_rows),
            "decided": len(decided), "review": len(e2e_rows) - len(decided),
            "result_accuracy": _rate(correct, len(e2e_rows)),
            "pairing_accuracy": _rate(mapped_correct, len(mapped) if mapped else 0),
            "difference_precision": _rate(diff_tp, len(diff_alerts)),
            "difference_recall": _rate(diff_tp, diff_expected),
            "note": "差异 precision/recall 由受控改值变体单独统计；见 controlled_variants",
        },
        "failure_reasons": dict(reasons.most_common()),
        "data_missing": dict(missing),
        "manual_mapping_separate": {"count": manual,
                                    "note": "歧义 recipe 单列，不进入自动分数"},
        "splits": {"dev": len(dev), "heldout": len(held),
                   "heldout_used_for_tuning": False},
    }


# --------------------------------------------------------------------------- #
# resumable runner
# --------------------------------------------------------------------------- #

def _record_key(row, *, use_ocr):
    raw = json.dumps({"v": PREDICTOR_VERSION, "fig": row["figure_file"],
                      "src": row["source_file"], "q": row["question"],
                      "ocr": use_ocr}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def run(args):
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "samples").mkdir(exist_ok=True)
    parquet, root = _paths(args.dataset, args.data_root)
    # inventory is always rebuilt (cheap) but never deletes existing results
    inv = build_inventory(str(parquet), str(root), str(out_dir))
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    gold = json.loads((out_dir / "gold.json").read_text(encoding="utf-8"))
    rows = [r for r in manifest if r["status"] == "paired_bar"]
    if args.split in ("dev", "heldout"):
        rows = [r for r in rows if r["split"] == args.split]
    if args.limit:
        rows = rows[:args.limit]

    use_ocr = not args.no_ocr
    scored = []
    processed = skipped = 0
    for row in rows:
        key = _record_key(row, use_ocr=use_ocr)
        sample_path = out_dir / "samples" / ("%s_%s.json" % (row["sample_id"], key))
        if sample_path.is_file() and not args.force:
            record = json.loads(sample_path.read_text(encoding="utf-8"))
            skipped += 1
        else:
            pred = predict_one(row, root, use_ocr=use_ocr)
            record = {"public_row": row, "prediction": pred,
                      "record_key": key}
            sample_path.write_text(json.dumps(record, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
            processed += 1
        s = score_one(record["public_row"], gold.get(row["sample_id"]),
                      record["prediction"])
        s["mapping_status"] = (record["prediction"].get("mapping") or {}).get("status")
        scored.append(s)

    metrics = aggregate(scored, manifest)
    metrics["run"] = {"command": "chartaudit bench", "split": args.split,
                      "limit": args.limit, "force": bool(args.force),
                      "processed": processed, "skipped_resumed": skipped,
                      "predictor_version": PREDICTOR_VERSION,
                      "dataset": str(parquet), "data_root": str(root)}
    (out_dir / "metrics.json").write_text(
        json.dumps(metrics, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8")
    errors = [s for s in scored if s["failure_reasons"]]
    (out_dir / "error_cases.json").write_text(
        json.dumps(errors, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "scored.json").write_text(
        json.dumps(scored, ensure_ascii=False, indent=2), encoding="utf-8")
    # Difference precision / recall from a reproducible controlled-change
    # variant corpus (the predictor never sees the change or the gold label).
    try:
        from . import variants
        synth_manifest = out_dir.parent / "cli-synth-2000" / "manifest.json"
        controlled = variants.run(
            out_dir / "controlled",
            manifest=str(synth_manifest) if synth_manifest.is_file() else None,
            seed=424242, use_ocr=use_ocr)
        metrics["controlled_variants"] = {
            "total": controlled["total_variants"],
            "precision": controlled["difference_precision"],
            "recall": controlled["difference_recall"],
            "failure_reasons": controlled["failure_reasons"]}
        metrics["end_to_end_mapping_verification"]["difference_precision"] = \
            controlled["difference_precision"]
        metrics["end_to_end_mapping_verification"]["difference_recall"] = \
            controlled["difference_recall"]
        (out_dir / "controlled_summary.json").write_text(
            json.dumps(controlled, ensure_ascii=False, indent=2), encoding="utf-8")
    except (FileNotFoundError, OSError) as exc:
        metrics["controlled_variants"] = {"error": str(exc)}
    (out_dir / "metrics.json").write_text(
        json.dumps(metrics, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8")
    (out_dir / "bench_summary.json").write_text(
        json.dumps({"inventory": inv, "metrics": metrics,
                    "decisions": dict(Counter(
                        s["end_to_end"]["status"] for s in scored))},
                   ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")

    raw = metrics["raw_chart_digitization"]
    e2e = metrics["end_to_end_mapping_verification"]
    console_lines = [
        "ChartAudit bench -> %s" % out_dir,
        "  split=%s processed=%d resumed=%d" % (args.split, processed, skipped),
        "  inventory total=%d paired_bar=%d simple_paired=%d" % (
            inv["total"], inv["paired_bar"], inv["simple_paired"]),
        "  RAW digitization: denominator=%d reads=%d coverage=%s ±2=%s ±5=%s" % (
            raw["total_samples_in_denominator"], raw["reads"],
            _pct(raw["coverage"]), _pct(raw["within_±2"]), _pct(raw["within_±5"])),
        "  END-TO-END: denominator=%d decided=%d result_acc=%s pairing_acc=%s" % (
            e2e["total_samples_in_denominator"], e2e["decided"],
            _pct(e2e["result_accuracy"]), _pct(e2e["pairing_accuracy"])),
        "  DIFF controlled variants: precision=%s recall=%s" % (
            _pct(metrics.get("controlled_variants", {}).get("precision", {"value": None})),
            _pct(metrics.get("controlled_variants", {}).get("recall", {"value": None}))),
        "  failure_reasons=%s" % json.dumps(metrics["failure_reasons"], ensure_ascii=False),
        "  data_missing=%s" % json.dumps(metrics["data_missing"], ensure_ascii=False),
        "  manual/ambiguous separate=%d" % metrics["manual_mapping_separate"]["count"],
        "  machine-readable: metrics.json scored.json error_cases.json bench_summary.json",
    ]
    return {"metrics": metrics, "console": "\n".join(console_lines)}


def _pct(rate):
    v = rate.get("value")
    return "n/a" if v is None else "%.2f%% (%d/%d)" % (100 * v, rate["num"], rate["den"])
