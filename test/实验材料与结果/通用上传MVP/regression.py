"""Run the generic upload MVP regression through the REAL Flask API.

Usage:
  python test/实验材料与结果/通用上传MVP/regression.py

Generates synthetic inputs, then calls POST /api/chart-upload/analyze and
/api/chart-upload/batch with Flask's test client. Reports matched consistency
and blind accuracy separately. No sample-ID or coordinate branches exist.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(BASE))
os.environ["CHARTAUDIT_DATA_DIR"] = tempfile.mkdtemp(prefix="chart-upload-regression-")

from make_inputs import OUT, chart, wide_xlsx, long_xlsx  # noqa: E402
from backend.app import create_app  # noqa: E402


def dataurl(path):
    return "data:application/octet-stream;base64," + base64.b64encode(path.read_bytes()).decode()


def main():
    chart(OUT / "case1_image.png", ["Alpha", "Beta", "Gamma"], [80, 60, 40], "Case1", 100)
    wide_xlsx(OUT / "case1_source.xlsx")
    wide_xlsx(OUT / "case1_two_series_source.xlsx", two_series=True)
    chart(OUT / "case2_image.png", ["Alpha", "Beta", "Gamma"], [80, 60, 40], "Case2", 100)
    long_xlsx(OUT / "case2_source.xlsx")
    long_xlsx(OUT / "case2_dup_source.xlsx", duplicates=True)

    app = create_app()
    app.testing = True
    client = app.test_client()

    print("== single analyze case1 ==")
    with open(OUT / "case1_image.png", "rb") as im, open(OUT / "case1_source.xlsx", "rb") as src:
        resp = client.post("/api/chart-upload/analyze", data={
            "image": (im, "case1.png"), "source": (src, "case1.xlsx")},
            content_type="multipart/form-data")
    body = resp.get_json()
    print("HTTP", resp.status_code, "metric", body.get("metric"))
    for r in body.get("bars", []):
        print(" ", r["index"], r["category"], r["series"], "read", r["chart_value"],
              "src", (r.get("source") or {}).get("value"), "status", r["status"], r["reason"])

    print("\n== batch (2 real inputs + 1 duplicate-candidate input) ==")
    batch = [
        {"label": "case1-wide", "image_dataurl": dataurl(OUT / "case1_image.png"),
         "source_dataurl": dataurl(OUT / "case1_source.xlsx"),
         "expected": [["Alpha", 80], ["Beta", 60], ["Gamma", 40]]},
        {"label": "case2-long-mean", "image_dataurl": dataurl(OUT / "case2_image.png"),
         "source_dataurl": dataurl(OUT / "case2_source.xlsx"),
         "expected": [["Alpha", 80], ["Beta", 60], ["Gamma", 40]]},
        {"label": "case2-duplicates", "image_dataurl": dataurl(OUT / "case2_image.png"),
         "source_dataurl": dataurl(OUT / "case2_dup_source.xlsx"),
         "expected": [["Alpha", 80], ["Beta", 60], ["Gamma", 40]]},
        {"label": "case1-two-series-review", "image_dataurl": dataurl(OUT / "case1_image.png"),
         "source_dataurl": dataurl(OUT / "case1_two_series_source.xlsx"),
         "expected": [["Alpha", 80], ["Beta", 60], ["Gamma", 40]]},
    ]
    resp = client.post("/api/chart-upload/batch", json=batch)
    out = resp.get_json()
    print("HTTP", resp.status_code)
    print("matched_consistency", out["matched_consistency"])
    print("blind_accuracy", out["blind_accuracy"])
    print("errors", out["errors"])
    for image in out["images"]:
        reasons = [r["reason"] for r in image.get("bars", []) if r["reason"]]
        print(" ", image["label"], "matched", image["metric"]["numerator"],
              "/", image["metric"]["denominator"], "blind", image.get("blind"),
              "review reasons", reasons[:2])
    return out


if __name__ == "__main__":
    main()
