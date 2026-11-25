"""Source tables (CSV / XLSX) with original cell indices preserved.

The public payload keeps every row exactly as stored in the file (no shifting,
no padding), so A1 references computed from row index + 1 always point at the
cell the analyst can click in Excel.
"""

from __future__ import annotations

import csv
import io
import math
from dataclasses import dataclass, field

from . import config
from .util import (a1_cell, a1_span, nfkc, normalize_label, parse_label_unit,
                   parse_number)


class SourceError(ValueError):
    pass


@dataclass
class Cell:
    row: int          # 0-based
    col: int          # 0-based
    value: object     # str | int | float | None

    @property
    def a1(self) -> str:
        return a1_cell(self.row + 1, self.col)


@dataclass
class Table:
    name: str
    rows: list = field(default_factory=list)

    def cell(self, row: int, col: int):
        if 0 <= row < len(self.rows) and 0 <= col < len(self.rows[row]):
            return Cell(row, col, self.rows[row][col])
        return None

    def a1(self, row: int, col: int) -> str:
        return a1_cell(row + 1, col)


def _clean_cell(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        if value.is_integer():
            return int(value)
        return value
    if isinstance(value, int):
        return value
    text = str(value)
    if text == "":
        return None
    return text


def _trim_trailing_empty_rows(rows):
    while rows and all(c is None or (isinstance(c, str) and not c.strip()) for c in rows[-1]):
        rows.pop()
    return rows


def read_csv(data: bytes, name: str):
    text = None
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:  # pragma: no cover - latin-1 always decodes
        raise SourceError("无法解码 CSV 文件")
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text, newline=""), dialect)
    rows = []
    for index, raw in enumerate(reader):
        if index >= config.MAX_SOURCE_ROWS:
            raise SourceError("CSV 行数超过限制 %d" % config.MAX_SOURCE_ROWS)
        rows.append([_clean_cell(v) for v in raw])
    _trim_trailing_empty_rows(rows)
    return [Table(name=name, rows=rows)]


def read_xlsx(data: bytes, name: str):
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover
        raise SourceError("缺少 openpyxl，无法读取 Excel") from exc
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise SourceError("无法打开 Excel 文件: %s" % exc) from exc
    tables = []
    try:
        for ws in wb.worksheets:
            rows = []
            for r_index, raw in enumerate(ws.iter_rows(values_only=True)):
                if r_index >= config.MAX_SOURCE_ROWS:
                    raise SourceError("工作表 %s 行数超过限制" % ws.title)
                rows.append([_clean_cell(v) for v in raw])
            _trim_trailing_empty_rows(rows)
            tables.append(Table(name=ws.title, rows=rows))
    finally:
        wb.close()
    return tables


def load_source(data: bytes, filename: str):
    lower = (filename or "").lower()
    if lower.endswith(".csv") or lower.endswith(".tsv") or lower.endswith(".txt"):
        return read_csv(data, filename)
    if lower.endswith(".xlsx") or lower.endswith(".xlsm"):
        return read_xlsx(data, filename)
    raise SourceError("源表仅支持 CSV / XLSX")


def public_sheets(tables):
    return [{"name": t.name, "rows": t.rows} for t in tables]


# --------------------------------------------------------------------------- #
# header detection and value lookup
# --------------------------------------------------------------------------- #

@dataclass
class Header:
    table: Table
    row_index: int
    labels: list
    units: list
    names: list


def _score_header_row(row):
    texts = [c for c in row if isinstance(c, str) and c.strip()]
    if len(texts) < 2:
        return -1
    numeric = sum(1 for c in row if isinstance(c, (int, float)) and not isinstance(c, bool))
    return len(texts) * 2 - numeric * 3


def detect_headers(tables):
    headers = []
    for table in tables:
        best = None
        for idx, row in enumerate(table.rows[:12]):
            score = _score_header_row(row)
            if score <= 0:
                continue
            raw_labels = [nfkc(c).strip() if c is not None else "" for c in row]
            labels = [x for x in raw_labels if x]
            if len(labels) < 2:
                continue
            if best is None or score > best[0]:
                best = (score, idx, raw_labels)
        if best is None:
            continue
        _, idx, raw_labels = best
        names, units = [], []
        for label in raw_labels:
            nm, unit, _raw = parse_label_unit(label)
            names.append(nm)
            units.append(unit)
        headers.append(Header(table, idx, raw_labels, units, names))
    return headers


def header_columns(header: Header):
    """Split data columns into numeric and textual ones."""
    table = header.table
    body = table.rows[header.row_index + 1 :]
    numeric_cols, text_cols = [], []
    for col in range(len(header.labels)):
        values = [row[col] for row in body if col < len(row) and row[col] is not None]
        if not values:
            continue
        numeric = sum(1 for v in values if parse_number(v) is not None)
        if numeric >= max(1, int(len(values) * 0.6)):
            numeric_cols.append(col)
        else:
            text_cols.append(col)
    return numeric_cols, text_cols


def _label_cols(header: Header):
    _numeric_cols, text_cols = header_columns(header)
    return text_cols or [0]


def lookup_rows(header: Header, row_label: str):
    """Rows whose label column matches the group label, most specific first."""
    table = header.table
    body = table.rows[header.row_index + 1 :]
    target = normalize_label(row_label)
    if not target:
        return []
    cols = _label_cols(header)
    exact, prefix, contains = [], [], []
    for offset, row in enumerate(body):
        row_index = header.row_index + 1 + offset
        for col in cols:
            if col >= len(row):
                continue
            value = row[col]
            if not isinstance(value, str):
                continue
            nv = normalize_label(value)
            if not nv:
                continue
            if nv == target:
                exact.append(row_index)
                break
            if len(target) >= 2 and (nv.startswith(target) or nv.endswith(target)):
                prefix.append(row_index)
                break
            if len(target) >= 2 and target in nv:
                contains.append(row_index)
                break
    return exact or prefix or contains


def pick_numeric_column(header: Header, column_label):
    numeric_cols, _text_cols = header_columns(header)
    if column_label:
        target = normalize_label(column_label)
        best = None
        for col in numeric_cols:
            label = header.names[col] if col < len(header.names) else ""
            nl = normalize_label(label)
            if not nl:
                continue
            if nl == target:
                return col
            if target and (target in nl or nl in target) and best is None:
                best = col
        if best is not None:
            return best
    if numeric_cols:
        return numeric_cols[-1]
    return None


def aggregate(header: Header, col: int, rows):
    values, cells = [], []
    for row_index in rows:
        cell = header.table.cell(row_index, col)
        if cell is None:
            continue
        num = parse_number(cell.value)
        if num is None:
            continue
        values.append(num)
        cells.append(cell.a1)
    if not values:
        return None
    return {
        "value": sum(values) / len(values),
        "n": len(values),
        "cells": cells,
        "range": span_cells(cells),
        "raw_values": values,
    }


def span_cells(cells):
    return a1_span(cells)


def describe_location(header: Header, col: int, cells):
    label = header.labels[col] if col < len(header.labels) else ("col%d" % (col + 1))
    return {
        "sheet": header.table.name,
        "range": span_cells(cells),
        "label": "%s · %s" % (header.table.name, label or "列"),
    }