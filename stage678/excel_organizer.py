"""任务 6：AI 协助整理 XLSX，导出标准 CSV。

职责边界（对应基础流程第 6 步）：
* 读取工作簿中每个工作表的名称和有内容的区域；
* 识别表头、类别列、数据（数值）列、单位，并把一个工作表里的多个表格
  拆成多个候选区域；
* 结构识别可以由规则引擎自动完成，也可以接受外部 AI/人工传入的选择，
  但数值永远由本模块直接从单元格复制，AI 不决定任何数值；
* 只有一个明确候选区域时自动采用，多个候选时状态置为 ``need_user_choice``；
* 公式单元格读不到缓存计算结果（openpyxl 中为 None）时标 ``pending_review``，
  不猜值、不补值。

标准 CSV 字段（utf-8-sig，Excel 直接打开不乱码）：
    类别, 系列, 数值, 单位, 来源工作表, 原单元格, 状态
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

from .common import (a1_cell, a1_range, col_letter, fmt, normalize_label,
                     parse_label_unit, parse_number)

# 记录状态
OK = "ok"
PENDING_REVIEW = "pending_review"   # 公式无结果 / 空值 / 无法解析


@dataclass
class Sheet:
    name: str
    rows: list           # 二维列表，空位为 None，索引与 Excel 行列完全一致


# --------------------------------------------------------------------------- #
# 工作簿读取
# --------------------------------------------------------------------------- #

def load_workbook(path: str | Path, only_sheet: str | None = None) -> list[Sheet]:
    """读取 XLSX 为 Sheet 列表，data_only=True 只取单元格的实际值。

    only_sheet 给定时只加载名字匹配（精确或归一化）的那个工作表，
    跳过文件里其他可能巨大的工作表，用于已知目标 sheet 的重算场景。
    """
    try:
        from openpyxl import load_workbook as _lw
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("缺少 openpyxl，请先 pip install openpyxl") from exc
    wanted = normalize_label(only_sheet) if only_sheet is not None else None
    wb = _lw(filename=str(path), data_only=True, read_only=True)
    sheets: list[Sheet] = []
    try:
        for ws in wb.worksheets:
            if wanted is not None and normalize_label(ws.title) != wanted:
                continue
            rows = [list(r) for r in ws.iter_rows(values_only=True)]
            # 去掉尾部全空行，保留中间空行（中间空行可能用于分隔多个表格）
            while rows and all(c is None or str(c).strip() == "" for c in rows[-1]):
                rows.pop()
            sheets.append(Sheet(name=ws.title, rows=rows))
    finally:
        wb.close()
    return sheets


# --------------------------------------------------------------------------- #
# 区域定位：一个工作表可能含多个表格
# --------------------------------------------------------------------------- #

def _is_blank(v) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def _content_bounds(rows: list):
    """返回有内容区域的边界 (r0, r1, c0, c1)，全空返回 None。"""
    r0 = r1 = c0 = c1 = None
    for ri, row in enumerate(rows):
        for ci, v in enumerate(row):
            if _is_blank(v):
                continue
            r0 = ri if r0 is None else min(r0, ri)
            r1 = ri if r1 is None else max(r1, ri)
            c0 = ci if c0 is None else min(c0, ci)
            c1 = ci if c1 is None else max(c1, ci)
    if r0 is None:
        return None
    return r0, r1, c0, c1


def _split_regions(rows: list, bounds, split_columns: bool = True) -> list:
    """按全空行、全空列把内容区域切成多个矩形候选区域。

    split_columns=False 时只按空行切行带、保留整行宽度（空列保留为
    Unnamed），用于需要跨并排重复块引用列的 recipe 重算场景。
    返回 [(r0, r1, c0, c1), ...]，单个表格时列表长度为 1。
    """
    r0, r1, c0, c1 = bounds

    def row_blank(ri):
        return all(_is_blank(rows[ri][ci]) if ci < len(rows[ri]) else True
                   for ci in range(c0, c1 + 1))

    def col_blank(ci):
        return all(_is_blank(rows[ri][ci]) if ci < len(rows[ri]) else True
                   for ri in range(r0, r1 + 1))

    # 1) 用连续空行切“行带”
    bands, start = [], r0
    ri = r0
    while ri <= r1:
        if row_blank(ri):
            if start < ri:
                bands.append((start, ri - 1))
            start = ri + 1
        ri += 1
    if start <= r1:
        bands.append((start, r1))

    # 2) 每个行带内用连续空列切“列块”
    regions = []
    if not split_columns:
        # 保留整行宽度，空列留给上层命名为 Unnamed
        for br0, br1 in bands:
            regions.append((br0, br1, c0, c1))
        return regions
    for br0, br1 in bands:
        start = c0
        ci = c0
        while ci <= c1:
            if col_blank(ci):
                if start < ci:
                    regions.append((br0, br1, start, ci - 1))
                start = ci + 1
            ci += 1
        if start <= c1:
            regions.append((br0, br1, start, c1))
    return regions


# --------------------------------------------------------------------------- #
# 表头与列结构识别
# --------------------------------------------------------------------------- #

def _find_header(region_rows: list) -> int:
    """在区域前若干行里找表头：文本单元格多、数值少的行得分高。"""
    best_idx, best_score = 0, None
    for idx, row in enumerate(region_rows[:8]):
        texts = sum(1 for v in row if isinstance(v, str) and v.strip())
        nums = sum(1 for v in row if parse_number(v) is not None)
        score = texts * 2 - nums * 3
        if score > 0 and (best_score is None or score > best_score):
            best_idx, best_score = idx, score
    return best_idx


def _column_info(region_rows: list, header_idx: int) -> list:
    """数据体每列的结构信息：列索引、非空数、distinct 数、是否数值列。"""
    width = max(len(r) for r in region_rows)
    body = region_rows[header_idx + 1:]
    out = []
    for ci in range(width):
        vals = [r[ci] for r in body if ci < len(r) and not _is_blank(r[ci])]
        if not vals:
            continue
        numeric = sum(1 for v in vals if parse_number(v) is not None)
        is_numeric = numeric >= max(1, int(len(vals) * 0.6))
        distinct = len({normalize_label(v) for v in vals})
        out.append({"col": ci, "non_null": len(vals),
                    "distinct": distinct, "numeric": is_numeric})
    return out


def _is_repeated(info: dict) -> bool:
    """该列是否有重复值（distinct 少于非空数）。"""
    return info["distinct"] < info["non_null"]


def _header_label(region_rows, header_idx, ci):
    if ci < len(region_rows[header_idx]):
        v = region_rows[header_idx][ci]
        if not _is_blank(v):
            return str(v)
    return col_letter(ci)


def _cardinality(region_rows, header_idx, ci):
    """返回文本列在数据体上的 (非空数, distinct 数)。"""
    vals = [normalize_label(r[ci]) for r in region_rows[header_idx + 1:]
            if ci < len(r) and not _is_blank(r[ci])]
    return len(vals), len(set(vals))


def _analyze_region(sheet: Sheet, region) -> dict:
    """分析单个区域，返回结构化描述与该区域的记录列表。"""
    r0, r1, c0, c1 = region
    # 切成从 0 开始的局部视图（行列都裁剪），全局索引靠 r0/c0 偏移还原
    region_rows = [[sheet.rows[ri][ci] if ci < len(sheet.rows[ri]) else None
                    for ci in range(c0, c1 + 1)]
                   for ri in range(r0, r1 + 1)]
    header_idx = _find_header(region_rows)
    all_info = _column_info(region_rows, header_idx)
    num_list = [x for x in all_info if x["numeric"]]
    text_list = [x for x in all_info if not x["numeric"]]
    numeric_cols = [x["col"] for x in num_list]
    text_cols = [x["col"] for x in text_list]

    anchors = []
    layout = None
    category_col = series_col = value_col = None
    series_cols = []
    numeric_long = False   # 数值型类别长表（如剂量重复测量），用专用记录函数

    # 1) 文本主键（每行唯一）→ 宽表：主键当类别，数值列各自成系列
    text_keys = [x for x in text_list if not _is_repeated(x)]
    if text_keys and numeric_cols:
        category_col = text_keys[0]["col"]
        series_cols = list(numeric_cols)
        layout = "wide"
        extra_text = [ci for ci in text_cols if ci != category_col]
        anchors.append("识别为宽表：主键列「%s」每行唯一，%d 个数值列各自对应一个系列"
                       % (_header_label(region_rows, header_idx, category_col),
                          len(series_cols)))
        if extra_text:
            anchors.append("另有 %d 个文本列（如「%s」）按描述属性处理，不参与数据对齐"
                           % (len(extra_text),
                              _header_label(region_rows, header_idx, extra_text[0])))

    # 2) 纯数值表（无文本列）：第一列是数值型类别（剂量/时间/浓度等）
    elif not text_cols and len(numeric_cols) >= 2:
        first = num_list[0]
        category_col = first["col"]
        if _is_repeated(first):
            # 类别重复（每个剂量多行重复测量）→ 长表，值列取第二个数值列
            value_col = num_list[1]["col"]
            layout = "long"
            numeric_long = True
            anchors.append("识别为数值型类别长表：列「%s」是数值类别且重复，列「%s」存测量值"
                           % (_header_label(region_rows, header_idx, category_col),
                              _header_label(region_rows, header_idx, value_col)))
        else:
            # 类别每行唯一 → 宽表，其余数值列是系列
            series_cols = numeric_cols[1:]
            layout = "wide"
            anchors.append("识别为宽表：数值类别列「%s」每行唯一，其余数值列各自成系列"
                           % _header_label(region_rows, header_idx, category_col))

    # 3) 有文本列但无主键，尝试文本长表：重复类别列 + 低基数系列列
    elif numeric_cols:
        repeated_text = [x for x in text_list if _is_repeated(x)]
        if repeated_text:
            cat = max(repeated_text, key=lambda x: x["distinct"])
            category_col = cat["col"]
            candidates = [x for x in text_list if x["col"] != category_col]
            if candidates:
                ser = min(candidates, key=lambda x: x["distinct"])
                if ser["distinct"] <= max(2, int(0.4 * ser["non_null"])):
                    series_col = ser["col"]
                    value_col = numeric_cols[0]
                    layout = "long"
        if layout == "long":
            anchors.append("识别为长表：列「%s」存类别、列「%s」存系列、列「%s」存数值"
                           % (_header_label(region_rows, header_idx, category_col),
                              _header_label(region_rows, header_idx, series_col),
                              _header_label(region_rows, header_idx, value_col)))
            if len(numeric_cols) > 1:
                anchors.append("工作表含多个数值列，默认取第一个数值列，"
                               "其余列可用 --mapping 显式指定")
        elif text_cols:
            # 长表证据不足，兜底按宽表处理（第一个文本列当类别）
            category_col = text_cols[0]
            series_cols = list(numeric_cols)
            layout = "wide"
            anchors.append("长表证据不足，按宽表兜底处理；若对齐结果异常请人工确认映射")
        else:
            anchors.append("无法确定类别列，建议人工确认映射")
    else:
        anchors.append("表头/列结构不清晰或无数值列，无法可靠整理，建议人工确认")

    # 单位：从相关表头里解析，取出现最多的
    candidate_cols = series_cols or ([value_col] if value_col is not None else [])
    units = []
    for ci in candidate_cols:
        _, u = parse_label_unit(_header_label(region_rows, header_idx, ci))
        if u:
            units.append(u)
    unit = max(set(units), key=units.count) if units else None
    if unit:
        anchors.append("表头单位识别为「%s」" % unit)

    records = []
    if layout == "wide":
        records = _records_wide(region_rows, header_idx, r0, c0, category_col,
                                series_cols, sheet.name, unit)
    elif layout == "long" and numeric_long:
        records = _records_numeric_long(region_rows, header_idx, r0, c0,
                                        category_col, value_col, sheet.name, unit)
    elif layout == "long":
        records = _records_long(region_rows, header_idx, r0, c0, category_col,
                                series_col, value_col, sheet.name, unit)

    # 置信度：结构越规整越高，仅用于候选排序，不参与数值判定
    confidence = 0.6
    if layout:
        confidence += 0.15
    if unit:
        confidence += 0.1
    if numeric_cols and len(records) >= len(numeric_cols):
        confidence += 0.1
    confidence = min(round(confidence, 2), 0.95)

    headers = [_header_label(region_rows, header_idx, ci)
               for ci in range(c1 - c0 + 1)]
    preview = {"headers": headers,
               "rows": [region_rows[hr] for hr in range(
                   header_idx + 1, min(header_idx + 4, len(region_rows)))]}
    return {
        "region_id": "",  # 由 inspect_workbook 统一编号
        "sheet": sheet.name,
        "range": a1_range(r0, c0, r1, c1),
        "header_cell": a1_cell(r0 + header_idx, c0),
        "layout": layout,
        "category_col": col_letter(category_col + c0) if category_col is not None else None,
        "series_cols": [col_letter(ci + c0) for ci in series_cols],
        "series_col": col_letter(series_col + c0) if series_col is not None else None,
        "value_col": col_letter(value_col + c0) if value_col is not None else None,
        "unit": unit,
        "confidence": confidence,
        "anchors": anchors,
        "preview": preview,
        "_records": records,
    }


def _make_record(category, series, value, unit, sheet_name, cell, status):
    return {"category": category, "series": series, "value": value,
            "unit": unit, "source_sheet": sheet_name,
            "source_cell": cell, "status": status}


def _records_wide(region_rows, header_idx, r0, c0, category_col, series_cols,
                  sheet_name, unit):
    """宽表：数据体每行 × 每个数值列 -> 一条记录。"""
    out = []
    for local_ri, row in enumerate(region_rows[header_idx + 1:], start=header_idx + 1):
        global_ri = r0 + local_ri
        category = row[category_col] if category_col < len(row) else None
        if _is_blank(category):
            continue  # 没有类别无法对齐，跳过且不编造
        for ci in series_cols:
            # 去掉表头里的单位部分，系列名只保留纯名称
            series = parse_label_unit(
                _header_label(region_rows, header_idx, ci))[0]
            raw = row[ci] if ci < len(row) else None
            cell = a1_cell(global_ri, ci + c0)
            num = parse_number(raw)
            if _is_blank(raw) or num is None:
                # 公式无缓存结果 / 空单元格：待复核，不补值
                out.append(_make_record(str(category), series, None, unit,
                                        sheet_name, cell, PENDING_REVIEW))
            else:
                out.append(_make_record(str(category), series, num, unit,
                                        sheet_name, cell, OK))
    return out


def _records_long(region_rows, header_idx, r0, c0, category_col, series_col,
                  value_col, sheet_name, unit):
    """长表：数据体每行 -> 一条记录。"""
    out = []
    for local_ri, row in enumerate(region_rows[header_idx + 1:], start=header_idx + 1):
        global_ri = r0 + local_ri
        category = row[category_col] if category_col < len(row) else None
        series = row[series_col] if series_col < len(row) else None
        if _is_blank(category) or _is_blank(series):
            continue
        raw = row[value_col] if value_col < len(row) else None
        cell = a1_cell(global_ri, value_col + c0)
        num = parse_number(raw)
        if _is_blank(raw) or num is None:
            out.append(_make_record(str(category), str(series), None, unit,
                                    sheet_name, cell, PENDING_REVIEW))
        else:
            out.append(_make_record(str(category), str(series), num, unit,
                                    sheet_name, cell, OK))
    return out


def _num_category_label(v) -> str:
    """数值类别转简洁字符串：整数去 .0，其余按原值。"""
    num = parse_number(v)
    if num is None:
        return str(v)
    return str(int(num)) if float(num).is_integer() else fmt(num)


def _records_numeric_long(region_rows, header_idx, r0, c0, category_col,
                          value_col, sheet_name, unit):
    """数值型类别长表：每行一条，类别取数值列，系列统一为值列表头名。"""
    series_name, _ = parse_label_unit(
        _header_label(region_rows, header_idx, value_col))
    out = []
    for local_ri, row in enumerate(region_rows[header_idx + 1:], start=header_idx + 1):
        global_ri = r0 + local_ri
        cat_raw = row[category_col] if category_col < len(row) else None
        if _is_blank(cat_raw):
            continue
        category = _num_category_label(cat_raw)
        raw = row[value_col] if value_col < len(row) else None
        cell = a1_cell(global_ri, value_col + c0)
        num = parse_number(raw)
        if _is_blank(raw) or num is None:
            out.append(_make_record(category, series_name, None, unit,
                                    sheet_name, cell, PENDING_REVIEW))
        else:
            out.append(_make_record(category, series_name, num, unit,
                                    sheet_name, cell, OK))
    return out


# --------------------------------------------------------------------------- #
# 对外入口
# --------------------------------------------------------------------------- #

CSV_FIELDS = ["类别", "系列", "数值", "单位", "来源工作表", "原单元格", "状态"]


def _inspect_raw(path: str | Path) -> dict:
    """内部检查：regions 保留 ``_records`` 等临时字段，供二次构建使用。"""
    path = Path(path)
    sheets = load_workbook(path)
    regions = []
    seq = 1
    for sheet in sheets:
        bounds = _content_bounds(sheet.rows)
        if bounds is None:
            continue
        for region in _split_regions(sheet.rows, bounds):
            info = _analyze_region(sheet, region)
            info["region_id"] = "r%d" % seq
            seq += 1
            regions.append(info)

    selected = regions[0]["region_id"] if len(regions) == 1 else None
    # 内部结构：regions 原样保留 _records，不做公开剔除
    return {
        "format": "chartaudit.organize_result",
        "version": 1,
        "source_file": str(path),
        "status": "ready" if selected is not None else "need_user_choice",
        "region_count": len(regions),
        "selected_region_id": selected,
        "regions": regions,
        "records": (next(r for r in regions if r["region_id"] == selected)["_records"]
                    if selected is not None else []),
        "standard_csv": None,
    }


def inspect_workbook(path: str | Path) -> dict:
    """检查工作簿，返回候选区域与（若已确定）整理记录。

    单区域自动选择；多区域返回 ``need_user_choice``，等待外部传入
    ``selected_region_id`` 后再调用一次。输出为可直接 JSON 序列化的
    公开结构（内部临时字段已剔除）。
    """
    result = _inspect_raw(path)
    result["regions"] = [{k: v for k, v in r.items() if not k.startswith("_")}
                         for r in result["regions"]]
    return result


def organize(path: str | Path, selected_region_id: str | None = None,
             csv_path: str | Path | None = None) -> dict:
    """整理工作簿并写出标准 CSV。

    ``selected_region_id`` 为外部 AI/人工在多候选时选定的区域。
    返回可直接 JSON 序列化的结果字典（内部临时字段已剔除）。
    """
    result = _inspect_raw(path)
    if selected_region_id is not None:
        ids = {r["region_id"] for r in result["regions"]}
        if selected_region_id not in ids:
            raise ValueError("选定的区域 %s 不存在，候选为 %s"
                             % (selected_region_id, sorted(ids)))
        result = _build_result(Path(path), result["regions"], selected_region_id)

    if result["status"] == "ready":
        target = csv_path or Path(path).with_name(
            Path(path).stem + "_standard.csv")
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        _write_csv(result["records"], target)
        result["standard_csv"] = str(target)
    return result


def _build_result(path: Path, regions: list, selected_id: str | None) -> dict:
    ready = selected_id is not None
    records = []
    if ready:
        chosen = next(r for r in regions if r["region_id"] == selected_id)
        records = chosen["_records"]
    public_regions = [{k: v for k, v in r.items() if not k.startswith("_")}
                      for r in regions]
    return {
        "format": "chartaudit.organize_result",
        "version": 1,
        "source_file": str(path),
        "status": "ready" if ready else "need_user_choice",
        "region_count": len(regions),
        "selected_region_id": selected_id,
        "regions": public_regions,
        "records": records,
        "standard_csv": None,
    }


def _write_csv(records: list, path: str | Path) -> None:
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh)
        writer.writerow(CSV_FIELDS)
        for r in records:
            writer.writerow([
                r["category"], r["series"],
                "" if r["value"] is None else r["value"],
                r["unit"] or "", r["source_sheet"],
                r["source_cell"], r["status"]])
