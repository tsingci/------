"""Small pure helpers shared by the parsers and checks."""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Iterable

# --------------------------------------------------------------------------- #
# text normalisation
# --------------------------------------------------------------------------- #

_PUNCT_RE = re.compile(r"[\s\-_/\\·．.，,、:：;；()（）\[\]【】'\"“”‘’]+")
_LATIN_TOKEN_RE = re.compile(r"[a-zA-Z]+|\d+(?:\.\d+)?|[\u4e00-\u9fff]+")


def nfkc(text: Any) -> str:
    if text is None:
        return ""
    return unicodedata.normalize("NFKC", str(text))


def normalize_label(text: Any) -> str:
    """Case/space/punctuation-insensitive label used for matching."""
    return _PUNCT_RE.sub("", nfkc(text)).casefold()


_LABEL_STOPWORDS = {
    "method", "methods", "model", "models", "group", "groups", "series", "the",
    "of", "and", "vs", "versus", "组", "方法", "模型", "系列", "组别", "类别",
    "a", "an",
}


def label_tokens(text: Any) -> list[str]:
    raw = [t.casefold() for t in _LATIN_TOKEN_RE.findall(nfkc(text))]
    return [t for t in raw if t not in _LABEL_STOPWORDS]


def label_mentioned(label: str, text: str) -> bool:
    """Whether label is mentioned in text in a reasonably strict way."""
    if not label or not text:
        return False
    nl = normalize_label(label)
    nt = normalize_label(text)
    if not nl:
        return False
    if nl in nt:
        return True
    toks = label_tokens(label)
    text_tokens = set(label_tokens(text))
    if not toks or not text_tokens:
        return False
    if all(t in text_tokens for t in toks):
        return True
    if len(toks) == 1 and len(toks[0]) == 1 and toks[0].isalpha():
        # a lone "A" is ambiguous unless it appears as a standalone token
        return False
    return any(t in text_tokens for t in toks)


def strip_figure_prefix(text: str) -> str:
    t = nfkc(text).strip()
    t = re.sub(
        r"^(?:Fig(?:ure)?\.?|图)\s*[0-9]+(?:\.[0-9]+)?\s*(?:\(?[a-zA-Z]\)?)?\s*[.:：、\-—]?\s*",
        "",
        t,
        flags=re.IGNORECASE,
    )
    return t.strip()


# --------------------------------------------------------------------------- #
# units
# --------------------------------------------------------------------------- #

_UNIT_ALIASES: dict[str, set[str]] = {
    "s": {"s", "sec", "secs", "second", "seconds", "秒"},
    "ms": {"ms", "msec", "msecs", "millisecond", "milliseconds", "毫秒"},
    "us": {"us", "µs", "μs", "microsecond", "microseconds", "微秒"},
    "ns": {"ns", "nanosecond", "nanoseconds", "纳秒"},
    "min": {"min", "mins", "minute", "minutes", "分钟"},
    "h": {"h", "hr", "hrs", "hour", "hours", "小时"},
    "%": {"%", "percent", "percentage", "pct", "百分比", "百分数", "百分率"},
    "pp": {"pp", "percentagepoint", "percentagepoints", "百分点", "个百分点"},
    "B": {"b", "byte", "bytes", "字节"},
    "KB": {"kb", "kbyte", "kilobyte", "kilobytes", "千字节"},
    "MB": {"mb", "mbyte", "megabyte", "megabytes", "兆字节"},
    "GB": {"gb", "gbyte", "gigabyte", "gigabytes"},
    "TB": {"tb", "terabyte", "terabytes"},
    "m": {"m", "meter", "meters", "metre", "metres", "米"},
    "cm": {"cm", "centimeter", "centimeters", "厘米"},
    "mm": {"mm", "millimeter", "millimeters", "毫米"},
    "km": {"km", "kilometer", "kilometers", "千米", "公里"},
    "K": {"k", "kelvin"},
    "degC": {"°c", "c", "celsius", "摄氏度"},
    "dB": {"db", "decibel", "decibels", "分贝"},
    "W": {"w", "watt", "watts", "瓦"},
    "kW": {"kw", "kilowatt", "kilowatts", "千瓦"},
    "V": {"v", "volt", "volts", "伏"},
    "A": {"a", "ampere", "amperes", "安"},
    "Hz": {"hz", "hertz", "赫兹"},
}

_UNIT_LOOKUP: dict[str, str] = {}
for _canon, _alias in _UNIT_ALIASES.items():
    _UNIT_LOOKUP[normalize_label(_canon)] = _canon
    for _a in _alias:
        _UNIT_LOOKUP.setdefault(normalize_label(_a), _canon)

_NON_UNIT_WORDS = {
    "a", "b", "c", "d", "e", "f", "g", "and", "or", "of", "vs", "versus", "all",
    "only", "none", "mean", "total", "max", "min", "avg", "left", "right", "top",
    "bottom", "control", "test", "train", "val", "ours", "base",
}


def _looks_like_unit(candidate: str) -> bool:
    c = nfkc(candidate).strip()
    if not c or len(c) > 14:
        return False
    low = c.casefold()
    if low in _NON_UNIT_WORDS:
        return False
    if re.fullmatch(r"[0-9.\s+\-]+", c):
        return False
    if re.fullmatch(r"[A-Za-z]", c) and not c.islower():
        # a single capital letter is much more likely a subfigure tag
        return False
    if re.fullmatch(r"[A-Za-z%‰°μµΩ/·^\-\s.0-9]+", c):
        return True
    if re.fullmatch(r"[\u4e00-\u9fff]{1,6}", c):
        return True
    return False


