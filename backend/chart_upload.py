"""Generic single-chart upload MVP: read bars, map to source by TEXT evidence only.

Scope (deliberately narrow):
* input MUST be one ordinary linear vertical-bar chart (PNG/JPEG), preferably an
  already-cropped single panel. Composite figures are NOT supported.
* source MUST be an XLSX with a clear header row.
* supported source layouts: (a) wide direct table: category in a column header
  and series in a row header; (b) long table with an explicit mean/average
  column when a category has several rows.
* mapping NEVER uses numeric similarity. Only sheet name, header text, category,
  series labels read from the IMAGE, and axis unit text are used. Ties / unclear
  aggregation / missing label -> review. Series are NEVER inferred from Excel.
"""

from __future__ import annotations

import io
import math
import re
from collections import defaultdict

import numpy as np
from PIL import Image
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from . import bar_fill, rasterread

REL5 = 0.05
NEAR_ZERO = 1.0
ABS5 = 0.05
MAX_ROWS = 20000
MAX_COLS = 60
MEAN_WORDS = ("mean", "average", "avg", "均值", "平均")
UNIT_WORDS = ("%", "percent", "degs", "count", "unit", "cells", "genes", "fold", "ratio", "log", "倍", "个", "率")


class ChartUploadError(ValueError):
    pass


def _norm(text):
    """Strict normalization: lowercase alphanumeric/CJK only; numeric allowed."""
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", str(text or "").lower())


def _label_match(text, label):
    """STRICT equality of normalized labels. No substring (Control != TreatedControl)."""
    a, b = _norm(text), _norm(label)
    return bool(a) and bool(b) and a == b


def _ocr_boxes(arr):
    from .ocr_engine import _engine
    results = _engine()(np.ascontiguousarray(arr[:, :, ::-1]))
    results = results[0] if isinstance(results, tuple) else results
    out = []
    for points, text, conf in results or []:
        xs = [float(p[0]) for p in points]
        ys = [float(p[1]) for p in points]
        out.append({
            "text": str(text).strip(),
            "cx": (min(xs) + max(xs)) / 2.0, "cy": (min(ys) + max(ys)) / 2.0,
            "x0": min(xs), "x1": max(xs), "y0": min(ys), "y1": max(ys),
            "conf": float(conf),
        })
    return out


def _color_distance(a, b):
    return sum((float(x) - float(y)) ** 2 for x, y in zip(a, b)) ** 0.5


def _legend_series(arr, result, boxes):
    """Read series names from legend swatch colors in the IMAGE only.

    Returns (series_labels, reason).  A legend is usable only when we see >= 2
    distinct bar fills and exactly one legend swatch per color with a text label.
    If no reliable legend is found, series stays unknown (never from Excel).
    """
    bars = result["bars"]
    fills = [tuple(b.get("fill_rgb") or ()) for b in bars]
    uniq = []
    for f in fills:
        if not any(_color_distance(f, u) < 0.12 for u in uniq):
            uniq.append(f)
    if len(uniq) < 2:
        return None, "图中只有一个填充色，系列未知"
    # Legend area: right/top of the plot, labels right of small colour chips.
    frame = result.get("frame") or {}
    candidates = []
    for bx in boxes:
        if bx["conf"] < 0.45 or not _norm(bx["text"]):
            continue
        if bx["cx"] < frame.get("right", arr.shape[1]) - 40:
            continue
        # sample the pixel just left of the text (legend swatch)
        sx = int(max(0, bx["x0"] - 12))
        sy = int(max(0, bx["cy"]))
        if sy >= arr.shape[0] or sx >= arr.shape[1]:
            continue
        rgb = tuple(float(v) / 255.0 for v in arr[sy, sx])
        match = next((u for u in uniq if _color_distance(rgb, u) < 0.22), None)
        if match is not None:
            candidates.append((uniq.index(match), bx["text"], bx["cx"]))
    series = []
    for i in range(len(uniq)):
        hits = [c for c in candidates if c[0] == i]
        if len(hits) != 1:
            return None, "图例颜色与文字不能一一对应（%d 色）" % len(uniq)
        series.append(hits[0][1])
    return series, None


