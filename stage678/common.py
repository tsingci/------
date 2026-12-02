"""任务 6/7/8 共享的纯函数工具库。

只依赖 Python 标准库，三个模块（excel_organizer / chart_matcher / scoring）
都从这里取标签归一化、数字解析和 A1 坐标工具，保证 ``stage678`` 目录可以
整体拷贝出去独立运行，不依赖仓库里的 backend 包。
"""

from __future__ import annotations

import math
import re
import unicodedata
from typing import Any

# 匹配需要在标签归一化时去掉的空白与标点
_PUNCT_RE = re.compile(r"[\s\-_/\\·．.，,、:：;；()（）\[\]【】'\"“”‘’]+")


def nfkc(text: Any) -> str:
    """NFKC 归一化，把全角字母/数字、兼容字符统一成常见形态。"""
    if text is None:
        return ""
    return unicodedata.normalize("NFKC", str(text))


def normalize_label(text: Any) -> str:
    """大小写、空格、标点不敏感的标签键，用于类别/系列匹配。

    例如 "T-60"、"t60"、"T 60" 归一化后都是 "t60"。
    """
    return _PUNCT_RE.sub("", nfkc(text)).casefold()


def parse_number(value: Any) -> float | None:
    """尽力把单元格值解析成 float；解析不了返回 None（不抛异常）。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return float(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return float(value)
    text = nfkc(value).strip()
    if not text:
        return None
    text = text.replace("−", "-").replace(",", "")
    try:
        return float(text)
    except ValueError:
        return None


def col_letter(index: int) -> str:
    """0-based 列索引 -> Excel 列字母（0 -> A，25 -> Z，26 -> AA）。"""
    out = ""
    n = int(index) + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def a1_cell(row_0based: int, col_0based: int) -> str:
    """0-based 行列索引 -> A1 引用，例如 (3, 1) -> "B4"。"""
    return f"{col_letter(col_0based)}{int(row_0based) + 1}"


def a1_range(r0: int, c0: int, r1: int, c1: int) -> str:
    """矩形区域的 A1 表示，例如 (0,0,2,1) -> "A1:B3"。"""
    first = a1_cell(r0, c0)
    last = a1_cell(r1, c1)
    return first if first == last else f"{first}:{last}"


_UNIT_RE = re.compile(r"[\(（\[【]\s*([^\)）\]】]{1,14})\s*[\)）\]】]\s*$")


def parse_label_unit(text: Any) -> tuple[str, str | None]:
    """把 "准确率 (%)" / "耗时（毫秒）" 拆成 (名称, 单位)。

    没有括号单位时返回 (原文本, None)。
    """
    raw = nfkc(text).strip()
    if not raw:
        return "", None
    m = _UNIT_RE.search(raw)
    if not m:
        return raw, None
    unit = m.group(1).strip()
    name = (raw[: m.start()] + raw[m.end():]).strip()
    return (name or raw), unit


def fmt(value: Any, digits: int = 4) -> str:
    """人类可读的数字格式化，去掉多余的尾零。"""
    if value is None:
        return ""
    num = float(value)
    if abs(num - round(num)) < 1e-10:
        return str(int(round(num)))
    return f"{num:.{digits}f}".rstrip("0").rstrip(".")