def parse_label_unit(text: Any) -> tuple[str, str | None, str]:
    """Split "Accuracy (%)" / "耗时（毫秒）" into (name, unit, raw)."""
    raw = nfkc(text).strip()
    if not raw:
        return "", None, raw
    m = re.search(r"[\(（\[【]\s*([^\)）\]】]{1,14})\s*[\)）\]】]\s*$", raw)
    if m and _looks_like_unit(m.group(1)):
        unit = m.group(1).strip()
        name = (raw[: m.start()] + raw[m.end() :]).strip()
        return name or raw, unit, raw
    return raw, None, raw


def normalize_unit(unit: Any) -> str | None:
    if unit is None:
        return None
    u = normalize_label(unit)
    if not u:
        return None
    return _UNIT_LOOKUP.get(u, nfkc(unit).strip())


_TIME_SECONDS = {"s": 1.0, "ms": 1e-3, "us": 1e-6, "ns": 1e-9, "min": 60.0, "h": 3600.0}
_BYTES = {"B": 1.0, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12}


def unit_factor(src_unit: str | None, dst_unit: str | None) -> float | None:
    """Factor converting a value in src_unit into dst_unit."""
    s, d = normalize_unit(src_unit), normalize_unit(dst_unit)
    if s is None or d is None:
        return None
    if s == d:
        return 1.0
    if s in _TIME_SECONDS and d in _TIME_SECONDS:
        return _TIME_SECONDS[s] / _TIME_SECONDS[d]
    if s in _BYTES and d in _BYTES:
        return _BYTES[s] / _BYTES[d]
    if {s, d} <= {"%", "pp"}:
        return 1.0
    return None


_UNIT_FAMILY = {
    "s": "time", "ms": "time", "us": "time", "ns": "time", "min": "time", "h": "time",
    "B": "bytes", "KB": "bytes", "MB": "bytes", "GB": "bytes", "TB": "bytes",
    "%": "ratio", "pp": "ratio",
}


def unit_family(unit: str | None) -> str | None:
    n = normalize_unit(unit)
    return _UNIT_FAMILY.get(n) if n else None


# --------------------------------------------------------------------------- #
# numbers / cells
# --------------------------------------------------------------------------- #

_NUM_RE = re.compile(
    r"^[\s]*([+\-−–]?)\s*([0-9][0-9\s,]*)(?:\.([0-9]+))?\s*([%‰]|[eE][+\-]?[0-9]+)?\s*$"
)


def parse_number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return None
        return float(value)
    text = nfkc(value).strip()
    if not text:
        return None
    text = text.replace("\u2212", "-")
    m = _NUM_RE.match(text)
    if not m:
        return None
    sign = -1.0 if m.group(1) == "-" else 1.0
    whole = m.group(2).replace(" ", "").replace(",", "")
    frac = m.group(3)
    try:
        num = float(whole + ("." + frac if frac else ""))
    except ValueError:
        return None
    return sign * num


def number_like(value: Any) -> bool:
    return parse_number(value) is not None


def fmt_num(value: float | None, digits: int = 3) -> str:
    if value is None:
        return "-"
    if abs(value - round(value)) < 1e-9:
        return str(int(round(value)))
    s = f"{value:.{digits}f}".rstrip("0").rstrip(".")
    return s or "0"


def tolerance(axis_span: float | None, source_value: float | None) -> float:
    parts = [0.005 * abs(axis_span or 0.0), 0.02 * abs(source_value or 0.0), 1e-9]
    return max(parts)


def col_letter(index: int) -> str:
    """0-based column index -> Excel letters."""
    out = ""
    n = int(index) + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def a1_cell(row_1based: int, col_0based: int) -> str:
    return f"{col_letter(col_0based)}{int(row_1based)}"


def a1_key(cell: str):
    """Sort key for an A1 reference, so ranges are always emitted top-down."""
    m = re.match(r"^([A-Z]+)([0-9]+)$", str(cell or "").strip().upper())
    if not m:
        return (0, 0)
    letters, row = m.group(1), int(m.group(2))
    col = 0
    for ch in letters:
        col = col * 26 + (ord(ch) - 64)
    return (row, col)


def a1_span(cells) -> str:
    """Smallest rectangular range covering the given A1 cells."""
    items = [c for c in cells if c]
    if not items:
        return ""
    keys = sorted({a1_key(c): c for c in items}.items())
    first, last = keys[0][1], keys[-1][1]
    return first if first == last else "%s:%s" % (first, last)


def a1_range(row0: int, row1: int, col0: int, col1: int) -> str:
    a = a1_cell(row0, col0)
    b = a1_cell(row1, col1)
    return a if a == b else f"{a}:{b}"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def to_jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_jsonable(v) for v in value]
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return round(value, 6)
    return value


def median(values: Iterable[float]) -> float:
    vals = sorted(float(v) for v in values)
    if not vals:
        return 0.0
    mid = len(vals) // 2
    if len(vals) % 2:
        return vals[mid]
    return (vals[mid - 1] + vals[mid]) / 2.0


def dedupe_keep_order(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out = []
    for item in items:
        key = normalize_label(item)
        if key and key not in seen:
            seen.add(key)
            out.append(item)
    return out