def _bar_labels(arr, result, boxes):
    """Assign an x-axis category label to each bar (image evidence only)."""
    frame = result["frame"] or {}
    baseline = float(frame.get("bottom", arr.shape[0] - 1))
    ceiling = float(frame.get("top", 0))
    band = [b for b in boxes
            if baseline - 2 <= b["cy"] <= baseline + 70
            and b["conf"] >= 0.45 and _norm(b["text"])
            and not str(b["text"]).replace(".", "").isdigit()]
    labels = []
    for bar in result["bars"]:
        cx = (float(bar["rect"][0]) + float(bar["rect"][2])) / 2.0
        half = max(12.0, (float(bar["rect"][2]) - float(bar["rect"][0])) / 2.0)
        near = [b for b in band if abs(b["cx"] - cx) <= max(140.0, 6 * half)]
        labels.append(near[0]["text"] if len(near) == 1 else None)
    if any(l is None for l in labels) and len(band) == len(result["bars"]):
        labels = [b["text"] for b in sorted(band, key=lambda b: b["cx"])]
    return labels, _axis_unit(boxes, ceiling)


def _axis_unit(boxes, ceiling):
    """Find an actual axis/unit text from the image; None means evidence lacking."""
    for b in boxes:
        text = b["text"]
        if b["y1"] < ceiling + 60 and any(w in text.lower() for w in UNIT_WORDS):
            return text
        if re.fullmatch(r"[\(\（][^\)\）]{1,30}[\)\）]", text):
            return text
    return None


def read_chart(image_bytes):
    with Image.open(io.BytesIO(image_bytes)) as im:
        arr = np.asarray(im.convert("RGB"))
    result = rasterread.read_bars(arr, use_ocr=True, max_bars=40)
    if not result.get("ok"):
        raise ChartUploadError("读图失败：%s" % result.get("reason"))
    bar_fill.refine_tops(arr, result)
    boxes = _ocr_boxes(arr)
    labels, unit = _bar_labels(arr, result, boxes)
    if len(result["bars"]) > 20:
        raise ChartUploadError("疑似复合图（%d 根柱），请上传单张柱图或已裁子图" % len(result["bars"]))
    series, series_reason = _legend_series(arr, result, boxes)
    return result, labels, unit, series, series_reason


# --------------------------------------------------------------------------- #
# source tables
# --------------------------------------------------------------------------- #

def read_tables(xlsx_bytes):
    wb = load_workbook(io.BytesIO(xlsx_bytes), read_only=True, data_only=True)
    tables = []
    try:
        for ws in wb.worksheets:
            if ws.max_row > MAX_ROWS or ws.max_column > MAX_COLS:
                continue
            rows = [["" if v is None else str(v).strip() for v in values]
                    for i, values in enumerate(ws.iter_rows(values_only=True))
                    if i < MAX_ROWS]
            if rows:
                tables.append({"sheet": ws.title, "rows": rows})
    finally:
        wb.close()
    if not tables:
        raise ChartUploadError("源表没有可读取的工作表")
    return tables


def _header_index(rows):
    best = None
    for i, row in enumerate(rows[:30]):
        texts = sum(1 for c in row if c and not re.fullmatch(r"[-+]?[\d.,%]+", str(c)))
        nums = sum(1 for rr in rows[i + 1:i + 6] for c in rr
                   if isinstance(c, (int, float)) or re.fullmatch(r"[-+]?\d+(?:\.\d+)?", str(c) or ""))
        score = texts * 2 + min(nums, 8)
        if texts >= 2 and (best is None or score > best[0]):
            best = (score, i)
    return best[1] if best else None


def _num(value):
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value or "").replace(",", "").replace("%", "").strip()
    return float(s) if re.fullmatch(r"[-+]?\d+(?:\.\d+)?", s) else None


def _unit_from_source(header, rows, hi):
    """Collect explicit unit text from header or a row labelled unit/单位."""
    parts = [h for h in header if h and _norm(h) not in ("unit", "units", "单位")
             and any(w in h.lower() for w in UNIT_WORDS)]
    for row in rows[hi + 1:hi + 4]:
        if row and _norm(row[0]) in ("unit", "units", "单位"):
            parts.extend(c for c in row[1:] if c)
    return " ".join(dict.fromkeys(parts)) or None


def _unit_conflict(img_unit, src_unit):
    """Actual validation: if both units are present and clearly incompatible -> conflict."""
    if not img_unit or not src_unit:
        return None  # evidence lacking is reported separately
    a, b = _norm(img_unit), _norm(src_unit)
    if a == b or a in b or b in a:
        return None
    # both contain a percent sign -> compatible; otherwise if both carry a
    # distinctive word but differ, call it a conflict.
    aw = {w for w in UNIT_WORDS if w in img_unit.lower()}
    bw = {w for w in UNIT_WORDS if w in src_unit.lower()}
    if aw and bw and aw.isdisjoint(bw):
        return "单位冲突：图=%s；源表=%s" % (img_unit, src_unit)
    return None


