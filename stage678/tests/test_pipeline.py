"""任务 6/7/8 端到端测试。

可直接运行：
    python -m stage678.tests.test_pipeline
也可用 pytest 收集：
    pytest stage678/tests/test_pipeline.py -q
"""

from __future__ import annotations

import json
from pathlib import Path

from .. import chart_matcher, convert_format, excel_organizer, scoring
from .make_fixtures import FIXTURE_DIR, build_all


def _load(name):
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


def test_task6_wide_table():
    """宽表自动识别：6 条记录，空单元格标待复核，CSV 落盘。"""
    xlsx = FIXTURE_DIR / "figure1.xlsx"
    csv_path = FIXTURE_DIR / "figure1_standard.csv"
    result = excel_organizer.organize(xlsx, csv_path=csv_path)

    assert result["status"] == "ready"
    assert result["region_count"] == 1
    region = result["regions"][0]
    assert region["layout"] == "wide"
    assert region["unit"] == "%"
    assert len(result["records"]) == 6

    # 空单元格（T60 对照组）必须 pending，且值为 None
    pending = [r for r in result["records"]
               if r["status"] == excel_organizer.PENDING_REVIEW]
    assert len(pending) == 1
    assert pending[0]["category"] == "T60"
    assert pending[0]["value"] is None
    assert pending[0]["source_cell"] == "C3"

    # 溯源字段齐全
    first = result["records"][0]
    assert first["category"] == "T30"
    assert first["source_sheet"] == "Figure1"
    assert first["source_cell"] == "B2"
    assert csv_path.exists()


def test_task6_long_table():
    """长表自动识别：类别列重复、系列列低基数，4 条记录。"""
    xlsx = FIXTURE_DIR / "long_table.xlsx"
    result = excel_organizer.organize(
        xlsx, csv_path=FIXTURE_DIR / "long_standard.csv")
    assert result["status"] == "ready"
    region = result["regions"][0]
    assert region["layout"] == "long"
    assert region["category_col"] == "A"
    assert region["series_col"] == "B"
    assert region["value_col"] == "C"
    assert len(result["records"]) == 4
    first = result["records"][0]
    assert first["category"] == "T30"
    assert first["series"] == "实验组"
    assert first["value"] == 60


def test_task6_multi_region_choice():
    """多区域：先 need_user_choice，选定 r2 后 ready。"""
    xlsx = FIXTURE_DIR / "multi_region.xlsx"
    first = excel_organizer.inspect_workbook(xlsx)
    assert first["status"] == "need_user_choice"
    assert first["region_count"] == 2
    assert first["records"] == []

    chosen = excel_organizer.organize(xlsx, selected_region_id="r2",
                                      csv_path=FIXTURE_DIR / "multi_r2.csv")
    assert chosen["status"] == "ready"
    assert chosen["selected_region_id"] == "r2"
    assert len(chosen["records"]) == 2
    assert chosen["records"][0]["category"] == "B1"


def test_convert_format():
    """异形 bars JSON 转标准格式，字段别名与 N/A 正确处理。"""
    out = FIXTURE_DIR / "converted_reading.json"
    convert_format.convert(FIXTURE_DIR / "raw_hetero.json", out)
    reading = json.loads(out.read_text(encoding="utf-8"))

    assert reading["format"] == "chartaudit.chart_reading"
    assert len(reading["points"]) == 4
    assert reading["chart"]["unit"] == "%"
    na_point = reading["points"][-1]
    assert na_point["status"] == "unknown"
    assert na_point["value"] is None
    assert reading["points"][0]["category"] == "T30"


def test_convert_reverse():
    """标准格式反向转成通用 bars 形态。"""
    standard = _load("reading.json")
    bars = convert_format.to_bars(standard)
    assert len(bars["bars"]) == 6
    assert bars["bars"][0]["label"] == "T30"


def test_task7_matching():
    """单区域自动匹配成功。"""
    reading = _load("reading.json")
    organize = excel_organizer.inspect_workbook(FIXTURE_DIR / "figure1.xlsx")
    mapping = chart_matcher.match(reading, organize)
    assert mapping["status"] == "auto_selected"
    assert mapping["selected_region_id"] == "r1"
    assert len(mapping["point_keys"]) == 6


def test_task8_scoring():
    """评分数字与手工计算一致：3 正确 / 1 错误 / 2 待复核。"""
    reading = _load("reading.json")
    organize = excel_organizer.inspect_workbook(FIXTURE_DIR / "figure1.xlsx")
    mapping = chart_matcher.match(reading, organize)
    scored = scoring.score(reading, organize, mapping, rel_tol=0.05)

    s = scored["summary"]
    assert s["correct"] == 4
    assert s["incorrect"] == 1
    assert s["review"] == 1
    assert s["comparable_points"] == 5
    assert s["accuracy"] == 0.8
    assert s["accuracy_strict"] == 0.6667

    # 错误点定位到 T90 实验组
    bad = next(p for p in scored["point_results"]
               if p["result"] == scoring.INCORRECT)
    assert bad["category"] == "T90"
    assert bad["series"] == "实验组"

    # 唯一待复核点：T60 对照组图上读不清，且标准值空缺
    reviews = [p for p in scored["point_results"]
               if p["result"] == scoring.REVIEW]
    assert len(reviews) == 1
    assert reviews[0]["category"] == "T60"
    assert reviews[0]["series"] == "对照组"


def _run_all():
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    build_all()
    for t in tests:
        t()
        print("PASS %s" % t.__name__)
    print("\n全部 %d 个测试通过" % len(tests))


if __name__ == "__main__":
    _run_all()
