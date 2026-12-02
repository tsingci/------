"""任务 8：对齐数据并计算准确率。

对应基础流程第 8 步：
* 按「类别 + 系列」把图表识别点与 Excel 标准记录对齐（标签做大小写、
  空格、标点不敏感归一化）；
* 评分前显式设定允许误差：允许误差 = max(绝对误差, 相对误差 × |标准值|)；
* 一个点同时满足类别正确、系列正确、数值误差在允许范围内才算正确；
* 读不清、无法对齐、Excel 来源不确定的点列为待复核，不计正确；
* 准确率（文档口径）= 正确数 ÷ 可比较点总数；同时给出把待复核计入分母
  的严格口径，便于答辩时说明覆盖率。
"""

from __future__ import annotations

import csv
from pathlib import Path

from .common import fmt, normalize_label

# 逐点判定结果
CORRECT = "correct"
INCORRECT = "incorrect"
REVIEW = "review"

# 图表点状态：读不清
POINT_UNKNOWN = "unknown"
# 标准记录状态：公式无结果 / 来源不确定
RECORD_PENDING = "pending_review"

# 默认误差：相对 5%，绝对 0（可由调用方覆盖）
DEFAULT_REL_TOL = 0.05
DEFAULT_ABS_TOL = 0.0


def _index_records(records: list) -> dict:
    """标准记录按归一化 (类别, 系列) 建索引。"""
    index = {}
    for r in records:
        key = (normalize_label(r["category"]), normalize_label(r["series"]))
        index[key] = r
    return index


def score(chart_reading: dict, organize_result: dict, mapping: dict,
          abs_tol: float = DEFAULT_ABS_TOL,
          rel_tol: float = DEFAULT_REL_TOL) -> dict:
    """对齐并评分，返回含逐点明细与汇总指标的结果字典。"""
    region_id = mapping.get("selected_region_id")
    if not region_id:
        raise ValueError("映射尚未选定区域（状态 %s），无法评分"
                         % mapping.get("status"))
    selected = next((r for r in organize_result["regions"]
                     if r["region_id"] == region_id), None)
    if selected is None:
        raise ValueError("映射选定的区域 %s 在组织结果中不存在" % region_id)

    # 优先用已生成的 records；公开 JSON 未带 records 时用内部字段兜底
    records = organize_result.get("records") or selected.get("_records") or []
    if not records:
        raise ValueError("选定区域没有可用的标准记录")
    gold_index = _index_records(records)

    point_results = []
    for point in chart_reading.get("points", []):
        point_results.append(_score_point(point, gold_index, abs_tol, rel_tol))

    summary = _summarize(point_results, abs_tol, rel_tol)
    return {
        "format": "chartaudit.scored",
        "version": 1,
        "selected_region_id": region_id,
        "summary": summary,
        "point_results": point_results,
    }


def _score_point(point: dict, gold_index: dict, abs_tol: float,
                 rel_tol: float) -> dict:
    category = point.get("category")
    series = point.get("series")
    base = {"category": category, "series": series,
            "chart_value": point.get("value"),
            "standard_value": None, "abs_error": None,
            "allowed_error": None, "result": None,
            "source_sheet": None, "source_cell": None, "reason": ""}

    # 1) 图上读不清
    if point.get("status") == POINT_UNKNOWN or point.get("value") is None:
        base["result"] = REVIEW
        base["reason"] = "图表读数不清或缺失，列为待复核"
        return base

    key = (normalize_label(category), normalize_label(series))
    gold = gold_index.get(key)

    # 2) 无法对齐
    if gold is None:
        base["result"] = REVIEW
        base["reason"] = "标准表中找不到类别+系列对应的记录，无法对齐"
        return base

    base["source_sheet"] = gold.get("source_sheet")
    base["source_cell"] = gold.get("source_cell")
    base["standard_value"] = gold.get("value")

    # 3) Excel 来源不确定（公式无结果等）
    if gold.get("status") == RECORD_PENDING or gold.get("value") is None:
        base["result"] = REVIEW
        base["reason"] = "标准值来源不确定（%s），列为待复核" % gold.get("source_cell")
        return base

    # 4) 两边都有明确值，按允许误差判定
    chart_value = float(point["value"])
    standard_value = float(gold["value"])
    abs_error = abs(chart_value - standard_value)
    allowed = max(abs_tol, rel_tol * abs(standard_value))

    base["abs_error"] = round(abs_error, 6)
    base["allowed_error"] = round(allowed, 6)
    if abs_error <= allowed:
        base["result"] = CORRECT
        base["reason"] = "误差 %s 在允许误差 %s 内" % (
            fmt(abs_error), fmt(allowed))
    else:
        base["result"] = INCORRECT
        base["reason"] = "误差 %s 超过允许误差 %s" % (
            fmt(abs_error), fmt(allowed))
    return base


def _summarize(point_results: list, abs_tol: float, rel_tol: float) -> dict:
    total = len(point_results)
    correct = sum(1 for p in point_results if p["result"] == CORRECT)
    incorrect = sum(1 for p in point_results if p["result"] == INCORRECT)
    review = sum(1 for p in point_results if p["result"] == REVIEW)
    comparable = correct + incorrect

    accuracy = round(correct / comparable, 4) if comparable else None
    accuracy_strict = round(correct / total, 4) if total else None
    return {
        "total_points": total,
        "comparable_points": comparable,
        "correct": correct,
        "incorrect": incorrect,
        "review": review,
        "accuracy": accuracy,
        "accuracy_strict": accuracy_strict,
        "coverage": round(comparable / total, 4) if total else None,
        "tolerance": {"abs": abs_tol, "rel": rel_tol},
    }


SCORED_CSV_FIELDS = ["类别", "系列", "图表读数", "标准值", "绝对误差",
                     "允许误差", "判定", "来源工作表", "原单元格", "理由"]

_RESULT_ZH = {CORRECT: "正确", INCORRECT: "错误", REVIEW: "待复核"}


def write_scored_csv(scored: dict, path: str | Path) -> None:
    """把逐点评分结果写成 CSV（utf-8-sig）。"""
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh)
        writer.writerow(SCORED_CSV_FIELDS)
        for p in scored["point_results"]:
            writer.writerow([
                p["category"], p["series"],
                "" if p["chart_value"] is None else p["chart_value"],
                "" if p["standard_value"] is None else p["standard_value"],
                "" if p["abs_error"] is None else p["abs_error"],
                "" if p["allowed_error"] is None else p["allowed_error"],
                _RESULT_ZH[p["result"]],
                p["source_sheet"] or "", p["source_cell"] or "",
                p["reason"]])