def _cellref(col, row):
    return "%s%d" % (get_column_letter(col + 1), row + 1)


def _candidates(tables, category, series, img_unit, used_cells):
    """Return candidates [(value, evidence, reason)] from text evidence only.

    ``series`` comes from image legend only; if None, wide tables with multiple
    series rows remain ambiguous and long tables with multiple rows/mean stay review.
    """
    out = []
    for table in tables:
        sheet, rows = table["sheet"], table["rows"]
        hi = _header_index(rows)
        if hi is None:
            continue
        header = rows[hi]
        src_unit = _unit_from_source(header, rows, hi)
        unit_reason = _unit_conflict(img_unit, src_unit)
        if not img_unit or not src_unit:
            evidence_gap = "单位证据不足（图=%s；源表=%s）" % (img_unit or "未识别", src_unit or "未标注")
        else:
            evidence_gap = None
        common = {"sheet": sheet, "header": " | ".join(x for x in header if x),
                  "source_unit": src_unit, "image_unit": img_unit}

        def emit(value, cells, rule, cat_text, ser_text, allow_multi=False):
            refs = [_cellref(c, r) for c, r in cells]
            if any(ref in used_cells for ref in refs):
                out.append((None, common, "源表单元格 %s 已被另一根柱使用，拒绝复用" % ",".join(refs)))
                return
            if unit_reason:
                out.append((None, common, unit_reason))
                return
            if evidence_gap:
                out.append((None, common, evidence_gap))
                return
            out.append((value, {**common,
                                "cell": refs[0] if len(refs) == 1 else "、".join(refs),
                                "range": refs[0] if len(refs) == 1 else "%s..%s" % (refs[0], refs[-1]),
                                "cells": refs,
                                "matched_category": cat_text,
                                "matched_series": ser_text or "未知（图中系列未识别）",
                                "rule": rule}, None))

        # ---- wide table: category header + series row ----
        cat_cols = [j for j, h in enumerate(header) if j > 0 and _label_match(h, category)]
        for j in cat_cols:
            hits = []
            for ri in range(hi + 1, len(rows)):
                row = rows[ri]
                v = _num(row[j]) if j < len(row) else None
                if v is not None:
                    hits.append((ri, j, v, row[0] if row else ""))
            if series is not None:
                hits = [h for h in hits if _label_match(h[3], series)]
            if len(hits) == 1:
                ri, cj, v, row_label = hits[0]
                emit(v, [(cj, ri)], "宽表直接取值：列头=类别，行头=系列（系列来自图例）",
                     header[cj], series or row_label)
            elif len(hits) > 1:
                out.append((None, common,
                            "同一类别命中 %d 个源表候选且系列证据不足，不做强匹配" % len(hits)))

        # ---- long table: category column + explicit value/mean column ----
        cat_j = next((j for j, h in enumerate(header)
                      if any(_label_match(h, w) for w in ("category", "类别", "group", "分组"))), None)
        val_js = [j for j, h in enumerate(header)
                  if any(_label_match(h, w) for w in ("value", "数值", "mean", "均值", "average"))
                  or h.lower().strip() in ("count", "counts")]
        explicit = [j for j in val_js if any(w in header[j].lower() for w in MEAN_WORDS)]
        if explicit:
            val_js = explicit
        if cat_j is not None and val_js:
            grouped = defaultdict(list)
            ser_j = next((j for j, h in enumerate(header)
                          if any(_label_match(h, w) for w in ("series", "系列", "legend", "组"))), None)
            for ri in range(hi + 1, len(rows)):
                row = rows[ri]
                if cat_j >= len(row) or not _label_match(row[cat_j], category):
                    continue
                if ser_j is not None and series is not None and (
                        ser_j >= len(row) or not _label_match(row[ser_j], series)):
                    continue
                for vj in val_js:
                    v = _num(row[vj]) if vj < len(row) else None
                    if v is not None:
                        grouped[vj].append((ri, vj, v))
            if len(grouped) > 1:
                out.append((None, common, "多个候选数值列（%s），口径不明" %
                            ", ".join(header[j] for j in grouped)))
            for vj, cells in grouped.items():
                col = header[vj]
                if len(cells) == 1:
                    ri, _, v = cells[0]
                    emit(v, [(vj, ri)], "长表单行直接取值（%s）" % col, category, series)
                elif any(w in col.lower() for w in MEAN_WORDS):
                    # Multiple mean rows: NEVER auto-average; require image series.
                    if series is None:
                        out.append((None, common, "同类别 %d 行 mean 值但图中系列未识别，不做强匹配" % len(cells)))
                    else:
                        # with series annotation each row must be one series; find exact
                        out.append((None, common, "多个 mean 行需逐系列核对；实际单元格：%s" %
                                    ", ".join(_cellref(c, r) for r, c, _ in cells)))
                else:
                    out.append((None, common, "同类别 %d 行但列 %s 不是明确均值口径，不做强匹配" %
                                (len(cells), col)))
    return out


