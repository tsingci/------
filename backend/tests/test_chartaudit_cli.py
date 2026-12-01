"""Regression tests for the local ChartAudit CLI (phase 1 + phase 2).

These tests never touch user files under ``outputs/`` or ``论文/``: every
generated artifact goes into pytest's ``tmp_path``.  The eLife acceptance cases
are skipped when the local published PDF/workbook are not present.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))

from chartaudit import bench, demos, engine, report, synth, synth_eval  # noqa: E402
from backend import config, rasterread, samplegen  # noqa: E402

ELIFE_PDF = BASE / "论文" / "Rudgalvyte-et-al-eLife-103497.pdf"
ELIFE_XLSX = BASE / "论文" / "elife-103497-fig2-data1.xlsx"


def _cli(*args):
    return subprocess.run([sys.executable, "-m", "chartaudit", *map(str, args)],
                          cwd=str(BASE), capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


# --------------------------------------------------------------------------- #
# entry point / packaging
# --------------------------------------------------------------------------- #

def test_python_module_entry_and_help():
    result = _cli("--help")
    assert result.returncode == 0
    for command in ("audit", "bench", "synth", "inventory", "demo", "controlled"):
        assert command in result.stdout


def test_pyproject_declares_console_script():
    text = (BASE / "pyproject.toml").read_text(encoding="utf-8")
    assert "[project.scripts]" in text
    assert "chartaudit = \"chartaudit.cli:main\"" in text
    assert "python -m chartaudit" not in text  # documented in README instead


def test_readme_documents_module_entry():
    text = (BASE / "README.md").read_text(encoding="utf-8")
    assert "python -m chartaudit" in text or "chartaudit audit" in text


# --------------------------------------------------------------------------- #
# target / mapping parsing
# --------------------------------------------------------------------------- #

def test_parse_target_forms():
    assert engine.parse_target("Figure 2B") == {
        "figure": "2", "subpanel": "B", "raw": "Figure 2B"}
    assert engine.parse_target("图2B")["subpanel"] == "B"
    assert engine.parse_target("Figure 2")["subpanel"] is None
    assert engine.parse_target(None) is None


def test_explicit_mapping_keeps_reviewable_keys():
    spec = engine.load_mapping_specs(json.dumps([{
        "sheet": "Figure 2a", "column": "P", "rows": [4, 109],
        "aggregate": "mean", "unit": "%", "source_sha256": "abc",
        "note": "auditable", "roi": [0.1, 0.2, 0.3, 0.4],
        "axis_tick_values": [100, 50, 0]}]), explicit=True)[0]
    assert spec["aggregate"] == "mean"
    assert spec["source_sha256"] == "abc"
    assert spec["note"] == "auditable"
    assert spec["_explicit"] is True


def test_hash_gate_rejects_different_pdf():
    profiles = engine._hash_gated_profiles("0" * 64, None)
    assert profiles == []
    real = hashlib.sha256(ELIFE_PDF.read_bytes()).hexdigest() if ELIFE_PDF.is_file() else None
    if real:
        assert engine._hash_gated_profiles(real, None)


# --------------------------------------------------------------------------- #
# report schema / outputs
# --------------------------------------------------------------------------- #

def test_report_contains_all_required_fields(tmp_path):
    pdf = tmp_path / "paper.pdf"
    samplegen.build_sample(str(pdf), kind="pass")
    out = tmp_path / "out"
    result = engine.audit(str(pdf), None, out_dir=out, emit_images=False)
    written = report.write_report(result, out, pdf_path=str(pdf), emit_images=False)
    data = json.loads((written / "report.json").read_text(encoding="utf-8"))
    assert data["format"] == "chartaudit.cli.report"
    item = data["items"][0]
    for key in ("decision", "decision_reason", "read_uncertainty",
                "figure_subpanel", "unit", "source", "evidence_anchors",
                "mapping", "ambiguous", "ambiguity_reasons"):
        assert key in item
    assert (written / "report.csv").is_file()
    assert (written / "summary.json").is_file()


def test_no_source_table_stays_review(tmp_path):
    pdf = tmp_path / "paper.pdf"
    samplegen.build_sample(str(pdf), kind="pass")
    result = engine.audit(str(pdf), None, out_dir=tmp_path / "out", emit_images=False)
    assert result["items"]
    assert all(i["decision"] == "review" for i in result["items"])


def test_new_pdf_never_inherits_elife_profile(tmp_path):
    if not ELIFE_XLSX.is_file():
        pytest.skip("published workbook not present")
    pdf = tmp_path / "other.pdf"
    samplegen.build_sample(str(pdf), kind="pass")
    result = engine.audit(str(pdf), str(ELIFE_XLSX), out_dir=tmp_path / "out",
                          emit_images=False)
    for item in result["items"]:
        assert item["mapping"]["mode"] != "profile_hash_exact"


# --------------------------------------------------------------------------- #
# eLife phase-1 acceptance cases
# --------------------------------------------------------------------------- #

@pytest.mark.skipif(not (ELIFE_PDF.is_file() and ELIFE_XLSX.is_file()),
                    reason="eLife published files not present locally")
def test_elife_pass_difference_review(tmp_path):
    result = demos.run(tmp_path / "cases")
    assert result["ok"] is True
    assert result["results"]["pass"]["items"][0]["decision"] == "consistent"
    assert result["results"]["difference"]["items"][0]["decision"] == "difference"
    assert result["results"]["review"]["items"][0]["decision"] == "review"
    # the report must be traceable to Figure 2a!P4:P109 and 106 observations
    report_data = json.loads((tmp_path / "cases" / "audit-pass" / "report.json")
                             .read_text(encoding="utf-8"))
    item = report_data["items"][0]
    assert item["source"]["sheet"] == "Figure 2a"
    assert item["source"]["range"] == "P4:P109"
    assert item["source"]["n"] == 106
    assert item["unit"]["chart"] == "%"


@pytest.mark.skipif(not (ELIFE_PDF.is_file() and ELIFE_XLSX.is_file()),
                    reason="eLife published files not present locally")
def test_cli_audit_with_target_and_boxed_image(tmp_path):
    out = tmp_path / "cli-out"
    result = _cli("audit", ELIFE_PDF, ELIFE_XLSX, "--out", out,
                  "--target", "Figure 2B")
    assert result.returncode == 0, result.stderr
    data = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert data["items"][0]["decision"] == "consistent"
    assert data["items"][0]["evidence_image"].startswith("evidence/")
    assert (out / data["items"][0]["evidence_image"]).is_file()


# --------------------------------------------------------------------------- #
# inventory / bench isolation
# --------------------------------------------------------------------------- #

def test_inventory_counts_and_gold_isolation(tmp_path):
    inv = bench.build_inventory(None, None, tmp_path)
    assert inv["total"] == 1119
    assert inv["have_image"] == 840
    assert inv["have_source"] == 840
    assert inv["have_both"] == 840
    assert inv["xlsx_available"] == 779
    assert inv["paired_bar"] == 293
    assert inv["simple_paired"] == 166
    public = (tmp_path / "manifest.json").read_text(encoding="utf-8")
    assert '"value"' not in public or '"gold_value"' not in public
    gold = json.loads((tmp_path / "gold.json").read_text(encoding="utf-8"))
    assert any(g.get("value") is not None for g in gold.values())
    # no gold field leaked into the public rows
    for row in json.loads(public):
        assert "_gold" not in row and "recipe" not in row


def test_split_is_by_merged_paper_group(tmp_path):
    inv = bench.build_inventory(None, None, tmp_path)
    rows = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    groups = {}
    for row in rows:
        groups.setdefault(row["group"], set()).add(row["split"])
    assert all(len(v) == 1 for v in groups.values())
    assert len({r["split"] for r in rows}) == 2


def test_bench_resume_and_error_exports(tmp_path):
    result = bench.run(type("Args", (), {
        "out": str(tmp_path / "bench"), "split": "dev", "limit": 3,
        "force": False, "dataset": None, "data_root": None,
        "no_ocr": True})())
    metrics = result["metrics"]
    assert metrics["run"]["processed"] == 3
    for name in ("metrics.json", "scored.json", "error_cases.json",
                 "bench_summary.json", "gold.json"):
        assert (tmp_path / "bench" / name).is_file()
    # resuming must not re-run the same samples
    again = bench.run(type("Args", (), {
        "out": str(tmp_path / "bench"), "split": "dev", "limit": 3,
        "force": False, "dataset": None, "data_root": None,
        "no_ocr": True})())
    assert again["metrics"]["run"]["skipped_resumed"] == 3
    assert again["metrics"]["run"]["processed"] == 0
    # raw and end-to-end are separate scorecards
    assert "raw_chart_digitization" in metrics
    assert "end_to_end_mapping_verification" in metrics


# --------------------------------------------------------------------------- #
# synthetic generator / raster reader / controlled variants
# --------------------------------------------------------------------------- #

def test_synth_generates_reproducible_annotated_pairs(tmp_path):
    a = synth.generate(tmp_path / "a", count=4, seed=99)
    b = synth.generate(tmp_path / "b", count=4, seed=99)
    ea = json.loads(Path(a["manifest"]).read_text(encoding="utf-8"))["entries"]
    eb = json.loads(Path(b["manifest"]).read_text(encoding="utf-8"))["entries"]
    assert [e["truth"] for e in ea] == [e["truth"] for e in eb]
    for e in ea:
        assert Path(e["pdf"]).is_file() and Path(e["xlsx"]).is_file()
        assert e["bar_rects"] and e["tick_values"]
        assert e["transform"]["aggregate"] in ("direct", "mean")


def test_synth_eval_is_answer_isolated_and_scored(tmp_path):
    synth.generate(tmp_path / "s", count=5, seed=123)
    result = synth_eval.run(tmp_path / "s" / "manifest.json",
                            out=tmp_path / "eval")
    assert result["total"] == 5
    assert result["coverage"]["value"] == 1.0
    assert result["within_±2"]["value"] >= 0.8
    assert (tmp_path / "eval" / "synth_metrics.json").is_file()


def test_raster_only_reader_on_flattened_synthetic(tmp_path):
    synth.generate(tmp_path / "s", count=1, seed=5)
    e = json.loads((tmp_path / "s" / "manifest.json").read_text(
        encoding="utf-8"))["entries"][0]
    out = rasterread.read_pdf_page(e["pdf"], 1, roi=e["roi_page"],
                                   tick_values=e["tick_values"],
                                   use_ocr=False, zoom=4.0)
    assert out["ok"] is True
    assert out["method"] == "raster-only"
    assert abs(out["bars"][0]["value"] - e["truth"]) <= 2.0


def test_flattened_pdf_uses_raster_only_strategy(tmp_path):
    """A pure-bitmap PDF has no vector strokes; the CLI must not crash or
    silently reuse a paper-specific profile (hash no longer matches)."""
    if not (ELIFE_PDF.is_file() and ELIFE_XLSX.is_file()):
        pytest.skip("eLife published files not present locally")
    import pymupdf
    flat = tmp_path / "flattened.pdf"
    src = pymupdf.open(str(ELIFE_PDF))
    try:
        page = src.load_page(5)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(2.0, 2.0), alpha=False)
        out = pymupdf.open()
        try:
            np_ = out.new_page(width=page.rect.width, height=page.rect.height)
            np_.insert_image(np_.rect, stream=pix.tobytes("png"))
            out.save(str(flat), garbage=3, deflate=True)
        finally:
            out.close()
    finally:
        src.close()
    mapping = tmp_path / "mapping.json"
    mapping.write_text(json.dumps([{
        "figure_number": "1", "page": 1, "caption_sub": "B",
        "roi": [0.2794, 0.2753, 0.4248, 0.4444],
        "axis_tick_values": [100, 50, 0], "bar_index": 1,
        "sheet": "Figure 2a", "column": "P", "rows": [4, 109],
        "aggregate": "mean", "unit": "%"}]), encoding="utf-8")
    out_dir = tmp_path / "audit"
    result = _cli("audit", flat, ELIFE_XLSX, "--out", out_dir,
                  "--mapping", mapping, "--target", "Figure 1B")
    assert result.returncode == 0, result.stderr
    data = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert data["mapping_mode"] == "explicit"
    item = data["items"][0]
    assert item["mapping"]["mode"] == "explicit"
    assert item["source"]["sheet"] == "Figure 2a"
    assert item["read_uncertainty"]["method"] == "raster-only"


def test_controlled_variant_detects_difference(tmp_path):
    from chartaudit import variants
    synth.generate(tmp_path / "s", count=4, seed=77)
    result = variants.run(tmp_path / "c", manifest=tmp_path / "s" / "manifest.json",
                          seed=1)
    assert result["total_variants"] == 4
    assert result["difference_precision"]["value"] == 1.0
    assert result["difference_recall"]["value"] == 1.0


def test_relative_error_bands_and_zero_absolute():
    # ±2% / ±5% are relative bands; near-zero values use absolute thresholds.
    assert bench._error_bands(81.0, 80.0)[0] is True
    assert bench._error_bands(85.0, 80.0)[0] is False
    assert bench._error_bands(85.0, 80.0)[1] is False   # 6.25% > 5%
    assert bench._error_bands(84.0, 80.0)[1] is True    # 5% boundary
    assert bench._error_bands(0.01, 0.0)[0] is True     # near-zero absolute


def test_hardcases_document_every_unpaired_row(tmp_path):
    from chartaudit import hardcases
    inv = bench.build_inventory(None, None, tmp_path / "inv")
    result = hardcases.build(tmp_path / "inv", None, tmp_path / "hard")
    assert result["total_manifest"] == 1119
    assert result["hard_cases_documented"] == 1119 - inv["paired_bar"]
    rows = json.loads((tmp_path / "hard" / "hardcases.json").read_text(encoding="utf-8"))
    assert all(r["evidence_gaps"] for r in rows)


def test_pdfbench_builds_30_real_pairs(tmp_path):
    from chartaudit import pdfbench
    inv = bench.build_inventory(None, None, tmp_path / "inv")
    records = pdfbench.build_pairs(tmp_path / "inv", tmp_path / "pairs", count=30)
    assert len(records) == 30
    groups = {r["paper_group"] for r in records}
    assert len(groups) >= 10
    for rec in records:
        assert Path(rec["pdf"]).is_file()
        assert Path(rec["source"]).is_file()


def test_regressions_all_pass(tmp_path):
    from chartaudit import regressions
    result = regressions.run(tmp_path / "reg")
    assert result["total"] == 10
    assert result["ok"] is True, result["cases"]


def test_lightweight_model_train_evaluate_and_gain_decision(tmp_path):
    """方案 §5③: a lightweight model is trained, its gain is measured, and it
    is enabled only when the measured dev gain is strictly positive."""
    from chartaudit import lightmodel
    synth.generate(tmp_path / "s", count=6, seed=5150)
    manifest = tmp_path / "s" / "manifest.json"
    model = lightmodel.train(manifest, out=tmp_path / "model.json")
    assert model["train_samples"] >= 4
    assert len(model["weights"]) == lightmodel.FEATURES
    dev = lightmodel.evaluate(model, manifest, split="synthetic_dev")
    assert dev["samples"] >= 4
    assert dev["raw_within_2"] is not None
    assert dev["corrected_mae"] is not None
    report = lightmodel.run(tmp_path / "run", manifest)
    assert report["enabled"] == (report["synthetic_dev"]["gain_mae"] > 0)


def test_panel_roi_helper_is_general_and_conservative():
    """A panel letter must be unique; a missing/duplicate letter -> no ROI."""
    import numpy as np
    from chartaudit import bench
    arr = np.zeros((100, 200, 3), dtype=np.uint8)
    box_b = [[10, 5], [18, 5], [18, 14], [10, 14]]
    results = [(box_b, "B", 0.95)]
    roi = bench._panel_ocr_roi(arr, {"panel": "B"}, results)
    assert roi is not None and roi[0] >= 0
    assert bench._panel_ocr_roi(arr, {"panel": "C"}, results) is None
    dup = results + [([[50, 5], [58, 5], [58, 14], [50, 14]], "B", 0.9)]
    assert bench._panel_ocr_roi(arr, {"panel": "B"}, dup) is None
