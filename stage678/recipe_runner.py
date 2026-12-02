# -*- coding: utf-8 -*-
"""任务 8 的溯源基础：按 recipe 从原始单元格独立重算标准值。

与 ``excel_organizer`` 共享同一套 Sheet 结构和 common 工具，数值全部直接
来自工作簿单元格，AI 不参与任何数值决定。先复用 excel_organizer 的区域
切分与表头定位，再在选定区域内做筛选和聚合，避免把标题行、ANOVA 统计块
误当成数据。支持：

* 列引用：实际表头名、``Unnamed: N``（pandas 全局第 N 列）、反引号、列字母；
* row_filter：``==`` / ``!=`` / ``<=`` 等、``is [not] null``、``in [列表]``、
  多条件 ``and`` / ``&``，允许周围带自然语言说明；
* derived_columns：四则运算、括号、``==`` 与 ``|`` 布尔、``regex_extract``，
  派生列可引用前面定义的其他派生列；
* aggregate：direct / mean / sum / count / median / log10 / neg_log10 /
  proportion（proportion 按 direct 处理，百分比已在派生列里算好）。

无法解析的自然语言 row_filter 返回 ``needs_ai``，交视觉模型处理，不硬猜。

若 recipe 带 ``computed_value``（预期值），重算完成后还会做一次独立复现
校验：只有从原始单元格算出的结果（或其 ×100，兼容百分比口径）能在容差内
复现预期值才返回 ``ok``；对不上说明查找指令与预期值脱节，返回
``needs_ai``（recipe_unverifiable），绝不自信地给出无法复现的数值。
"""

from __future__ import annotations

import ast
import math
import re
from pathlib import Path

from .common import (a1_cell, fmt, nfkc, normalize_label, parse_number)
from .excel_organizer import (Sheet, _content_bounds, _find_header,
                              _is_blank, _split_regions, load_workbook)

_UNNAMED_RE = re.compile(r"^Unnamed:\s*(\d+)$", re.IGNORECASE)
_COL_N_RE = re.compile(r"^col_(\d+)$", re.IGNORECASE)
_LETTER_RE = re.compile(r"^[A-Z]{1,3}$")

# 独立重算值复现 computed_value 的相对容差
_REPRO_TOL = 0.05


# --------------------------------------------------------------------------- #
# 区域上下文：封装局部视图、表头与列解析
# --------------------------------------------------------------------------- #

class RegionCtx:
    """一个候选区域的局部工作环境，所有列索引均为相对区域的局部索引。"""

    def __init__(self, sheet: Sheet, region: tuple, derived_map: dict,
                 header_override: int | None = None):
        self.sheet = sheet
        self.r0, self.r1, self.c0, self.c1 = region
        self.region_rows = [
            [sheet.rows[ri][ci] if ci < len(sheet.rows[ri]) else None
             for ci in range(self.c0, self.c1 + 1)]
            for ri in range(self.r0, self.r1 + 1)]
        self.header_idx = self._resolve_header(header_override)
        self.derived_map = derived_map
        self._name_map = self._build_pandas_names()

    def _resolve_header(self, header_override: int | None) -> int:
        # recipe 明确给出 header= 行号（相对 sheet 的 0-based）时优先采用
        if header_override is not None:
            local = header_override - self.r0
            if 0 <= local < len(self.region_rows):
                return local
        return _find_header(self.region_rows)

    @property
    def local_width(self) -> int:
        return self.c1 - self.c0 + 1

    def _build_pandas_names(self) -> dict:
        """模拟 pandas 对表头的命名：空 -> Unnamed:N，重复 -> 加 .k 后缀。"""
        seen: dict = {}
        out: dict = {}
        for lci in range(self.local_width):
            v = self.region_rows[self.header_idx][lci]
            if _is_blank(v):
                name = "Unnamed: %d" % (self.c0 + lci)
            else:
                base = str(v)
                if base not in seen:
                    seen[base] = 0
                    name = base
                else:
                    seen[base] += 1
                    name = "%s.%d" % (base, seen[base])
            out[name] = lci
        return out

    def resolve(self, col_ref: str) -> int | None:
        """列引用 -> 局部列索引；找不到返回 None。"""
        text = _strip_quotes(nfkc(col_ref))
        if not text:
            return None
        # 1) 精确匹配 pandas 列名（覆盖 %.4 这类重命名）
        if text in self._name_map:
            return self._name_map[text]
        # 2) 全局编号类：Unnamed / col_ / 列字母，换算成局部
        m = _UNNAMED_RE.match(text) or _COL_N_RE.match(text)
        if m:
            local = int(m.group(1)) - self.c0
            return local if 0 <= local < self.local_width else None
        if _LETTER_RE.match(text):
            local = _letter_to_index(text) - self.c0
            return local if 0 <= local < self.local_width else None
        # 3) 表头名归一化匹配（兼容大小写/标点差异与多行表头）
        target = normalize_label(text)
        scan_to = min(self.header_idx + 1, len(self.region_rows))
        for hr in range(scan_to):
            for ci, v in enumerate(self.region_rows[hr]):
                if normalize_label(v) == target:
                    return ci
        for hr in range(min(8, len(self.region_rows))):
            for ci, v in enumerate(self.region_rows[hr]):
                if normalize_label(v) == target:
                    return ci
        return None

    def raw_local(self, local_ri: int, local_ci: int):
        row = self.region_rows[local_ri]
        return row[local_ci] if local_ci < len(row) else None

    def global_a1(self, local_ri: int, local_ci: int) -> str:
        return a1_cell(self.r0 + local_ri, self.c0 + local_ci)