def analyze(image_bytes, xlsx_bytes=None):
    result, labels, img_unit, series_labels, series_reason = read_chart(image_bytes)
    tables = read_tables(xlsx_bytes) if xlsx_bytes is not None else []
    records = []
    used = set()
    for bar, label in zip(result["bars"], labels):
        color = tuple(bar.get("fill_rgb") or ())
        uniq_colors = []
        for bb in result["bars"]:
            fc = tuple(bb.get("fill_rgb") or ())
            if not any(_color_distance(fc, u) < 0.12 for u in uniq_colors):
                uniq_colors.append(fc)
        ci = next((i for i, u in enumerate(uniq_colors) if _color_distance(color, u) < 0.12), 0)
        bar_series = series_labels[ci] if series_labels and ci < len(series_labels) else None
        rec = {
            "index": bar["index"], "category": label or "未知（横轴标签未识别）",
            "series": bar_series or "未知（图例未识别）",
            "chart_value": round(float(bar["value"]), 4),
            "rect": bar["rect"], "top_y": bar["rect"][1],
            "source": None, "absolute_error": None, "relative_error": None,
            "status": "review", "reason": None, "within_5_percent": None,
        }
        if xlsx_bytes is None:
            rec["reason"] = "未上传 Excel，当前仅从图片读取柱值"
        elif not label:
            rec["reason"] = "横轴类别标签未能从图片读出，禁止按数值猜测映射"
        elif series_labels is None and len(uniq_colors) > 1:
            rec["reason"] = series_reason or "多个系列但图例无法识别，不从 Excel 推断系列"
        else:
            cands = _candidates(tables, label, bar_series, img_unit, used)
            usable = [c for c in cands if c[0] is not None]
            rejected = [c for c in cands if c[0] is None]
            if len(usable) == 1 and not rejected:
                src_value, ev, _ = usable[0]
                used.update(ev.get("cells") or [])
                rec["source"] = {"value": round(src_value, 4), **ev}
                abs_err = abs(float(bar["value"]) - src_value)
                rel = abs_err / abs(src_value) if abs(src_value) > 1e-12 else math.inf
                rec["absolute_error"] = round(abs_err, 4)
                rec["relative_error"] = None if math.isinf(rel) else round(rel, 6)
                rec["within_5_percent"] = bool(abs_err <= ABS5 if abs(src_value) < NEAR_ZERO else rel <= REL5)
                rec["status"] = "matched"
            elif rejected:
                rec["reason"] = "；".join(dict.fromkeys(c[2] for c in rejected if c[2]))
            else:
                rec["reason"] = "无文本证据匹配的源表项（候选 %d 个）" % len(cands)
        records.append(rec)
    scored = [r for r in records if r["within_5_percent"] is not None]
    hits = sum(1 for r in scored if r["within_5_percent"])
    return {
        "bars": records,
        "chart": {"method": result.get("method"), "uncertainty": result.get("uncertainty"),
                  "axis": result.get("axis"), "ocr_used": result.get("ocr_used"),
                  "image_unit": img_unit, "legend_series": series_labels,
                  "legend_reason": series_reason},
        "metric": {
            "name": "已匹配目标的 ±5% 读数一致率",
            "numerator": hits, "denominator": len(scored),
            "value": (hits / len(scored)) if scored else None,
            "display": ("%d/%d (%.1f%%)" % (hits, len(scored), 100 * hits / len(scored))) if scored else "n/a（无标准值）",
            "note": "仅统计有文本证据匹配并有源表值的柱；未匹配/待复核不进分母。这是读数一致率，不是盲测准确率。近零阈值 0.05。",
        },
        "scope_note": "仅支持单张普通线性竖柱图；复合图、堆叠柱、系列或单位证据不足一律待复核。禁止按数值接近度选映射。",
    }


