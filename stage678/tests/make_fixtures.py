"""生成端到端测试所需的夹具文件（XLSX / 标准读数 JSON / 异形 JSON）。

运行：
    python -m stage678.tests.make_fixtures
所有文件写到 stage678/tests/fixtures/ 下。

主样例的预期结果（rel_tol=5%，可手工复核）：
    正确 4、错误 1、待复核 1、可比较 5
    准确率 = 4/5 = 0.8，严格口径 = 4/6 ≈ 0.6667
"""

from __future__ import annotations

import json
from pathlib import Path

from openpyxl import Workbook

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"


def _build_main_xlsx(path: Path) -> None:
    """宽表：类别列 + 实验组/对照组两个数值列，T60 对照组故意留空。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "Figure1"
    ws.append(["类别", "实验组 (%)", "对照组 (%)"])
    ws.append(["T30", 60.0, 50.0])
    ws.append(["T60", 80.0, None])      # 空单元格：模拟公式无缓存结果
    ws.append(["T90", 90.0, 55.0])
    wb.save(path)


def _build_multi_region_xlsx(path: Path) -> None:
    """一个工作表里放两个表，中间用空行+空列隔开，验证多候选流程。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "Mixed"
    # 区域 A：左上角
    ws.append(["类别", "实验组 (%)", "对照组 (%)"])
    ws.append(["A1", 10, 8])
    ws.append(["A2", 12, 9])
    # 空行
    ws.append([None, None, None, None])
    # 区域 B：偏移到第 6 列起（中间空两列）
    ws.cell(row=1, column=6, value="类别")
    ws.cell(row=1, column=7, value="测量值 (ms)")
    ws.cell(row=2, column=6, value="B1")
    ws.cell(row=2, column=7, value=100)
    ws.cell(row=3, column=6, value="B2")
    ws.cell(row=3, column=7, value=120)
    wb.save(path)


def _build_long_xlsx(path: Path) -> None:
    """长表：类别列值重复，系列列低基数反复出现。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "LongData"
    ws.append(["类别", "系列", "数值 (%)"])
    ws.append(["T30", "实验组", 60])
    ws.append(["T30", "对照组", 50])
    ws.append(["T60", "实验组", 80])
    ws.append(["T60", "对照组", 55])
    wb.save(path)


def _build_reading_json(path: Path) -> None:
    """标准图表读数：含正确点、错误点、读不清点。"""
    reading = {
        "format": "chartaudit.chart_reading",
        "version": 1,
        "chart": {"title": "图1 各组准确率", "chart_type": "bar",
                  "unit": "%", "axis_name": "准确率", "subfigure": "1A"},
        "points": [
            {"category": "T30", "series": "实验组", "value": 60.2,
             "status": "ok"},                                   # 正确
            {"category": "T30", "series": "对照组", "value": 50.0,
             "status": "ok"},                                   # 正确
            {"category": "T60", "series": "实验组", "value": 80.0,
             "status": "ok"},                                   # 正确
            {"category": "T60", "series": "对照组", "value": None,
             "status": "unknown"},                              # 读不清 -> 待复核
            {"category": "T90", "series": "实验组", "value": 99.0,
             "status": "ok"},                                   # 误差 9 > 4.5 -> 错误
            {"category": "T90", "series": "对照组", "value": 55.0,
             "status": "ok"},                                   # 标准值空缺 -> 待复核
        ],
    }
    path.write_text(json.dumps(reading, ensure_ascii=False, indent=2),
                    encoding="utf-8")


def _build_hetero_json(path: Path) -> None:
    """异形输入：bars 形态 + 别名 x/y/legend，验证转换脚本。"""
    raw = {
        "title": "图1 各组准确率",
        "unit": "%",
        "bars": [
            {"x": "T30", "legend": "实验组", "y": 60.2},
            {"x": "T30", "legend": "对照组", "y": 50.0},
            {"x": "T60", "legend": "实验组", "y": 80.0},
            {"x": "T60", "legend": "对照组", "y": "N/A"},
        ],
    }
    path.write_text(json.dumps(raw, ensure_ascii=False, indent=2),
                    encoding="utf-8")


def _build_alias_config(path: Path) -> None:
    """自定义别名表示例：把团队内部字段 qun/zu 接进来。"""
    config = {"category": ["qun"], "series": ["zu"], "value": ["shu"]}
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2),
                    encoding="utf-8")


def build_all() -> Path:
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    _build_main_xlsx(FIXTURE_DIR / "figure1.xlsx")
    _build_long_xlsx(FIXTURE_DIR / "long_table.xlsx")
    _build_multi_region_xlsx(FIXTURE_DIR / "multi_region.xlsx")
    _build_reading_json(FIXTURE_DIR / "reading.json")
    _build_hetero_json(FIXTURE_DIR / "raw_hetero.json")
    _build_alias_config(FIXTURE_DIR / "aliases.json")
    return FIXTURE_DIR


if __name__ == "__main__":
    out = build_all()
    print("夹具已生成 -> %s" % out)
    for p in sorted(out.iterdir()):
        print("  %s" % p.name)