def _strip_quotes(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == "`" and text[-1] == "`":
        text = text[1:-1]
    return text.strip()


def _letter_to_index(text: str) -> int:
    n = 0
    for ch in text:
        n = n * 26 + (ord(ch) - 64)
    return n - 1


# --------------------------------------------------------------------------- #
# 派生表达式：列名替换 + AST 白名单安全求值
# --------------------------------------------------------------------------- #

_SAFE_NODES = (
    ast.Expression, ast.BinOp, ast.UnaryOp, ast.Compare, ast.Constant,
    ast.Name, ast.Load,
)
_SAFE_OPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.BitOr,
             ast.USub, ast.UAdd, ast.Eq)


class _ExprError(ValueError):
    pass


def _find_matching_paren(text: str, open_pos: int) -> int:
    depth = 0
    for i in range(open_pos, len(text)):
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return i
    raise _ExprError("括号不匹配: %s" % text)


def _split_top_commas(text: str) -> list:
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts


def _numeric_or_zero(v) -> float:
    num = parse_number(v)
    return 0.0 if num is None else num


def _replace_regex_calls(expr: str, ctx: RegionCtx, local_ri: int,
                        variables: dict) -> str:
    """regex_extract(列, 正则) -> 变量（数字或匹配文本）。"""
    pos = expr.find("regex_extract(")
    while pos != -1:
        end = _find_matching_paren(expr, pos + len("regex_extract"))
        inside = expr[pos + len("regex_extract("):end]
        parts = _split_top_commas(inside)
        if len(parts) < 2:
            raise _ExprError("regex_extract 参数不足: %s" % inside)
        ci = ctx.resolve(parts[0].strip())
        if ci is None:
            raise _ExprError("regex_extract 列无法解析: %s" % parts[0])
        pattern = parts[1].strip().strip("'\"")
        raw = ctx.raw_local(local_ri, ci)
        source = "" if raw is None else str(raw)
        m = re.search(pattern, source)
        if m is None:
            raise _ExprError("regex_extract 未匹配: %s in %s"
                             % (pattern, source))
        group = m.group(1) if m.groups() else m.group(0)
        tag = "regex%d" % len(variables)
        num = parse_number(group)
        variables[tag] = num if num is not None else group
        expr = expr[:pos] + tag + expr[end + 1:]
        pos = expr.find("regex_extract(")
    return expr


def _replace_backtick_cols(expr: str, ctx: RegionCtx, local_ri: int,
                           variables: dict) -> str:
    """反引号列引用 -> 数值变量。"""
    out, i = [], 0
    while i < len(expr):
        if expr[i] == "`":
            j = expr.find("`", i + 1)
            if j == -1:
                raise _ExprError("反引号不匹配: %s" % expr)
            ci = ctx.resolve(expr[i + 1:j])
            if ci is None:
                raise _ExprError("列无法解析: %s" % expr[i + 1:j])
            tag = "v%d" % len(variables)
            raw = ctx.raw_local(local_ri, ci)
            num = parse_number(raw)
            # 保留原始类型：数值用 float，文本留给字符串比较
            variables[tag] = num if num is not None else raw
            out.append(tag)
            i = j + 1
        else:
            out.append(expr[i])
            i += 1
    return "".join(out)


def _replace_bare_cols(expr: str, ctx: RegionCtx, local_ri: int,
                       variables: dict, stack: tuple = ()) -> str:
    """裸名：先匹配其他派生列（递归求值），再匹配表头里的合法标识符列。"""
    for name in sorted(ctx.derived_map, key=len, reverse=True):
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
            continue
        token = "v%d" % len(variables)
        new_expr, n = re.subn(r"\b%s\b" % re.escape(name), token, expr)
        if n:
            if name in stack:
                raise _ExprError("派生列循环引用: %s" % name)
            sub = eval_derived(ctx.derived_map[name], ctx, local_ri,
                               stack + (name,))
            variables[token] = _numeric_or_zero(sub)
            expr = new_expr
    # 表头里的合法标识符列（含多行表头）
    names = []
    for hr in range(min(ctx.header_idx + 1, len(ctx.region_rows))):
        for ci, v in enumerate(ctx.region_rows[hr]):
            if isinstance(v, str) and v.strip() and re.match(
                    r"^[A-Za-z_][A-Za-z0-9_]*$", v.strip()):
                names.append((v.strip(), ci))
    for name, ci in sorted(names, key=lambda x: -len(x[0])):
        token = "v%d" % len(variables)
        new_expr, n = re.subn(r"\b%s\b" % re.escape(name), token, expr)
        if n:
            raw = ctx.raw_local(local_ri, ci)
            num = parse_number(raw)
            # 保留原始类型，文本列（如 strain）才能做 == 字符串比较
            variables[token] = num if num is not None else raw
            expr = new_expr
    return expr


def eval_derived(expr: str, ctx: RegionCtx, local_ri: int,
                 stack: tuple = ()):
    """对某数据行求值派生表达式，返回数值（float）或匹配文本（str）。"""
    variables: dict = {}
    work = nfkc(expr)
    work = _replace_regex_calls(work, ctx, local_ri, variables)
    work = _replace_backtick_cols(work, ctx, local_ri, variables)
    work = _replace_bare_cols(work, ctx, local_ri, variables, stack)
    try:
        tree = ast.parse(work, mode="eval")
    except SyntaxError as exc:
        raise _ExprError("表达式无法解析: %s" % work) from exc
    for node in ast.walk(tree):
        if isinstance(node, _SAFE_NODES):
            continue
        if isinstance(node, ast.operator) or isinstance(node, ast.cmpop):
            if isinstance(node, _SAFE_OPS):
                continue
        raise _ExprError("表达式含不允许的节点: %s" % type(node).__name__)
    return eval(compile(tree, "<derived>", "eval"),
                {"__builtins__": {}}, variables)


# --------------------------------------------------------------------------- #
# row_filter 条件解析与逐行求值
# --------------------------------------------------------------------------- #

_COND_FIND = re.compile(
    r"(?P<col>`[^`]+`|[A-Za-z0-9_][A-Za-z0-9_ .()/:%&\-]*?)\s*"
    r"(?P<op>==|!=|<=|>=|<|>|is\s+not\s+null|is\s+null)\s*"
    r"(?P<val>'[^']*'|\"[^\"]*\"|[0-9]+(?:\.[0-9]+)?|True|False)?",
    re.IGNORECASE)

_IN_LIST_RE = re.compile(
    r"(?P<col>`[^`]+`|[A-Za-z0-9_][A-Za-z0-9_ .()/:%&\-]*?)\s+in\s+"
    r"(?P<list>\[[^\]]*\])", re.IGNORECASE)


def _parse_literal(val: str):
    if val is None:
        return None
    if val in ("True", "False"):
        return val == "True"
    if val.startswith("'") or val.startswith('"'):
        return val[1:-1]
    return float(val)


def parse_conditions(expr: str) -> list:
    """从 row_filter 提取条件；纯自然语言提取不到任何条件时抛 _ExprError。"""
    raw = expr.replace("&", " and ").strip()
    if raw.lower() in ("all rows", "all non-null rows"):
        return []

    conds = []
    text = _IN_LIST_RE.sub(" ", raw)
    for m in _IN_LIST_RE.finditer(raw):
        literals = re.findall(r"'([^']*)'|([0-9]+(?:\.[0-9]+)?)",
                              m.group("list"))
        vals = [a if a else float(b) for a, b in literals]
        conds.append({"col": m.group("col").strip(), "op": "in",
                      "value": vals})
    # 先按 and 分块，再在每块内提取，避免连接词被当成列名
    for chunk in re.split(r"\s+and\s+", text, flags=re.IGNORECASE):
        m = _COND_FIND.search(chunk)
        if m is None:
            continue  # 纯说明性文字块，没有可执行条件
        op = re.sub(r"\s+", " ", m.group("op").lower())
        col = m.group("col").strip()
        # 去掉自然语言连接词 then / filter 前缀
        for _ in range(3):
            cleaned = re.sub(r"^(?:then|filter)\s+", "", col,
                             flags=re.IGNORECASE)
            if cleaned == col:
                break
            col = cleaned
        conds.append({"col": col, "op": op,
                      "value": _parse_literal(m.group("val"))})
    if not conds:
        raise _ExprError("无法解析筛选条件: %s" % raw)
    return conds


def _condition_value(ctx: RegionCtx, local_ri: int, col_ref: str,
                     cache: dict):
    """条件列在某行的值：派生列走表达式，否则取原始单元格。"""
    bare = _strip_quotes(col_ref)
    key = (local_ri, bare)
    if key in cache:
        return cache[key]
    if bare in ctx.derived_map:
        val = eval_derived(ctx.derived_map[bare], ctx, local_ri)
    else:
        ci = ctx.resolve(col_ref)
        if ci is None:
            raise _ExprError("筛选列无法解析: %s" % col_ref)
        val = ctx.raw_local(local_ri, ci)
    cache[key] = val
    return val


def _match_one(left, op: str, right) -> bool:
    if op == "is null":
        return _is_blank(left)
    if op == "is not null":
        return not _is_blank(left)
    if _is_blank(left):
        return False

    if op == "in":
        num_l = parse_number(left)
        for item in right:
            if num_l is not None and parse_number(item) is not None:
                if math.isclose(num_l, parse_number(item), abs_tol=1e-9):
                    return True
            elif normalize_label(left) == normalize_label(item):
                return True
        return False

    if isinstance(right, bool):
        if isinstance(left, bool):
            ok = left
        else:
            num = parse_number(left)
            ok = num is not None and num != 0
        return ok if op == "==" else not ok

    num_l, num_r = parse_number(left), parse_number(right)
    both_num = num_l is not None and num_r is not None
    if op in ("<=", ">=", "<", ">"):
        if not both_num:
            return False
        if op == "<=":
            return num_l <= num_r
        if op == ">=":
            return num_l >= num_r
        if op == "<":
            return num_l < num_r
        return num_l > num_r

    if both_num:
        ok = math.isclose(num_l, num_r, rel_tol=1e-9, abs_tol=1e-9)
    else:
        ok = normalize_label(left) == normalize_label(right)
    return ok if op == "==" else not ok


def row_matches(ctx: RegionCtx, local_ri: int, conds: list,
                cache: dict) -> bool:
    for c in conds:
        left = _condition_value(ctx, local_ri, c["col"], cache)
        if not _match_one(left, c["op"], c["value"]):
            return False
    return True


# --------------------------------------------------------------------------- #
# 聚合与主入口
# --------------------------------------------------------------------------- #

def expr_columns_resolvable(ctx: RegionCtx, expr: str) -> bool:
    """派生表达式引用的原始列能否在该区域解析（用于区域候选判断）。"""
    work = nfkc(expr)
    refs = re.findall(r"`([^`]+)`", work)
    stripped = re.sub(r"`[^`]+`", " ", work).replace("regex_extract", " ")
    # 裸名：pandas 列名 / 其他派生列，按长度降序做子串匹配
    candidates = list(ctx._name_map) + list(ctx.derived_map)
    for name in sorted(set(candidates), key=len, reverse=True):
        if name and name in stripped:
            refs.append(name)
    for ref in refs:
        if ref in ctx.derived_map:
            continue
        if ctx.resolve(ref) is None:
            return False
    return True


