# -*- coding: utf-8 -*-
"""基线第三次：Figure 2C / T60 / CyA+ 人工显式映射的受控核验实验。

用法（在项目根目录执行）：
    python test\\实验材料与结果\\基线第三次\\baseline_third.py

脚本只读取生产源码与原始论文/Excel，所有新文件都写在 test/实验材料与结果/基线第三次/runs/ 下，
不会覆盖 outputs/ 里已有的自动映射 review 基线结果，也不会修改原始 PDF/XLSX。
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import openpyxl
import pymupdf
from PIL import Image, ImageDraw

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #

SCRIPT_DIR = Path(__file__).resolve().parent
# SCRIPT_DIR 本身是「基线第三次」目录；parents[0]=实验材料与结果, [1]=test, [2]=机器视觉项目
PROJECT_ROOT = SCRIPT_DIR.parents[2]

DEFAULT_PDF = PROJECT_ROOT / "论文" / "Rudgalvyte-et-al-eLife-103497.pdf"
DEFAULT_SOURCE = PROJECT_ROOT / "论文" / "elife-103497-fig2-data1.xlsx"
DEFAULT_MAPPING = SCRIPT_DIR / "mapping_figure2c_t60_cya_plus.json"

TARGET = "Figure 2C"
SHEET = "Figure 2b"
COLUMN = 13          # M 列（1-based openpyxl）
ROW_START, ROW_END = 5, 31
BLANK_FROM, BLANK_TO = 22, 31   # 空值副本：把 M22:M31 留空（10 格）
PLUS_DELTA = 20.0

EXPECTED = {
    "full":   "consistent",
    "plus20": "difference",
    "blank":  "review",
}
VARIANT_ZH = {
    "full": "完整数据副本",
    "plus20": "M5:M31 有效数字 +20 副本",
    "blank": "M22:M31 留空副本",
}
# 仅在首次核验失败时才允许尝试的候选 bar_index。
# 2 与 3 是同一根右侧灰柱的两个重叠矢量矩形，属于同一物理柱，不是换柱子碰运气。
FALLBACK_BAR_INDICES = [3, 2]

SHORT_KEYS = {
    "decision": "decision",
    "decision_reason": "decision_reason",
    "read_value": "read_value",
    "read_method": "read_method",
    "read_pixel_value": "read_pixel_value",
    "read_interval": "read_interval",
    "read_rect": "read_rect",
    "read_bar_count": "read_bar_count",
    "read_axis_ticks": "read_axis_ticks",
    "read_tick_values": "read_tick_values",
    "read_axis_residual": "read_axis_residual",
    "source_sheet": "source_sheet",
    "source_range": "source_range",
    "source_aggregate": "source_aggregate",
    "source_value": "source_value",
    "source_n": "source_n",
    "source_expected_n": "source_expected_n",
    "source_missing_cells": "source_missing_cells",
    "evidence_image": "evidence_image",
}


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #

def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def numeric_values(ws, col: int, start: int, end: int):
    """返回 [(单元格坐标, 数值)]，只收有效数字。"""
    out = []
    for r in range(start, end + 1):
        cell = ws.cell(row=r, column=col)
        v = cell.value
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)):
            out.append((cell.coordinate, float(v)))
        elif isinstance(v, str) and v.strip():
            try:
                out.append((cell.coordinate, float(v.strip())))
            except ValueError:
                pass
    return out


def make_variant(original: Path, dst: Path, variant: str) -> dict:
    """从原始工作簿另存副本；绝不写回 original。"""
    wb = openpyxl.load_workbook(original, data_only=False)
    if SHEET not in wb.sheetnames:
        raise ValueError("原始工作簿缺少工作表 %s" % SHEET)
    ws = wb[SHEET]
    before = numeric_values(ws, COLUMN, ROW_START, ROW_END)
    changed = []
    if variant == "full":
        pass
    elif variant == "plus20":
        for addr, val in before:
            ws[addr] = val + PLUS_DELTA
            changed.append({"cell": addr, "old": round(val, 6),
                            "new": round(val + PLUS_DELTA, 6)})
    elif variant == "blank":
        for r in range(BLANK_FROM, BLANK_TO + 1):
            addr = ws.cell(row=r, column=COLUMN).coordinate
            ws[addr] = None
            changed.append({"cell": addr, "old": "cleared", "new": None})
    else:
        raise ValueError("未知变体 %s" % variant)
    dst.parent.mkdir(parents=True, exist_ok=True)
    wb.save(dst)
    wb.close()

    check = openpyxl.load_workbook(dst, read_only=True, data_only=True)
    after = numeric_values(check[SHEET], COLUMN, ROW_START, ROW_END)
    check.close()
    return {
        "variant": variant,
        "path": str(dst),
        "sha256": sha256(dst),
        "cells_before": len(before),
        "cells_after": len(after),
        "mean_before": round(sum(v for _, v in before) / len(before), 6) if before else None,
        "mean_after": round(sum(v for _, v in after) / len(after), 6) if after else None,
        "changed_cells": changed,
    }


def run_audit(pdf: Path, workbook: Path, mapping: Path, out_dir: Path) -> dict:
    """调用现有 CLI，返回进程记录与实际报告目录。"""
    cmd = [sys.executable, "-m", "chartaudit", "audit", str(pdf), str(workbook),
           "--target", TARGET, "--mapping", str(mapping), "--out", str(out_dir)]
    proc = subprocess.run(cmd, cwd=str(PROJECT_ROOT), capture_output=True,
                          text=True, encoding="utf-8", errors="replace")
    actual = None
    for cand in [out_dir] + [Path(str(out_dir) + "-%d" % i) for i in range(2, 11)]:
        if (cand / "report.json").is_file():
            actual = cand
            break
    return {
        "command": " ".join(cmd),
        "cwd": str(PROJECT_ROOT),
        "returncode": proc.returncode,
        "stdout": proc.stdout[-4000:],
        "stderr": proc.stderr[-2000:],
        "requested_out": str(out_dir),
        "actual_out": str(actual) if actual else None,
    }


def read_report(run_dir: Path, proc: dict) -> dict:
    if not proc["actual_out"]:
        raise RuntimeError("审计未生成 report.json；返回码=%s" % proc["returncode"])
    rp = Path(proc["actual_out"]) / "report.json"
    data = json.loads(rp.read_text(encoding="utf-8"))
    if not data.get("items"):
        raise RuntimeError("report.json 中没有 items")
    item = data["items"][0]
    read = item.get("read_uncertainty") or {}
    src = item.get("source") or {}
    mapping = item.get("mapping") or {}
    spec = mapping.get("spec") or {}
    ev_img = item.get("evidence_image")
    ev_path = Path(proc["actual_out"]) / ev_img if ev_img else None
    flat = {}
    for zh, key in SHORT_KEYS.items():
        if key == "decision":
            flat[zh] = item.get("decision")
        elif key == "decision_reason":
            flat[zh] = item.get("decision_reason")
        elif key == "read_value":
            flat[zh] = read.get("value")
        elif key == "read_method":
            flat[zh] = read.get("method")
        elif key == "read_pixel_value":
            flat[zh] = read.get("pixel_value")
        elif key == "read_interval":
            flat[zh] = read.get("interval")
        elif key == "read_rect":
            flat[zh] = read.get("rect")
        elif key == "read_bar_count":
            flat[zh] = read.get("bar_count")
        elif key == "read_axis_ticks":
            # 这里存的是刻度在 PDF 页面上的行坐标（像素/pt），不是 100/50/0 数据值。
            flat[zh] = read.get("axis_ticks")
        elif key == "read_tick_values":
            # 真正的数据刻度值在 extras.tick_values（由刻度行 + 声明刻度拟合得到）。
            flat[zh] = (read.get("extras") or {}).get("tick_values")
        elif key == "read_axis_residual":
            flat[zh] = read.get("axis_residual")
        elif key == "source_sheet":
            flat[zh] = src.get("sheet")
        elif key == "source_range":
            flat[zh] = src.get("range")
        elif key == "source_aggregate":
            flat[zh] = src.get("aggregate")
        elif key == "source_value":
            flat[zh] = src.get("value")
        elif key == "source_n":
            flat[zh] = src.get("n")
        elif key == "source_expected_n":
            flat[zh] = src.get("expected_n")
        elif key == "source_missing_cells":
            flat[zh] = src.get("missing_cells")
        elif key == "evidence_image":
            flat[zh] = ev_img
    flat["证据文件存在"] = bool(ev_path and ev_path.is_file())
    flat["证据文件字节"] = ev_path.stat().st_size if ev_path and ev_path.is_file() else 0
    flat["证据文件路径"] = str(ev_path) if ev_path else None
    flat["映射模式"] = data.get("mapping_mode")
    flat["映射规格"] = spec
    flat["目标"] = item.get("target")
    flat["单位"] = item.get("unit")
    flat["原始JSON路径"] = str(rp)
    return flat


def roi_page_rect(mapping: dict, pdf: Path) -> list:
    page_no = int(mapping.get("page") or 1)
    doc = pymupdf.open(str(pdf))
    try:
        page = doc.load_page(page_no - 1)
        w, h = page.rect.width, page.rect.height
    finally:
        doc.close()
    x0, y0, x1, y1 = [float(v) for v in mapping["roi"]]
    return [round(x0 * w, 3), round(y0 * h, 3), round(x1 * w, 3), round(y1 * h, 3)]


def check_item(item: dict, variant: str, mapping: dict, roi_rect: list) -> list:
    """返回问题列表；空列表表示通过。"""
    problems = []
    exp = EXPECTED[variant]
    if item.get("decision") != exp:
        problems.append("决策 %s != 预期 %s" % (item.get("decision"), exp))
    if item.get("source_sheet") != SHEET:
        problems.append("源表 %s != %s" % (item.get("source_sheet"), SHEET))
    # source.range 由引擎按「实际取到的数字单元格」自动压缩：完整/改值副本应为 M5:M31，
    # 空值副本 M22:M31 被清空后只剩 M5:M21，这是正确行为，不应误判为失败。
    expected_range = "M5:M21" if variant == "blank" else "M5:M31"
    if item.get("source_range") != expected_range:
        problems.append("range %s != %s" % (item.get("source_range"), expected_range))
    if item.get("source_aggregate") != "mean":
        problems.append("聚合 %s != mean" % item.get("source_aggregate"))
    if item.get("source_expected_n") != 27:
        problems.append("expected_n %s != 27" % item.get("source_expected_n"))
    if variant in ("full", "plus20"):
        if item.get("source_n") != 27:
            problems.append("n %s != 27" % item.get("source_n"))
        if item.get("source_missing_cells"):
            problems.append("不应出现空单元格：%s" % item.get("source_missing_cells"))
        # 完整/改值副本的源表均值应与独立预检一致
        expected_mean = 65.037919 if variant == "full" else 85.037919
        if item.get("source_value") is None or abs(item["source_value"] - expected_mean) > 0.001:
            problems.append("源表均值 %s != 预期 %s" % (item.get("source_value"), expected_mean))
    else:
        if item.get("source_n") != 17:
            problems.append("空值副本 n %s != 17" % item.get("source_n"))
        if len(item.get("source_missing_cells") or []) != 10:
            problems.append("空值副本 missing_cells 数量 != 10")
        if "空单元格" not in (item.get("decision_reason") or ""):
            problems.append("空值副本决策理由未说明空单元格")
    rect = item.get("read_rect")
    if not rect or len(rect) != 4:
        problems.append("缺少目标柱 rect")
    else:
        cx, cy = (rect[0] + rect[2]) / 2.0, (rect[1] + rect[3]) / 2.0
        if not (roi_rect[0] <= cx <= roi_rect[2] and roi_rect[1] <= cy <= roi_rect[3]):
            problems.append("目标柱中心 (%s,%s) 不在声明 ROI %s 内" % (round(cx, 2), round(cy, 2), roi_rect))
    tick_values = item.get("read_tick_values") or []
    if sorted([float(t) for t in tick_values], reverse=True) != [100.0, 50.0, 0.0]:
        problems.append("数据刻度 %s 不是 100/50/0" % tick_values)
    if item.get("read_axis_residual") is None:
        problems.append("缺少刻度拟合残差")
    if not item.get("证据文件存在") or item.get("证据文件字节", 0) < 5000:
        problems.append("证据 PNG 缺失或过小")
    if item.get("映射模式") != "explicit":
        problems.append("映射模式 %s != explicit" % item.get("映射模式"))
    return problems


def save_zoom_evidence(pdf: Path, mapping: dict, roi_rect: list, item: dict,
                       dst: Path) -> str:
    """生成放大后的 ROI 证据图，便于人工肉眼确认柱子位置。"""
    page_no = int(mapping.get("page") or 1)
    doc = pymupdf.open(str(pdf))
    try:
        page = doc.load_page(page_no - 1)
        pad = 45
        clip = pymupdf.Rect(max(0, roi_rect[0] - pad), max(0, roi_rect[1] - pad),
                            min(page.rect.width, roi_rect[2] + pad),
                            min(page.rect.height, roi_rect[3] + pad))
        pix = page.get_pixmap(matrix=pymupdf.Matrix(4, 4), clip=clip, alpha=False)
    finally:
        doc.close()
    im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    draw = ImageDraw.Draw(im)
    s = 4.0

    def box(rect, color, text):
        b = [(rect[0] - clip.x0) * s, (rect[1] - clip.y0) * s,
             (rect[2] - clip.x0) * s, (rect[3] - clip.y0) * s]
        draw.rectangle(b, outline=color, width=5)
        draw.text((b[0] + 4, max(0, b[1] - 16)), text, fill=color)

    box(roi_rect, (220, 30, 30), "ROI: Figure 2C")
    if item.get("read_rect"):
        box(item["read_rect"], (30, 90, 220), "T60 CyA+ bar")
    dst.parent.mkdir(parents=True, exist_ok=True)
    im.save(dst)
    return str(dst)


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="基线第三次：Figure 2C T60 CyA+ 受控核验")
    ap.add_argument("--pdf", type=Path, default=DEFAULT_PDF)
    ap.add_argument("--source", type=Path, default=DEFAULT_SOURCE,
                    help="原始 XLSX（只读；脚本不会修改它）")
    ap.add_argument("--mapping", type=Path, default=DEFAULT_MAPPING)
    ap.add_argument("--experiment-dir", type=Path, default=SCRIPT_DIR)
    ap.add_argument("--run-id", default=None, help="不填则使用时间戳")
    ap.add_argument("--max-corrections", type=int, default=2,
                    help="映射有效修正次数上限（默认 2）")
    args = ap.parse_args(argv)

    pdf = args.pdf.resolve()
    source = args.source.resolve()
    mapping_path = args.mapping.resolve()
    exp_dir = args.experiment_dir.resolve()
    for p in (pdf, source, mapping_path):
        if not p.is_file():
            print("缺少输入文件：%s" % p, file=sys.stderr)
            return 2

    mapping = json.loads(mapping_path.read_text(encoding="utf-8"))
    if isinstance(mapping, list):
        mapping = mapping[0]
    roi_rect = roi_page_rect(mapping, pdf)

    src_hash_before = sha256(source)
    pdf_hash = sha256(pdf)
    declared = str(mapping.get("pdf_sha256") or "").lower()
    hash_ok = declared == pdf_hash
    print("== 预检 ==")
    print("PDF SHA256        : %s" % pdf_hash)
    print("映射声明 SHA256 一致: %s" % hash_ok)
    print("原始 XLSX SHA256  : %s" % src_hash_before)

    wb = openpyxl.load_workbook(source, read_only=True, data_only=True)
    ws = wb[SHEET]
    vals = numeric_values(ws, COLUMN, ROW_START, ROW_END)
    wb.close()
    if len(vals) != 27:
        print("源表 M5:M31 有效数字不是 27 个（实际 %d）" % len(vals), file=sys.stderr)
        return 2
    preflight = {
        "PDF_SHA256": pdf_hash,
        "映射声明PDF_SHA256一致": hash_ok,
        "原始工作簿": str(source),
        "原始工作簿SHA256_运行前": src_hash_before,
        "源表": SHEET,
        "范围": "M5:M31",
        "有效数字个数": len(vals),
        "均值": round(sum(v for _, v in vals) / len(vals), 6),
        "ROI归一化": mapping.get("roi"),
        "ROI页面坐标": roi_rect,
        "刻度": mapping.get("axis_tick_values"),
        "bar_index": mapping.get("bar_index"),
    }
    print("源表 %s!M5:M31: n=%d, 均值=%.6f" % (
        SHEET, preflight["有效数字个数"], preflight["均值"]))

    if not hash_ok:
        print("警告：映射声明的 PDF SHA256 与当前 PDF 不一致；显式映射仍会运行，但结果不可视为同一论文。",
              file=sys.stderr)

    # 运行目录：永不覆盖已有输出
    base_runs = exp_dir / "runs"
    base_runs.mkdir(parents=True, exist_ok=True)
    ts = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    run_id = args.run_id or ts
    run_dir = base_runs / run_id
    n = 2
    while run_dir.exists():
        run_dir = base_runs / ("%s-%d" % (run_id, n))
        n += 1
    run_dir.mkdir(parents=True)
    workbooks_dir = run_dir / "workbooks"
    audit_dir = run_dir / "audit"
    zoom_dir = run_dir / "evidence_zoom"
    workbooks_dir.mkdir()
    audit_dir.mkdir()
    zoom_dir.mkdir()
    print("运行目录: %s" % run_dir)

    corrections = []
    effective_mapping = mapping_path
    effective_bar_index = int(mapping.get("bar_index") or 0)

    def make_mapping_file(bar_index: int, dst: Path) -> Path:
        m = dict(mapping)
        m["bar_index"] = bar_index
        m["note"] = (str(m.get("note") or "") +
                     " [运行修正 bar_index=%d；仅限同一根右侧灰柱的重叠矩形]" % bar_index)
        dst.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
        return dst

    # 生成三份副本
    print("\n== 生成三份工作簿副本 ==")
    variants = {}
    for name in ("full", "plus20", "blank"):
        dst = workbooks_dir / ("%s.xlsx" % name)
        variants[name] = make_variant(source, dst, name)
        print("  %-22s n=%d->%d 均值=%s->%s" % (
            VARIANT_ZH[name], variants[name]["cells_before"],
            variants[name]["cells_after"], variants[name]["mean_before"],
            variants[name]["mean_after"]))

    # 用完整副本确定映射是否需要修正（最多两次）
    print("\n== 审计完整数据副本并核对映射 ==")
    results = {}
    proc = run_audit(pdf, workbooks_dir / "full.xlsx", effective_mapping,
                     audit_dir / "full")
    item = read_report(Path(proc["actual_out"]) if proc["actual_out"] else run_dir, proc)
    problems = check_item(item, "full", mapping, roi_rect)

    attempts = 0
    while problems and attempts < max(0, args.max_corrections):
        if attempts >= len(FALLBACK_BAR_INDICES):
            break
        candidate = FALLBACK_BAR_INDICES[attempts]
        if candidate == effective_bar_index:
            attempts += 1
            continue
        attempts += 1
        alt_path = run_dir / ("mapping_correction_%d.json" % attempts)
        make_mapping_file(candidate, alt_path)
        alt_proc = run_audit(pdf, workbooks_dir / "full.xlsx", alt_path,
                             audit_dir / ("full_correction_%d" % attempts))
        alt_item = read_report(run_dir, alt_proc)
        alt_problems = check_item(alt_item, "full", mapping, roi_rect)
        corrections.append({
            "第几次修正": attempts,
            "原bar_index": effective_bar_index,
            "新bar_index": candidate,
            "修正后问题": alt_problems,
            "修正后决策": alt_item.get("decision"),
            "映射文件": str(alt_path),
            "审计输出": alt_proc["actual_out"],
        })
        print("  修正 %d: bar_index=%d -> %s，问题=%s" % (
            attempts, effective_bar_index, candidate, alt_problems or "无"))
        if not alt_problems:
            effective_mapping = alt_path
            effective_bar_index = candidate
            proc, item, problems = alt_proc, alt_item, []
            break

    results["full"] = {
        "变体": VARIANT_ZH["full"],
        "预期决策": EXPECTED["full"],
        "核对问题": problems,
        "通过": not problems,
        "审计进程": proc,
        "报告摘要": item,
        "使用的映射文件": str(effective_mapping),
        "bar_index": effective_bar_index,
    }

    # 其余两个变体使用同一份（可能修正后的）映射
    for name in ("plus20", "blank"):
        print("\n== 审计 %s ==" % VARIANT_ZH[name])
        p = run_audit(pdf, workbooks_dir / ("%s.xlsx" % name), effective_mapping,
                      audit_dir / name)
        it = read_report(run_dir, p)
        probs = check_item(it, name, mapping, roi_rect)
        results[name] = {
            "变体": VARIANT_ZH[name],
            "预期决策": EXPECTED[name],
            "核对问题": probs,
            "通过": not probs,
            "审计进程": p,
            "报告摘要": it,
            "使用的映射文件": str(effective_mapping),
            "bar_index": effective_bar_index,
        }
        print("  决策=%s 预期=%s 问题=%s" % (it.get("decision"), EXPECTED[name], probs or "无"))

    # 放大证据图（便于人工确认 ROI 确实是 Figure 2C 的 T60 CyA+ 柱）
    for name in ("full", "plus20", "blank"):
        it = results[name]["报告摘要"]
        zoom = save_zoom_evidence(
            pdf, mapping, roi_rect, it,
            zoom_dir / ("%s_%s.png" % (name, it.get("decision") or "unknown")))
        results[name]["放大证据图"] = zoom

    src_hash_after = sha256(source)
    all_ok = all(v["通过"] for v in results.values()) and src_hash_after == src_hash_before
    if all_ok:
        conclusion = "PASS：三项结果与预期一致，原始工作簿哈希未变。"
    else:
        conclusion = "FAIL/blocked：至少一项未通过；不得视为通过，需人工复核。"

    summary = {
        "实验名称": "基线第三次——Figure 2C / T60 / CyA+ 人工显式映射受控核验",
        "运行编号": run_dir.name,
        "生成时间": dt.datetime.now().isoformat(timespec="seconds"),
        "运行目录": str(run_dir),
        "说明": "人工明确指定映射后的受控核验，不代表自动识别泛化能力。",
        "预检": preflight,
        "原始工作簿SHA256_运行后": src_hash_after,
        "原始工作簿未被修改": src_hash_after == src_hash_before,
        "映射修正次数": len(corrections),
        "映射修正记录": corrections,
        "工作簿副本": variants,
        "三项结果": results,
        "总体结论": conclusion,
        "machine": {
            "expected": EXPECTED,
            "observed": {k: results[k]["报告摘要"].get("decision") for k in EXPECTED},
            "passed": {k: results[k]["通过"] for k in EXPECTED},
            "overall_ok": all_ok,
        },
        "限制": [
            "本实验是人工显式指定映射后的受控核验，不评价自动映射的泛化能力。",
            "证据 PNG 由 ChartAudit 生成；脚本通过几何坐标、刻度、源表范围/均值/空值进行程序核对，"
            "当前运行模型无法直接观看图片，放大证据图供人工肉眼复核。",
            "若任一核对失败，结论写为 FAIL/blocked，不伪造通过。",
        ],
    }
    summary_path = run_dir / "baseline_summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n== 结果 ==")
    for name in ("full", "plus20", "blank"):
        it = results[name]["报告摘要"]
        print("  %-22s 图上=%s 源表=%s [%s] 决策=%s (预期 %s) %s" % (
            VARIANT_ZH[name], it.get("read_value"), it.get("source_value"),
            it.get("source_range"), it.get("decision"), EXPECTED[name],
            "OK" if results[name]["通过"] else "FAIL"))
    print("原始工作簿哈希: %s -> %s (%s)" % (
        src_hash_before[:12], src_hash_after[:12],
        "未变" if src_hash_before == src_hash_after else "已变！"))
    print("汇总: %s" % summary_path)
    print(conclusion)
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
