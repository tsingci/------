"""接口 JSON 格式转换脚本（组长要求：格式不一致就写脚本转换）。

把视觉大模型 / 其他成员产出的各种异形 JSON，统一转成任务 6/7/8 使用的
标准 ``chartaudit.chart_reading`` 格式；也支持 ``--reverse`` 把标准格式
转回常见的 bars 形态，方便和其他模块串接。

支持的输入形态（自动识别）：
1. 点列表：``{"data": [{"x": "T60", "y": 80}]}`` /
   ``{"points": [{"label": ..., "val": ...}]}`` /
   ``{"bars": [{"label": ..., "value": ...}]}``
2. 分类+系列嵌套：``{"categories": ["A", "B"],
   "series": [{"name": "实验组", "data": [1, 2]}]}``
3. 字段名千奇百怪：x/label/category/类别、legend/series/系列、
   y/val/value/数值、unit/单位 等，内置别名表，也可用 --config 自定义。

用法：
    python -m stage678.convert_format raw.json reading.json
    python -m stage678.convert_format raw.json reading.json --config aliases.json
    python -m stage678.convert_format reading.json bars.json --reverse
"""

from __future__ import annotations

import json
from pathlib import Path

from .common import normalize_label, parse_number

# 内置字段别名（归一化后比较，所以大小写、空格、标点不敏感）
DEFAULT_ALIASES = {
    "category": ["category", "x", "label", "class", "name", "group",
                 "类别", "分类", "分组"],
    "series": ["series", "legend", "series_name", "group_name", "name",
               "系列", "图例", "组别"],
    "value": ["value", "y", "val", "number", "amount", "data_value",
              "数值", "读数"],
    "unit": ["unit", "units", "单位"],
    "confidence": ["confidence", "score", "prob", "把握", "置信度"],
    "status": ["status", "state", "review", "状态"],
}

# 顶层数组字段的候选名
LIST_KEYS = ["bars", "data", "points", "items", "records", "readings"]
UNKNOWN_TOKENS = {"unknown", "na", "n/a", "null", "none", "读不清",
                  "无法识别", "待复核", ""}


def load_aliases(config_path: str | Path | None) -> dict:
    """加载别名配置，与内置别名合并。"""
    aliases = {k: list(v) for k, v in DEFAULT_ALIASES.items()}
    if config_path:
        extra = json.loads(Path(config_path).read_text(encoding="utf-8"))
        for key, names in extra.items():
            aliases.setdefault(key, [])
            aliases[key] = list(names) + aliases[key]
    return aliases


def _pick(d: dict, field: str, aliases: dict):
    """按别名表从字典里取字段，找不到返回 None。"""
    wanted = {normalize_label(a) for a in aliases.get(field, [])}
    for k, v in d.items():
        if normalize_label(k) in wanted:
            return v
    return None


def _is_unknown(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return normalize_label(value) in UNKNOWN_TOKENS
    return False


def _normalize_point(raw: dict, aliases: dict, default_series=None):
    """把单个异形点转成标准点。"""
    category = _pick(raw, "category", aliases)
    series = _pick(raw, "series", aliases) or default_series
    raw_value = _pick(raw, "value", aliases)
    confidence = _pick(raw, "confidence", aliases)
    raw_status = _pick(raw, "status", aliases)

    unknown = _is_unknown(raw_value) or _is_unknown(raw_status)
    value = None if unknown else parse_number(raw_value)
    if value is None and not unknown:
        # 给了值但解析失败，也按读不清处理，不硬猜
        unknown = True
    point = {
        "category": None if category is None else str(category),
        "series": None if series is None else str(series),
        "value": value,
        "status": "unknown" if unknown else "ok",
    }
    if confidence is not None:
        point["confidence"] = parse_number(confidence)
    return point


def _extract_chart_meta(raw: dict, aliases: dict) -> dict:
    """提取图表级元信息，缺什么补什么。"""
    title = raw.get("title") or raw.get("chart_title")
    unit = _pick(raw, "unit", aliases)
    axis_name = raw.get("axis_name") or raw.get("y_axis") or raw.get("axis")
    return {
        "title": title,
        "chart_type": raw.get("chart_type") or raw.get("type") or "bar",
        "unit": unit,
        "axis_name": axis_name,
        "subfigure": raw.get("subfigure") or raw.get("panel"),
    }


def to_standard(raw: dict, aliases: dict) -> dict:
    """把任意异形 JSON 转成标准 chart_reading。"""
    chart = _extract_chart_meta(raw, aliases)

    # 形态 2：categories + series 嵌套数组
    if isinstance(raw.get("categories"), list) and isinstance(
            raw.get("series"), list):
        categories = raw["categories"]
        points = []
        for s in raw["series"]:
            series_name = _pick(s, "series", aliases) or s.get("name")
            data = s.get("data") or []
            for idx, val in enumerate(data):
                category = categories[idx] if idx < len(categories) else None
                points.append(_normalize_point(
                    {"category": category, "series": series_name,
                     "value": val}, aliases))
    else:
        # 形态 1：顶层点列表
        list_key = next((k for k in LIST_KEYS if isinstance(raw.get(k), list)),
                        None)
        if list_key is None:
            # 也许整个输入本身就是一个点
            if any(normalize_label(k) in
                   {normalize_label(a) for a in aliases["category"]}
                   for k in raw):
                raw_list = [raw]
            else:
                raise ValueError("无法识别的 JSON 结构，未找到点列表或嵌套系列")
        else:
            raw_list = raw[list_key]
        default_series = raw.get("default_series") or raw.get("series_name")
        points = [_normalize_point(item, aliases, default_series)
                  for item in raw_list]

    return {"format": "chartaudit.chart_reading", "version": 1,
            "chart": chart, "points": points}


def to_bars(standard: dict) -> dict:
    """反向转换：标准格式 -> 通用 bars 形态。"""
    bars = []
    for p in standard.get("points", []):
        bars.append({
            "label": p.get("category"),
            "series": p.get("series"),
            "value": p.get("value"),
            "status": p.get("status"),
        })
    return {"format": "generic.bars", "chart": standard.get("chart", {}),
            "bars": bars}


def convert(input_path: str | Path, output_path: str | Path, *,
            config: str | Path | None = None, reverse: bool = False) -> Path:
    """执行转换并写出文件，返回输出路径。"""
    raw = json.loads(Path(input_path).read_text(encoding="utf-8"))
    if reverse:
        if raw.get("format") != "chartaudit.chart_reading":
            raise ValueError("--reverse 要求输入为标准 chart_reading 格式")
        result = to_bars(raw)
    else:
        if raw.get("format") == "chartaudit.chart_reading":
            result = raw  # 已是标准格式，原样输出
        else:
            result = to_standard(raw, load_aliases(config))
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    return out
