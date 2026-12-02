"""任务 7：匹配图表读数与 Excel 标准数据区域。

对应基础流程第 7 步：
* 依据图表标题、横轴类别、图例系列、单位和工作表表头，对每个候选区域
  打分，提出最可能对应的 Excel 数据区域；
* 只有一个明确候选（分数足够且明显领先）时自动采用；
* 多个候选接近时置 ``need_user_choice``，附分数与预览，交给用户确认；
* 本模块只读图表读数，绝不回写、不修改任何读图数值，也不把标准值喂给
  读图环节，避免准确率虚高。
"""

from __future__ import annotations

from .common import normalize_label


# 各维度权重，合计 1.0
W_UNIT = 0.20
W_CATEGORY = 0.40
W_SERIES = 0.30
W_HEADER = 0.10

# 自动采用阈值
AUTO_SCORE = 0.60
AUTO_MARGIN = 0.15
SINGLE_REGION_SCORE = 0.40


def _jaccard(a: set, b: set) -> float:
    """两个集合的 Jaccard 相似度，空集返回 0。"""
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _chart_sets(chart_reading: dict):
    """从图表读数里取类别集合、系列集合（只看状态可读的点）。"""
    categories, series = set(), set()
    for p in chart_reading.get("points", []):
        if p.get("category") is not None:
            categories.add(normalize_label(p["category"]))
        if p.get("series") is not None:
            series.add(normalize_label(p["series"]))
    return categories, series


def _region_sets(region: dict):
    """从候选区域取类别/系列集合。

    优先用内部 ``_records``（Python 直调 inspect_workbook 的场景）；
    只有公开 JSON 时，从 layout 描述与 preview 推断。
    """
    records = region.get("_records")
    if records:
        categories = {normalize_label(r["category"]) for r in records}
        series = {normalize_label(r["series"]) for r in records}
        return categories, series

    preview = region.get("preview", {})
    headers = preview.get("headers", [])
    rows = preview.get("rows", [])
    layout = region.get("layout")
    cat_col = normalize_label(region.get("category_col") or "")
    series_col = normalize_label(region.get("series_col") or "")

    def col_index_by_letter(letter):
        target = normalize_label(letter)
        for idx, h in enumerate(headers):
            if normalize_label(h) == target or normalize_label(
                    region.get("category_col") or "") == target:
                return idx
        return None

    categories, series = set(), set()
    if layout == "wide":
        # 表头除类别列外都是系列；类别取数据行第一列
        for idx, h in enumerate(headers):
            if idx == 0 or normalize_label(h) == cat_col:
                continue
            series.add(normalize_label(h))
        for row in rows:
            if row:
                categories.add(normalize_label(row[0]))
    elif layout == "long":
        s_idx = col_index_by_letter(region.get("series_col") or "")
        c_idx = col_index_by_letter(region.get("category_col") or "")
        for row in rows:
            if s_idx is not None and s_idx < len(row):
                series.add(normalize_label(row[s_idx]))
            if c_idx is not None and c_idx < len(row):
                categories.add(normalize_label(row[c_idx]))
    return categories, series


def _header_overlap(chart: dict, region: dict) -> float:
    """图表标题/轴名与区域表头的文字重叠度，取 0 或 1。"""
    texts = [normalize_label(chart.get("title")),
             normalize_label(chart.get("axis_name"))]
    headers = region.get("preview", {}).get("headers", [])
    for h in headers:
        nh = normalize_label(h)
        if not nh:
            continue
        for t in texts:
            if t and (nh in t or t in nh):
                return 1.0
    return 0.0


def score_region(chart_reading: dict, region: dict) -> dict:
    """对单个区域打分并返回证据列表。"""
    chart = chart_reading.get("chart", {})
    chart_cats, chart_series = _chart_sets(chart_reading)
    region_cats, region_series = _region_sets(region)

    score = 0.0
    evidence = []

    # 单位
    cu, ru = chart.get("unit"), region.get("unit")
    if cu and ru:
        if normalize_label(cu) == normalize_label(ru):
            score += W_UNIT
            evidence.append("单位一致：%s" % cu)
        else:
            evidence.append("单位不一致：图「%s」 vs 表「%s」" % (cu, ru))

    # 类别
    cat_score = _jaccard(chart_cats, region_cats)
    score += W_CATEGORY * cat_score
    evidence.append("类别集合重合度 %.2f（图 %d 类 / 表 %d 类）"
                    % (cat_score, len(chart_cats), len(region_cats)))

    # 系列
    ser_score = _jaccard(chart_series, region_series)
    score += W_SERIES * ser_score
    evidence.append("系列集合重合度 %.2f（图 %d 组 / 表 %d 组）"
                    % (ser_score, len(chart_series), len(region_series)))

    # 表头文字
    header_score = _header_overlap(chart, region)
    score += W_HEADER * header_score
    if header_score:
        evidence.append("图表标题/轴名与表头文字对应")

    return {"region_id": region["region_id"], "sheet": region.get("sheet"),
            "range": region.get("range"), "score": round(score, 4),
            "evidence": evidence}


def match(chart_reading: dict, organize_result: dict,
          force_region_id: str | None = None) -> dict:
    """给出图表与 Excel 区域的匹配结果。

    ``force_region_id`` 为用户在多候选时显式选定的区域。
    """
    regions = organize_result.get("regions", [])
    if not regions:
        raise ValueError("组织结果中没有可匹配的候选区域")

    scored = [score_region(chart_reading, r) for r in regions]
    scored.sort(key=lambda x: x["score"], reverse=True)

    # 图表点的归一化键，供任务 8 对齐使用
    point_keys = []
    for p in chart_reading.get("points", []):
        point_keys.append({
            "category": p.get("category"),
            "series": p.get("series"),
            "key": "%s||%s" % (normalize_label(p.get("category")),
                               normalize_label(p.get("series"))),
        })

    mapping = {
        "format": "chartaudit.mapping",
        "version": 1,
        "status": None,
        "selected_region_id": None,
        "candidates": scored,
        "point_keys": point_keys,
        "policy": "图表读数独立保存，匹配过程只读不写，标准值不进入读图输入",
    }

    # 用户显式选择优先
    if force_region_id is not None:
        if force_region_id not in {r["region_id"] for r in regions}:
            raise ValueError("指定区域 %s 不存在" % force_region_id)
        mapping["status"] = "user_selected"
        mapping["selected_region_id"] = force_region_id
        return mapping

    best = scored[0]
    runner_score = scored[1]["score"] if len(scored) > 1 else -1.0
    if len(regions) == 1:
        auto = best["score"] >= SINGLE_REGION_SCORE
    else:
        auto = (best["score"] >= AUTO_SCORE
                and (best["score"] - runner_score) >= AUTO_MARGIN)

    if auto:
        mapping["status"] = "auto_selected"
        mapping["selected_region_id"] = best["region_id"]
    else:
        mapping["status"] = "need_user_choice"
        mapping["reason"] = ("候选区域证据不足或分数接近（最高 %.2f，次高 %.2f），"
                             "不强行配对，请用户确认"
                             % (best["score"], runner_score))
    return mapping
