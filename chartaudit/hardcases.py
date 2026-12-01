"""Exhaustive hard-case inventory: what cannot be solved, and on what evidence.

For every one of the 1,119 public manifest rows that is not a locally paired
bar+XLSX sample, this module records the *concrete* missing evidence (file not
redistributed / non-XLSX source / unsupported chart type / ambiguous recipe),
so "cannot solve" is a documented conclusion rather than an omission.  It also
classifies the dev/heldout prediction failures by cause.

Nothing here reads gold values; it consumes the public manifest + scored JSON.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from backend import config

DEFAULT_INVENTORY = config.REPO_ROOT / "outputs" / "cli-inventory"


def build(inventory=None, scored=None, out=None):
    inv_dir = Path(inventory) if inventory else DEFAULT_INVENTORY
    manifest = json.loads((inv_dir / "manifest.json").read_text(encoding="utf-8"))
    out_dir = Path(out) if out else inv_dir / "hardcases"
    out_dir.mkdir(parents=True, exist_ok=True)

    by_status = Counter()
    hard = []
    for row in manifest:
        by_status[row["status"]] += 1
        if row["status"] == "paired_bar":
            continue
        reasons = []
        if not row["have_figure"]:
            reasons.append("figure_file 指向的文件在本机不存在（PlotGround 有 279 篇论文"
                           "因 all-rights-reserved 未随数据集分发图片/补充材料）")
        if not row["have_source"]:
            reasons.append("source_file 指向的补充源表在本机不存在")
        if row["have_figure"] and row["have_source"] and not row["source_is_xlsx"]:
            reasons.append("源文件是 %s，首版 CLI 只做 XLSX/CSV；文件已保留未改动"
                           % Path(row["source_file"]).suffix.lower())
        if row["have_figure"] and row["have_source"] and row["source_is_xlsx"] \
                and row["chart_type"] != "bar":
            reasons.append("chart_type=%s 超出首版线性竖直柱图/直接取值/均值的范围"
                           % row["chart_type"])
        if row["recipe_ambiguous"]:
            reasons.append("recipe 语义不足以无歧义复算：" +
                           "；".join(row["recipe_ambiguity_reasons"] or []))
        hard.append({"sample_id": row["sample_id"], "paper_id": row["paper_id"],
                     "doi": row["doi"], "chart_type": row["chart_type"],
                     "status": row["status"], "split": row["split"],
                     "have_figure": row["have_figure"],
                     "have_source": row["have_source"],
                     "evidence_gaps": reasons,
                     "next_step": row["next_step"]})

    failures = Counter()
    failure_rows = []
    if scored and Path(scored).is_file():
        for s in json.loads(Path(scored).read_text(encoding="utf-8")):
            for reason in dict.fromkeys(s.get("failure_reasons") or []):
                failures[reason] += 1
            if s.get("failure_reasons"):
                failure_rows.append({"sample_id": s["sample_id"],
                                     "split": s["split"],
                                     "reasons": list(dict.fromkeys(s["failure_reasons"]))})

    summary = {
        "total_manifest": len(manifest),
        "status_counts": dict(by_status),
        "hard_cases_documented": len(hard),
        "prediction_failure_counts": dict(failures.most_common()),
        "prediction_failure_rows": len(failure_rows),
        "note": "hard cases are enumerated, not silently dropped; missing files are "
                "not downloaded (copyright / requester-pays S3 is out of scope for "
                "the local CLI acceptance).",
    }
    (out_dir / "hardcase_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "hardcases.json").write_text(
        json.dumps(hard, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "prediction_failures.json").write_text(
        json.dumps(failure_rows, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary
