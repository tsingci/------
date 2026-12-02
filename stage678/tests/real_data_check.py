"""真实数据集批量验证：任务6 能否识别 recipe 指向的 sheet 与目标列。

从 questions.parquet 取本地文件齐全的 bar 样本，按源文件去重后逐个检查：
* recipe 指定的 sheet 是否被识别为有布局（wide/long）的区域；
* recipe 指定的目标列是否落在该区域的数值列（系列）中。

用法：
    python -m stage678.tests.real_data_check --limit 20
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import pandas as pd

from .. import excel_organizer
from ..common import normalize_label

DATASET = Path(r"D:\期中期末资源资料\大三上\机器视觉\111")


def _region_header_names(info: dict) -> dict:
    """列字母 -> 该列的表头名称（归一化）。"""
    preview_headers = info.get("preview", {}).get("headers", [])
    out = {}
    # preview headers 与区域列顺序一致，区域起始列需要从 range 推断
    import re
    m = re.match(r"([A-Z]+)\d+", info.get("range", ""))
    start_col = 0
    if m:
        letters = m.group(1)
        n = 0
        for ch in letters:
            n = n * 26 + (ord(ch) - 64)
        start_col = n - 1
    for idx, name in enumerate(preview_headers):
        from ..common import col_letter
        out[col_letter(start_col + idx)] = normalize_label(name)
    return out


def check_one(source_path: Path, recipe: dict) -> tuple[str, str]:
    """返回 (是否识别到目标sheet, 目标列是否在数值列中)。"""
    result = excel_organizer.inspect_workbook(source_path)
    target_sheet = recipe.get("sheet")
    info = next((r for r in result["regions"]
                 if normalize_label(r["sheet"]) == normalize_label(target_sheet)),
                None)
    if info is None or info.get("layout") is None:
        return "sheet_missing", "-"
    header_map = _region_header_names(info)
    target_col = normalize_label(recipe.get("column"))
    # 宽表：数值系列列的表头名集合；长表：值列
    if info.get("layout") == "wide":
        numeric_headers = {header_map.get(c) for c in info.get("series_cols", [])}
    else:
        numeric_headers = {header_map.get(info.get("value_col"))}
    column_ok = target_col in numeric_headers
    return "sheet_ok", "column_ok" if column_ok else "column_missing"


def run(limit: int) -> None:
    pf = DATASET / "questions.parquet"
    df = pd.read_parquet(
        pf, columns=["figure_file", "source_file", "chart_type",
                     "recipe", "answer"], engine="pyarrow")
    df = df[df["chart_type"] == "bar"]

    seen, cases = set(), []
    for _, row in df.iterrows():
        sp = DATASET / row["source_file"]
        if not sp.exists() or sp.suffix.lower() == ".xls":
            continue
        if row["source_file"] in seen:
            continue
        seen.add(row["source_file"])
        cases.append((sp, row["recipe"]))
        if len(cases) >= limit:
            break

    sheet_ok = col_ok = errors = 0
    failures = []
    for sp, recipe in cases:
        try:
            s_res, c_res = check_one(sp, recipe)
        except Exception as exc:  # noqa: BLE001
            errors += 1
            failures.append((sp.name, "exception:%s" % type(exc).__name__))
            continue
        if s_res == "sheet_ok":
            sheet_ok += 1
        if c_res == "column_ok":
            col_ok += 1
        else:
            failures.append((sp.name, c_res))

    total = len(cases)
    print("检查源文件数：%d" % total)
    print("目标 sheet 识别成功：%d/%d = %.2f"
          % (sheet_ok, total, sheet_ok / total if total else 0))
    print("目标列落在数值列：%d/%d = %.2f"
          % (col_ok, total, col_ok / total if total else 0))
    print("解析异常：%d" % errors)
    if failures:
        print("--- 失败/异常明细（前 10）---")
        for name, reason in failures[:10]:
            print("  %s : %s" % (name, reason))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--limit", type=int, default=20)
    args = p.parse_args()
    run(args.limit)


if __name__ == "__main__":
    main()