def _aggregate(agg: str, values: list) -> float:
    if agg in ("direct", "proportion"):
        return values[0]
    if agg == "mean":
        return sum(values) / len(values)
    if agg == "sum":
        return sum(values)
    if agg == "count":
        return float(len(values))
    if agg == "median":
        s = sorted(values)
        mid = len(s) // 2
        return s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2
    if agg == "log10":
        return math.log10(values[0])
    if agg == "neg_log10":
        return -math.log10(values[0])
    raise _ExprError("不支持的聚合: %s" % agg)


_HDR_RE = re.compile(r"header\s*=\s*(\d+)")


def _extract_header_override(row_filter: str) -> int | None:
    """从 row_filter 提取 pandas 的 header= 行号（0-based），没有则 None。"""
    m = _HDR_RE.search(row_filter or "")
    return int(m.group(1)) if m else None


def _needs(reason: str) -> dict:
    return {"status": "needs_ai", "reason": reason, "used_cells": []}


def _reproduces(got: float, expected: float) -> bool:
    """独立重算值能否在相对容差内复现预期值（computed_value）。"""
    return abs(got - expected) <= _REPRO_TOL * abs(expected)


def _collect(ctx: "RegionCtx", col: str, agg: str, conds: list,
             derived_map: dict):
    """在一个区域内按条件筛选，取 col 的值并聚合，返回 (标量, 溯源单元格)。

    找不到任何匹配行或列无法解析时抛 _ExprError，交上层转 needs_ai。
    """
    cache: dict = {}
    values, used_cells = [], []
    for local_ri in range(ctx.header_idx + 1, len(ctx.region_rows)):
        if not row_matches(ctx, local_ri, conds, cache):
            continue
        if col in derived_map:
            num = parse_number(
                eval_derived(derived_map[col], ctx, local_ri))
            ci = ctx.resolve(_first_colref(derived_map[col]))
            if num is None:
                continue
            values.append(num)
        elif agg == "count":
            # count 统计非空记录数，文本列（如基因名）同样计入
            ci = ctx.resolve(col)
            if ci is None or _is_blank(ctx.raw_local(local_ri, ci)):
                continue
            values.append(1.0)
        else:
            ci = ctx.resolve(col)
            if ci is None:
                continue
            num = parse_number(ctx.raw_local(local_ri, ci))
            if num is None:
                continue
            values.append(num)
        if ci is not None:
            used_cells.append(ctx.global_a1(local_ri, ci))
    if not values:
        raise _ExprError("no_matching_rows")
    if agg == "proportion":
        # 全 0/1：取真值占比；单值：视为已存好的百分比直接取；
        # 多个不同的非 0/1 值：分子不明确，交视觉模型，不硬取首值
        if all(v in (0.0, 1.0) for v in values):
            ones = sum(1 for v in values if v == 1.0)
            return ones / len(values), sorted(set(used_cells))
        if len(set(values)) > 1:
            raise _ExprError("proportion_needs_review")
        return values[0], sorted(set(used_cells))
    return _aggregate(agg, values), sorted(set(used_cells))


def _effective_target(recipe: dict, target_col: str, derived_map: dict) -> str:
    """column 是原始列时，若某派生列只对该列做一元换算（如 /1000、/1e9），
    说明答案要的是换算后的单位，改用该派生列。引用多个列的不触发。"""
    if target_col in derived_map:
        return target_col
    dcv = recipe.get("derived_columns")
    if dcv is None:
        return target_col
    for d in dcv:
        refs = re.findall(r"`([^`]+)`", d["expr"])
        if len(refs) == 1 and refs[0] == target_col:
            return d["name"]
    return target_col