def analyze_batch(pairs):
    """Batch: pairs of (image, xlsx, label, expected?).

    ``expected`` is INDEPENDENT annotation: list of dicts with keys
    ``category`` (exact), optional ``series`` (exact from image legend),
    ``sheet``, ``cell`` (exact source location) and ``value``.  A match is
    counted only when category AND series AND source sheet/cell AND value all
    agree. A legacy (category, value) pair is accepted but scored only as a
    READING check (labelled accordingly), never as full mapping accuracy.
    """
    rows = []
    for idx, item in enumerate(pairs):
        image_bytes, xlsx_bytes = item[0], item[1]
        label = item[2] if len(item) > 2 else str(idx)
        expected = item[3] if len(item) > 3 else None
        try:
            result = analyze(image_bytes, xlsx_bytes)
            result["label"] = label
        except ChartUploadError as exc:
            result = {"label": label, "error": str(exc), "bars": [],
                      "metric": {"numerator": 0, "denominator": 0, "value": None}}
        if expected is not None:
            by_key = {(r["category"], r["series"]): r for r in result.get("bars", [])}
            correct = reading_correct = 0
            full = reading_den = 0
            for exp in expected:
                if isinstance(exp, (list, tuple)):  # legacy (cat, value)
                    reading_den += 1
                    matches = [r for r in result.get("bars", [])
                               if r["category"] == exp[0] and r["status"] == "matched"]
                    if len(matches) == 1:
                        want = float(exp[1]); got = float(matches[0]["chart_value"])
                        if (abs(want - got) <= ABS5 if abs(want) < NEAR_ZERO
                                else abs(want - got) / abs(want) <= REL5):
                            reading_correct += 1
                    continue
                full += 1
                key = (exp.get("category"), exp.get("series", "未知（图例未识别）"))
                r = by_key.get(key)
                if not r or r["status"] != "matched":
                    continue
                src = r.get("source") or {}
                if src.get("sheet") != exp.get("sheet") or src.get("cell") != exp.get("cell"):
                    continue  # numeric equality with wrong source cell is a wrong match
                want = float(exp["value"])
                if abs(want - float(r["chart_value"])) <= ABS5 or (
                        abs(want) >= NEAR_ZERO and abs(want - float(r["chart_value"])) / abs(want) <= REL5):
                    correct += 1
            result["blind"] = {
                "correct": correct, "denominator": full,
                "value": (correct / full) if full else None,
                "name": "独立标注盲测准确率（类别+系列+源表位置+数值）",
            }
            if reading_den:
                result["reading_check"] = {
                    "correct": reading_correct, "denominator": reading_den,
                    "value": reading_correct / reading_den,
                    "name": "旧式 (类别,值) 标注的读数一致率（不含映射位置验证）",
                }
        rows.append(result)
    mnum = sum((r.get("metric") or {}).get("numerator", 0) or 0 for r in rows)
    mden = sum((r.get("metric") or {}).get("denominator", 0) or 0 for r in rows)
    bok = sum((r.get("blind") or {}).get("correct", 0) or 0 for r in rows)
    bden = sum((r.get("blind") or {}).get("denominator", 0) or 0 for r in rows)
    return {
        "images": rows,
        "matched_reading_consistency": {
            "numerator": mnum, "denominator": mden,
            "value": (mnum / mden) if mden else None,
            "meaning": "已匹配柱的 ±5% 读数一致率；不是盲测准确率",
        },
        "blind_accuracy": {
            "correct": bok, "denominator": bden,
            "value": (bok / bden) if bden else None,
            "meaning": "独立标注的类别+系列+源表位置+数值全对才算命中；漏读/配错/待复核计失败",
        },
        "errors": [r["error"] for r in rows if r.get("error")],
    }


def to_csv(payload):
    lines = ["index,category,series,chart_value,source_sheet,source_cell,source_value,absolute_error,relative_error,status,reason,within_5_percent"]
    for r in payload["bars"]:
        src = r.get("source") or {}
        def cell(v):
            return "" if v is None or v == "" else ('"%s"' % str(v).replace('"', '""'))
        lines.append(",".join(cell(x) for x in [
            r["index"], r["category"], r["series"], r["chart_value"],
            src.get("sheet"), src.get("cell"), src.get("value"),
            r["absolute_error"], r["relative_error"], r["status"], r["reason"],
            "" if r["within_5_percent"] is None else ("1" if r["within_5_percent"] else "0"),
        ]))
    return "\n".join(lines) + "\n"
