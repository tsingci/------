# -*- coding: utf-8 -*-
"""端到端验证：recipe_runner 在全部 bar 样本上独立重算，对比标准答案。

口径：
* 自动成功 = run_recipe 返回 ok，且与 answer 误差在 5% 相对容差内；
* 数值错误 = 返回 ok 但值对不上（需要重点排查的 bug）；
* 需 AI = 返回 needs_ai，按 reason 归类。
.xls 老格式与本地缺失文件跳过。

用法：
    python -m stage678.tests.e2e_check            # 全部 bar
    python -m stage678.tests.e2e_check --limit 50
"""

from __future__ import annotations

import argparse
import math
import time
from collections import Counter
from pathlib import Path

import pandas as pd

from ..common import parse_number
from ..recipe_runner import run_recipe

DATASET = Path(r"D:/期中期末资源资料/大三上/机器视觉/111")
REL_TOL = 0.05


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= max(0.0, REL_TOL * abs(b))


def run(limit: int | None) -> None:
    df = pd.read_parquet(
        DATASET / "questions.parquet",
        columns=["source_file", "chart_type", "recipe", "answer"],
        engine="pyarrow")
    df = df[df["chart_type"] == "bar"].drop_duplicates(subset=["source_file"])

    ok = wrong = skipped = 0
    reasons: Counter = Counter()
    wrong_examples = []
    total = 0
    start = time.time()
    eligible = len(df)
    for _, r in df.iterrows():
        sp = DATASET / r["source_file"]
        if not sp.exists() or sp.suffix.lower() not in (".xlsx", ".xlsm"):
            skipped += 1
            continue
        total += 1
        try:
            out = run_recipe(sp, r["recipe"])
        except Exception as exc:  # noqa: BLE001 单文件异常不影响全量统计
            reasons["exception:%s" % type(exc).__name__] += 1
            continue
        if out["status"] == "needs_ai":
            reasons[out["reason"].split(":")[0]] += 1
        else:
            gold = parse_number(r["answer"]["value"])
            got = float(out["value"])
            is_pct = str(r["answer"].get("unit", "")).strip() == "%"
            # % 口径在源表里不统一：有的存小数（0.7297）、有的已存百分比（78.57），
            # 在原值与 ×100 两个候选里取能对上的，避免误伤已经是百分比的值
            if gold is not None and (
                    _close(got, gold) or
                    (is_pct and _close(got * 100.0, gold))):
                ok += 1
            else:
                wrong += 1
                if len(wrong_examples) < 12:
                    wrong_examples.append(
                        (sp.name, out.get("value"), gold, out.get("used_cells")))
        if total % 50 == 0:
            print("  已处理 %d/%d，用时 %.0f 秒，当前自动成功 %d"
                  % (total, eligible, time.time() - start, ok), flush=True)
        if limit is not None and total >= limit:
            break

    print("参与统计的 bar 源文件：%d（跳过缺失/.xls %d）" % (total, skipped))
    print("自动成功：%d = %.1f%%" % (ok, 100 * ok / total if total else 0))
    print("数值错误：%d = %.1f%%" % (wrong, 100 * wrong / total if total else 0))
    print("需 AI：%d = %.1f%%" % (sum(reasons.values()),
                                  100 * sum(reasons.values()) / total if total else 0))
    print("\n需 AI 原因分布：")
    for reason, n in reasons.most_common():
        print("  %-22s %d" % (reason, n))
    if wrong_examples:
        print("\n--- 数值错误样例（重算值 / 标准答案 / 单元格）---")
        for name, got, gold, cells in wrong_examples:
            print("  %s : %s / %s / %s" % (name, got, gold, cells))


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--limit", type=int, default=None)
    args = p.parse_args()
    run(args.limit)


if __name__ == "__main__":
    main()
