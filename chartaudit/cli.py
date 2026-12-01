"""ChartAudit local CLI.

    python -m chartaudit audit 论文.pdf 源数据.xlsx --out outputs/check-01
    python -m chartaudit audit ... --target "Figure 2B" --mapping map.json
    python -m chartaudit bench --out outputs/bench-01 --split dev --limit 20
    python -m chartaudit synth --out outputs/synth --count 2000
    python -m chartaudit inventory --out outputs/inventory

Accuracy-first rules enforced here and in :mod:`chartaudit.engine`:
* gold answers / recipes are read *only* by ``bench``'s scorer, never passed to
  the predictor (the CLI audit / digitization path);
* LLM is never used to decide a number;
* profile mappings are gated on an exact SHA-256 match;
* ambiguous pairs stay ``review``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import engine, report


def _build_parser():
    p = argparse.ArgumentParser(
        prog="chartaudit",
        description="本地 CLI：科研论文图表与 XLSX 源数据核验 (accuracy-first)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__)
    sub = p.add_subparsers(dest="command")

    a = sub.add_parser("audit", help="审计一份 PDF 与一份 XLSX/CSV")
    a.add_argument("pdf", help="论文 PDF 路径")
    a.add_argument("source", nargs="?", default=None, help="作者发布的 XLSX/CSV 源表")
    a.add_argument("--out", "-o", required=True, help="输出目录（不会覆盖已有文件）")
    a.add_argument("--target", default=None,
                   help='指定目标子图，如 "Figure 2B" / "图2B"')
    a.add_argument("--mapping", default=None,
                   help="显式映射 JSON 文件或内联 JSON（人工指定单列统计）")
    a.add_argument("--overwrite", action="store_true", help="允许复用已有输出目录")
    a.add_argument("--no-images", action="store_true", help="不生成带框局部图片")

    b = sub.add_parser("bench", help="可续跑、答案隔离的批量评测")
    b.add_argument("--out", "-o", required=True, help="评测工作目录（可续跑）")
    b.add_argument("--split", choices=("dev", "heldout", "all"), default="dev")
    b.add_argument("--limit", type=int, default=0, help="仅处理前 N 条（0=全部）")
    b.add_argument("--force", action="store_true", help="忽略已完成结果重跑")
    b.add_argument("--dataset", default=None, help="questions.parquet 路径")
    b.add_argument("--data-root", default=None, help="figures/ 与 source/ 所在目录")
    b.add_argument("--no-ocr", action="store_true", help="关闭本地 OCR（更快，覆盖率更低）")

    s = sub.add_parser("synth", help="生成可复现的合成柱图 + XLSX/PDF 配对")
    s.add_argument("--out", "-o", required=True, help="输出目录")
    s.add_argument("--count", type=int, default=2000, help="样本数（默认 2000）")
    s.add_argument("--seed", type=int, default=20261127, help="随机种子")
    s.add_argument("--start", type=int, default=0, help="起始编号（可分片并行）")

    inv = sub.add_parser("inventory", help="建立/刷新全量 1119 样本清单")
    inv.add_argument("--out", "-o", required=True, help="清单输出目录")
    inv.add_argument("--dataset", default=None)
    inv.add_argument("--data-root", default=None)

    d = sub.add_parser("demo", help="阶段一验收：通过/差异/待复核三样例")
    d.add_argument("--out", "-o", required=True, help="样例输出目录")

    c = sub.add_parser("controlled", help="受控改值变体：差异 precision/recall")
    c.add_argument("--out", "-o", required=True, help="变体输出目录")
    c.add_argument("--manifest", default=None, help="合成样本 manifest.json")
    c.add_argument("--seed", type=int, default=424242)
    c.add_argument("--no-ocr", action="store_true")

    se = sub.add_parser("synth-eval", help="合成语料独立评分（答案隔离）")
    se.add_argument("--manifest", default=None, help="合成样本 manifest.json")
    se.add_argument("--out", "-o", default=None, help="评分输出目录")
    se.add_argument("--limit", type=int, default=0)

    hc = sub.add_parser("hardcases", help="穷举硬性无法解决的样本与证据缺口")
    hc.add_argument("--inventory", default=None, help="清单目录")
    hc.add_argument("--scored", default=None, help="scored.json")
    hc.add_argument("--out", "-o", default=None)

    rg = sub.add_parser("regressions", help="方案 §4 关键回归用例")
    rg.add_argument("--out", "-o", required=True)

    pb = sub.add_parser("pdfbench", help="完整 PDF+XLSX 验收（>=10 篇 / 30 目标）")
    pb.add_argument("--out", "-o", default=None)
    pb.add_argument("--inventory", default=None)
    pb.add_argument("--count", type=int, default=30)

    lm = sub.add_parser("model", help="轻量模型训练/增益评估（方案 §5③）")
    lm.add_argument("--out", "-o", required=True)
    lm.add_argument("--manifest", default=None)
    lm.add_argument("--train-limit", type=int, default=0)
    lm.add_argument("--eval-limit", type=int, default=0)

    mg = sub.add_parser("model-gain", help="轻量模型在真实 dev/heldout 的精确增益")
    mg.add_argument("--model", default=None)
    mg.add_argument("--out", "-o", default=None)
    return p


def _cmd_audit(args):
    from . import engine as eng
    result = eng.audit(args.pdf, args.source, out_dir=args.out,
                       target=args.target, mapping_path=args.mapping,
                       emit_images=not args.no_images)
    out = report.write_report(result, args.out, pdf_path=args.pdf,
                              emit_images=not args.no_images,
                              overwrite=args.overwrite)
    counts = result["summary"]["counts"]
    print("ChartAudit audit -> %s" % out)
    print("  items=%d 一致=%d 有差异=%d 待复核=%d" % (
        result["summary"]["items"], counts.get("consistent", 0),
        counts.get("difference", 0), counts.get("review", 0)))
    for item in result["items"]:
        print("  [%s] %-6s %s | %s" % (
            item["item_id"], item["decision_zh"],
            item.get("title") or ("图 %s%s" % (item["target"].get("figure"),
                                               item["target"].get("subpanel") or "")),
            item["decision_reason"][:110]))
    print("  JSON: %s  CSV: %s  summary: %s" % (
        out / "report.json", out / "report.csv", out / "summary.json"))
    return 0


def _cmd_bench(args):
    from . import bench
    result = bench.run(args)
    print(result["console"])
    return 0


def _cmd_synth(args):
    from . import synth
    result = synth.generate(args.out, count=args.count, seed=args.seed,
                            start=args.start)
    print("ChartAudit synth -> %s" % result["out"])
    print("  generated=%d  seed=%d  manifest=%s" % (
        result["generated"], result["seed"], result["manifest"]))
    return 0


def _cmd_inventory(args):
    from . import bench
    result = bench.build_inventory(args.dataset, args.data_root, args.out)
    print("ChartAudit inventory -> %s" % result["path"])
    print("  total=%d img=%d src=%d both=%d both_xlsx=%d paired_bar=%d simple_paired=%d" % (
        result["total"], result["have_image"], result["have_source"],
        result["have_both"], result["xlsx_available"], result["paired_bar"],
        result["simple_paired"]))
    return 0


def _cmd_demo(args):
    from . import demos
    result = demos.run(args.out)
    for name in ("pass", "difference", "review"):
        r = result["results"][name]
        print("  %-10s -> %-12s %s" % (name, r["items"][0]["decision"],
                                       r["items"][0]["reason"][:100]))
    print("ChartAudit demo acceptance: %s -> %s" % (
        "PASS" if result["ok"] else "FAIL", Path(args.out) / "acceptance.json"))
    return 0 if result["ok"] else 1


def _cmd_controlled(args):
    from . import variants
    result = variants.run(args.out, manifest=args.manifest, seed=args.seed,
                          use_ocr=not args.no_ocr)
    print("ChartAudit controlled variants -> %s" % args.out)
    print("  variants=%d alerts=%d true_positive=%d" % (
        result["total_variants"], result["alerts"], result["true_positive"]))
    print("  difference_precision=%s difference_recall=%s" % (
        result["difference_precision"]["value"], result["difference_recall"]["value"]))
    print("  failure_reasons=%s" % json.dumps(result["failure_reasons"], ensure_ascii=False))
    return 0


def _cmd_synth_eval(args):
    from . import synth_eval
    result = synth_eval.run(args.manifest, out=args.out, limit=args.limit)
    print("ChartAudit synth-eval -> %s" % (args.out or "eval/"))
    print("  total=%d reads=%d coverage=%s" % (
        result["total"], result["reads"], result["coverage"]["value"]))
    print("  ±2=%s ±5=%s" % (result["within_±2"]["value"], result["within_±5"]["value"]))
    print("  decisions=%s" % json.dumps(result["decisions"], ensure_ascii=False))
    print("  failures=%s" % json.dumps(result["failure_reasons"], ensure_ascii=False))
    return 0


def _cmd_hardcases(args):
    from . import hardcases
    result = hardcases.build(args.inventory, args.scored, args.out)
    print("ChartAudit hardcases -> %s" % (args.out or "hardcases/"))
    print("  manifest=%d documented=%d status=%s" % (
        result["total_manifest"], result["hard_cases_documented"],
        json.dumps(result["status_counts"], ensure_ascii=False)))
    print("  prediction_failures=%s" % json.dumps(
        result["prediction_failure_counts"], ensure_ascii=False))
    return 0


def _cmd_regressions(args):
    from . import regressions
    result = regressions.run(args.out)
    for name, case in result["cases"].items():
        print("  %-26s expected=%-11s observed=%-11s %s" % (
            name, case["expected"], case["observed"],
            "PASS" if case["ok"] else "FAIL"))
    print("ChartAudit regressions: %d/%d -> %s" % (
        result["passed"], result["total"],
        Path(args.out) / "regression_summary.json"))
    return 0 if result["ok"] else 1


def _cmd_pdfbench(args):
    from . import pdfbench
    result = pdfbench.run(args.out, args.inventory, args.count)
    print("ChartAudit pdfbench -> %s" % (args.out or "outputs/cli-pdfbench"))
    print("  pairs=%d distinct_paper_groups=%d audited=%d errors=%d" % (
        result["pairs"], result["distinct_paper_groups"],
        result["audited"], result["errors"]))
    print("  decision_totals=%s" % json.dumps(result["decision_totals"], ensure_ascii=False))
    return 0


def _cmd_model(args):
    from . import lightmodel
    result = lightmodel.run(args.out, args.manifest, args.train_limit, args.eval_limit)
    dev = result["synthetic_dev"]
    print("ChartAudit model -> %s" % args.out)
    print("  kind=%s train_samples=%d enabled=%s" % (
        result["model"]["kind"], result["model"]["train_samples"],
        result["enabled"]))
    print("  synthetic_dev: raw_within2=%s corrected_within2=%s gain_mae=%s" % (
        dev["raw_within_2"], dev["corrected_within_2"], dev["gain_mae"]))
    return 0


def _cmd_model_gain(args):
    from . import model_gain
    result = model_gain.run(args.model, out=args.out)
    for split in ("dev", "heldout"):
        r = result[split]
        print("  %s: n=%d ±2 %d->%d (gain %+d) MAE %s->%s" % (
            split, r.get("readable_samples", 0),
            r.get("raw_within_2", 0), r.get("corrected_within_2", 0),
            r.get("gain_within_2", 0), r.get("raw_mae"), r.get("corrected_mae")))
    print("  enabled_by_dev_gain=%s heldout_used_for_tuning=%s" % (
        result["enabled_by_dev_gain"], result["heldout_used_for_tuning"]))
    return 0


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 2
    handlers = {"audit": _cmd_audit, "bench": _cmd_bench,
                "synth": _cmd_synth, "inventory": _cmd_inventory,
                "demo": _cmd_demo, "controlled": _cmd_controlled,
                "synth-eval": _cmd_synth_eval, "hardcases": _cmd_hardcases,
                "regressions": _cmd_regressions, "pdfbench": _cmd_pdfbench,
                "model": _cmd_model, "model-gain": _cmd_model_gain}
    try:
        return handlers[args.command](args)
    except (FileNotFoundError, ValueError) as exc:
        print("chartaudit: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
