"""任务 6/7/8 的统一命令行入口，供 CLI 主系统（曹维宏模块）串接。

示例：
    # 任务 6：整理 XLSX（多候选时加 --region r2 人工/AI 选定）
    python -m stage678.cli organize data.xlsx --out outputs/run1
    # 任务 7：匹配图表与标准区域
    python -m stage678.cli match reading.json outputs/run1/organize.json --out outputs/run1
    # 任务 8：对齐评分（自定义允许误差）
    python -m stage678.cli score reading.json outputs/run1/organize.json \
        outputs/run1/mapping.json --out outputs/run1 --rel-tol 0.05
    # 一条命令自动跑 6 -> 7 -> 8
    python -m stage678.cli run reading.json data.xlsx --out outputs/run1
    # 按 recipe 从原始单元格独立重算（主系统串接入口）
    python -m stage678.cli recipe data.xlsx recipe.json --out result.json
    # 接口格式转换
    python -m stage678.cli convert raw.json reading.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import (chart_matcher, convert_format, excel_organizer, recipe_runner,
               scoring)


def _dump(obj, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    return path


def _load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# 子命令
# --------------------------------------------------------------------------- #

def _cmd_organize(args):
    out_dir = Path(args.out)
    result = excel_organizer.organize(args.xlsx, args.region)
    _dump(result, out_dir / "organize.json")
    if result["status"] == "need_user_choice":
        print("发现 %d 个候选区域，需要用户确认；请用 --region 重新选择："
              % result["region_count"])
        for r in result["regions"]:
            print("  %s  sheet=%s range=%s 置信度=%s"
                  % (r["region_id"], r["sheet"], r["range"], r["confidence"]))
        return 1
    print("任务6完成：标准 CSV -> %s（%d 条记录）"
          % (result["standard_csv"], len(result["records"])))
    return 0


def _cmd_match(args):
    reading = _load(args.reading)
    organize = _load(args.organize)
    mapping = chart_matcher.match(reading, organize, args.region)
    out = _dump(mapping, Path(args.out) / "mapping.json")
    if mapping["status"] == "need_user_choice":
        print("任务7：候选区域无法自动确定，请用 --region 选择：")
        for c in mapping["candidates"]:
            print("  %s  score=%s  %s"
                  % (c["region_id"], c["score"], "；".join(c["evidence"])))
        return 1
    print("任务7完成：%s 区域 %s"
          % (mapping["status"], mapping["selected_region_id"]))
    print("mapping -> %s" % out)
    return 0


def _cmd_score(args):
    reading = _load(args.reading)
    organize = _load(args.organize)
    mapping = _load(args.mapping)
    scored = scoring.score(reading, organize, mapping,
                           abs_tol=args.abs_tol, rel_tol=args.rel_tol)
    out_dir = Path(args.out)
    _dump(scored, out_dir / "scored.json")
    csv_path = out_dir / "scored.csv"
    scoring.write_scored_csv(scored, csv_path)
    s = scored["summary"]
    print("任务8完成：准确率 %s（%d/%d），严格口径 %s，待复核 %d"
          % (s["accuracy"], s["correct"], s["comparable_points"],
             s["accuracy_strict"], s["review"]))
    print("scored -> %s" % out_dir / "scored.json")
    return 0


def _cmd_run(args):
    """自动串起 6 -> 7 -> 8，任何一步需要人工确认就停下并报告。"""
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    reading = _load(args.reading)

    # 任务 6
    organize = excel_organizer.organize(args.xlsx, args.region)
    _dump(organize, out_dir / "organize.json")
    if organize["status"] == "need_user_choice":
        print("任务6需要人工确认区域，已输出 organize.json，流程暂停")
        return 1

    # 任务 7
    mapping = chart_matcher.match(reading, organize, args.region)
    _dump(mapping, out_dir / "mapping.json")
    if mapping["status"] == "need_user_choice":
        print("任务7需要人工确认区域，已输出 mapping.json，流程暂停")
        return 1

    # 任务 8
    scored = scoring.score(reading, organize, mapping,
                           abs_tol=args.abs_tol, rel_tol=args.rel_tol)
    _dump(scored, out_dir / "scored.json")
    scoring.write_scored_csv(scored, out_dir / "scored.csv")

    s = scored["summary"]
    print("6->7->8 全部跑通，输出目录：%s" % out_dir)
    print("准确率=%s（%d/%d） 严格口径=%s 待复核=%d"
          % (s["accuracy"], s["correct"], s["comparable_points"],
             s["accuracy_strict"], s["review"]))
    return 0


def _cmd_recipe(args):
    """按 recipe 从原始单元格独立重算，供主系统直接串接。"""
    recipe = _load(args.recipe)
    result = recipe_runner.run_recipe(args.xlsx, recipe)
    out = _dump(result, Path(args.out))
    if result["status"] == "needs_ai":
        print("规则无法自动重算（%s），需交视觉模型处理" % result["reason"])
        print("result -> %s" % out)
        return 1
    print("重算完成：%s = %s（%d 行）"
          % (result["sheet"], result["value_text"], result["matched_rows"]))
    print("result -> %s" % out)
    return 0


def _cmd_convert(args):
    out = convert_format.convert(args.input, args.output,
                                 config=args.config, reverse=args.reverse)
    print("格式转换完成 -> %s" % out)
    return 0


def _build_parser():
    p = argparse.ArgumentParser(prog="stage678",
                                description="任务6/7/8：XLSX整理、图表匹配、准确率评分")
    sub = p.add_subparsers(dest="command", required=True)

    o = sub.add_parser("organize", help="任务6：整理 XLSX 并导出标准 CSV")
    o.add_argument("xlsx")
    o.add_argument("--out", required=True)
    o.add_argument("--region", default=None, help="多候选时选定的区域 id")

    m = sub.add_parser("match", help="任务7：匹配图表与标准数据区域")
    m.add_argument("reading")
    m.add_argument("organize")
    m.add_argument("--out", required=True)
    m.add_argument("--region", default=None)

    s = sub.add_parser("score", help="任务8：对齐数据并计算准确率")
    s.add_argument("reading")
    s.add_argument("organize")
    s.add_argument("mapping")
    s.add_argument("--out", required=True)
    s.add_argument("--abs-tol", type=float, default=scoring.DEFAULT_ABS_TOL)
    s.add_argument("--rel-tol", type=float, default=scoring.DEFAULT_REL_TOL)

    r = sub.add_parser("run", help="一条命令自动跑 6->7->8")
    r.add_argument("reading")
    r.add_argument("xlsx")
    r.add_argument("--out", required=True)
    r.add_argument("--region", default=None)
    r.add_argument("--abs-tol", type=float, default=scoring.DEFAULT_ABS_TOL)
    r.add_argument("--rel-tol", type=float, default=scoring.DEFAULT_REL_TOL)

    rc = sub.add_parser("recipe", help="按 recipe 从原始单元格独立重算")
    rc.add_argument("xlsx")
    rc.add_argument("recipe", help="recipe JSON 文件路径")
    rc.add_argument("--out", required=True)

    c = sub.add_parser("convert", help="接口 JSON 格式转换")
    c.add_argument("input")
    c.add_argument("output")
    c.add_argument("--config", default=None)
    c.add_argument("--reverse", action="store_true")
    return p


def main(argv=None):
    args = _build_parser().parse_args(argv)
    handlers = {"organize": _cmd_organize, "match": _cmd_match,
                "score": _cmd_score, "run": _cmd_run,
                "recipe": _cmd_recipe, "convert": _cmd_convert}
    return handlers[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
