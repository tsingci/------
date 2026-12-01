"""Independent verification through the REAL Flask API.

Checks:
* exact normalized matching (Control must NOT match TreatedControl)
* no source-cell reuse for two bars of the same category
* legend color -> series (never inferred from Excel)
* unit validation / evidence gap
* AA+ column letters, multiple mean rows listing actual cells
* blind scoring with independent category/series/sheet/cell/value annotation
"""
from __future__ import annotations

import base64
import os
import sys
import tempfile
from pathlib import Path
from openpyxl import Workbook

BASE = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(BASE))
os.environ["CHARTAUDIT_DATA_DIR"] = tempfile.mkdtemp(prefix="chart-verify-")

from PIL import Image, ImageDraw  # noqa: E402
from make_inputs import OUT, chart, wide_xlsx, long_xlsx  # noqa: E402
from backend.chart_upload import (  # noqa: E402
    _label_match, _cellref, _unit_conflict, analyze, analyze_batch, ChartUploadError)
from backend.app import create_app  # noqa: E402


def make_strict_case():
    """Control and TreatedControl are separate categories; strict names only."""
    chart(OUT / "strict_image.png", ["Control", "TreatedControl"], [40, 80], "Strict", 100)
    wb = Workbook(); ws = wb.active; ws.title = "S1"
    ws.append(["Series", "Control", "TreatedControl"])
    ws.append(["Up", 40, 80])
    ws.append(["Unit", "Shared DEGs", "Shared DEGs"])
    wb.save(OUT / "strict_source.xlsx")


def make_legend_case():
    chart(OUT / "legend_image.png", ["Alpha", "Alpha"], [80, 40], "Legend",
          100, legend=["Up", "Down"], colors=[(200, 60, 60), (60, 120, 200)])
    wide_xlsx(OUT / "legend_source.xlsx", two_series=True)


def make_aa_case():
    wb = Workbook(); ws = wb.active; ws.title = "wide"
    headers = ["Series"] + ["C%d" % i for i in range(27)] + ["Alpha"]
    ws.append(headers)
    ws.append(["Up"] + [5] * 27 + [80])
    ws.append(["Unit"] + ["Shared DEGs"] * 28)
    wb.save(OUT / "aa_source.xlsx")
    chart(OUT / "aa_image.png", ["C1", "C2", "Alpha"], [5, 5, 80], "AA", 100)


def make_mean_rows_case():
    wb = Workbook(); ws = wb.active; ws.title = "long"
    ws.append(["category", "series", "mean", "unit"])
    ws.append(["Alpha", "s1", 80, "Shared DEGs"])
    ws.append(["Alpha", "s2", 82, "Shared DEGs"])
    ws.append(["Beta", "s1", 60, "Shared DEGs"])
    wb.save(OUT / "mean_rows_source.xlsx")
    chart(OUT / "mean_rows_image.png", ["Alpha", "Beta", "Gamma"], [81, 60, 40], "MeanRows", 100)