def run_recipe(path: str | Path, recipe: dict) -> dict:
    """按 recipe 独立重算，返回结果、溯源单元格与状态。"""
    sheet_name = recipe.get("sheet")
    # 只加载目标工作表，跳过文件里其他巨大的工作表
    sheets = load_workbook(path, only_sheet=sheet_name)
    sheet = sheets[0] if sheets else None
    if sheet is None:
        return _needs("sheet_not_found")

    derived_map = {}
    dcv = recipe.get("derived_columns")
    if dcv is not None and len(dcv) > 0:
        for d in dcv:
            derived_map[d["name"]] = d["expr"]

    try:
        conds = parse_conditions(recipe.get("row_filter") or "all rows")
    except _ExprError as exc:
        return _needs(str(exc))

    bounds = _content_bounds(sheet.rows)
    if bounds is None:
        return _needs("empty_sheet")
    header_override = _extract_header_override(
        recipe.get("row_filter") or "")
    contexts = [RegionCtx(sheet, rg, derived_map, header_override)
                for rg in _split_regions(sheet.rows, bounds,
                                         split_columns=False)]

    target_col = _effective_target(
        recipe, recipe.get("column"), derived_map)
    # 能解析目标列（或派生表达式）的区域才是候选
    usable = []
    for ctx in contexts:
        if target_col in derived_map:
            if expr_columns_resolvable(ctx, derived_map[target_col]):
                usable.append((ctx, None))
        else:
            target_ci = ctx.resolve(target_col)
            if target_ci is not None:
                usable.append((ctx, target_ci))
    if not usable:
        return _needs("column_not_found:%s" % target_col)
    if len(usable) > 1:
        # 多区域都能解析：条件列也能在该区域解析的优先
        refined = []
        for ctx, ci in usable:
            ok = True
            for c in conds:
                bare = _strip_quotes(c["col"])
                if bare in derived_map:
                    continue
                if ctx.resolve(c["col"]) is None:
                    ok = False
                    break
            if ok:
                refined.append((ctx, ci))
        if len(refined) == 1:
            usable = refined
        else:
            return _needs("ambiguous_region")
    ctx, target_ci = usable[0]

    agg = str(recipe.get("aggregate") or "mean").lower()
    try:
        result, used_cells = _collect(
            ctx, target_col, agg, conds, derived_map)
    except _ExprError as exc:
        return _needs(str(exc))
    except (TypeError, ZeroDivisionError, ValueError) as exc:
        return _needs("eval_error:%s" % type(exc).__name__)

    # normalization：相对参考值的比值或 log2 比值
    norm = recipe.get("normalization") or {}
    ntype = norm.get("type")
    if ntype in ("ratio_to_reference", "log2_ratio_to_reference"):
        ref = norm.get("reference") or {}
        ref_conds = conds
        if ref.get("row_filter"):
            try:
                ref_conds = parse_conditions(ref["row_filter"])
            except _ExprError as exc:
                return _needs(str(exc))
        ref_col = ref.get("column")
        ref_agg = str(ref.get("aggregate") or "direct").lower()
        try:
            ref_val, ref_cells = _collect(
                ctx, ref_col, ref_agg, ref_conds, derived_map)
        except _ExprError as exc:
            return _needs(str(exc))
        except (TypeError, ZeroDivisionError, ValueError) as exc:
            return _needs("eval_error:%s" % type(exc).__name__)
        if ref_val == 0:
            return _needs("reference_zero")
        if ntype == "ratio_to_reference":
            result = result / ref_val
        else:
            result = math.log2(result / ref_val)
        used_cells = sorted(set(used_cells) | set(ref_cells))

    # 独立复现校验：recipe 带 computed_value 时，只有从原始单元格独立重算的
    # 结果能复现它才自动采纳；对不上说明查找指令与预期值脱节（坏 recipe），
    # 不硬凑数值，安全降级交人工。无该字段时信任重算结果，保持通用。
    expected = recipe.get("computed_value")
    if expected is not None:
        exp_num = parse_number(expected)
        # computed_value 口径也不统一（小数 0.55 或百分比 72.97），原值与 ×100
        # 任一能复现即可；都对不上才是查找指令与预期值脱节的坏 recipe
        if exp_num is None or not (
                _reproduces(result, exp_num) or
                _reproduces(result * 100.0, exp_num)):
            return _needs("recipe_unverifiable:got %s want %s"
                          % (fmt(result), fmt(exp_num)))

    return {
        "status": "ok",
        "value": result,
        "value_text": fmt(result),
        "aggregate": agg,
        "matched_rows": len(used_cells),
        "used_cells": used_cells,
        "sheet": sheet.name,
    }


def _first_colref(expr: str) -> str | None:
    m = re.search(r"`([^`]+)`", expr)
    return m.group(1) if m else None