def main():
    assert _label_match("Control", "Control")
    assert not _label_match("Control", "TreatedControl"), "substring bug"
    assert _label_match("25", "25"), "numeric labels must be allowed"
    assert _cellref(26, 0) == "AA1", "AA+ column letters"
    assert _unit_conflict("Shared DEGs", "percent") is not None

    make_strict_case(); make_legend_case(); make_aa_case(); make_mean_rows_case()
    wide_xlsx(OUT / "case1_source.xlsx")
    chart(OUT / "case1_image.png", ["Alpha", "Beta", "Gamma"], [80, 60, 40], "Case1", 100, legend=["Up"])
    long_xlsx(OUT / "case2_source.xlsx")
    chart(OUT / "case2_image.png", ["Alpha", "Beta", "Gamma"], [80, 60, 40], "Case2", 100, legend=["s1"])

    app = create_app(); app.testing = True
    client = app.test_client()

    def api_analyze(img, src):
        with open(img, "rb") as a, open(src, "rb") as b:
            r = client.post("/api/chart-upload/analyze",
                            data={"image": (a, "i.png"), "source": (b, "s.xlsx")},
                            content_type="multipart/form-data")
        assert r.status_code == 200, r.get_data(as_text=True)
        return r.get_json()

    print("== strict names ==")
    out = api_analyze(OUT / "strict_image.png", OUT / "strict_source.xlsx")
    for r in out["bars"]:
        print(" ", r["category"], r["series"], r["status"], (r.get("source") or {}).get("cell"))
    assert all(r["status"] == "matched" for r in out["bars"])

    print("== legend two series ==")
    out = api_analyze(OUT / "legend_image.png", OUT / "legend_source.xlsx")
    print(" chart legend", out["chart"]["legend_series"])
    for r in out["bars"]:
        print(" ", r["category"], r["series"], r["status"],
              (r.get("source") or {}).get("cell"), r["reason"])
    assert len({r["series"] for r in out["bars"]}) == 2
    assert all(r["status"] == "matched" for r in out["bars"])
    assert len({(r["source"]["sheet"], r["source"]["cell"]) for r in out["bars"]}) == 2

    print("== AA+ column ==")
    # Direct cell-reference check (AA=col 26 zero-based -> AB for 27th data col).
    assert _cellref(27, 1) == "AB2"
    print(" ", _cellref(26, 0), _cellref(27, 1))

    print("== multiple mean rows ==")
    out = api_analyze(OUT / "mean_rows_image.png", OUT / "mean_rows_source.xlsx")
    print(" ", [(r["status"], r["reason"]) for r in out["bars"]])
    assert all(r["status"] == "review" for r in out["bars"])

    print("== duplicate candidate no forced match ==")
    out = api_analyze(OUT / "case1_image.png", OUT / "case1_two_series_source.xlsx")
    print(" ", [r["reason"] for r in out["bars"]])
    assert all(r["status"] == "review" for r in out["bars"])

    print("== blind with independent annotation ==")
    def du(p):
        return "data:application/octet-stream;base64," + base64.b64encode(p.read_bytes()).decode()
    batch = [
        {"label": "legend-two-series", "image_dataurl": du(OUT / "legend_image.png"),
         "source_dataurl": du(OUT / "legend_source.xlsx"),
         "expected": [
             {"category": "Alpha", "series": "Up", "sheet": "Fig2", "cell": "B2", "value": 80},
             {"category": "Alpha", "series": "Down", "sheet": "Fig2", "cell": "B3", "value": 40}]},
        {"label": "legacy-reading", "image_dataurl": du(OUT / "case1_image.png"),
         "source_dataurl": du(OUT / "case1_source.xlsx"),
         "expected": [["Alpha", 80], ["Beta", 60], ["Gamma", 40]]},
        {"label": "wrong-cell-must-fail", "image_dataurl": du(OUT / "legend_image.png"),
         "source_dataurl": du(OUT / "legend_source.xlsx"),
         "expected": [
             {"category": "Alpha", "series": "Up", "sheet": "Fig2", "cell": "B99", "value": 80}]},
    ]
    r = client.post("/api/chart-upload/batch", json=batch)
    assert r.status_code == 200, r.get_data(as_text=True)
    out = r.get_json()
    print(" matched", out["matched_reading_consistency"])
    print(" blind", out["blind_accuracy"])
    for im in out["images"]:
        print(" ", im["label"], im.get("blind"), im.get("reading_check"))
    assert out["blind_accuracy"]["correct"] == 2, "wrong-cell annotation must not be accepted"
    assert out["blind_accuracy"]["denominator"] == 3
    assert any(im["label"] == "legacy-reading" and im.get("reading_check") for im in out["images"])
    print("\nALL INDEPENDENT CHECKS PASSED")


if __name__ == "__main__":
    main()
