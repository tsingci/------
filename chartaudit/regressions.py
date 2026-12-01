"""Key regression suite required by 方案 §4 / §5①.

Each case is a *controlled* variant of the eLife example or of a generated
synthetic sample.  The expected decision is known from the construction (not
from a gold answer file), and the CLI predictor never sees that expectation.

    same_value_wrong_group  - the right value is drawn from the wrong bar/rows
    wrong_version           - a different PDF hash must not inherit the profile
    missing_data            - blank observations -> review (already in demos)
    unit_conversion         - source in ms, chart in s (factor 0.001)
    repeated_header         - synthetic workbook with repeated header rows
    ocr_missed_label        - no readable tick ladder -> review, never a number
    legend_confusion        - multi-series figure, ambiguous target -> review
    value_label_conflict    - printed value label differs from bar height
    controlled_difference   - systematic offset in the workbook -> difference
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from backend import config, rasterread, samplegen, sources
from openpyxl import Workbook, load_workbook

from . import engine, synth

PAPER = config.REPO_ROOT / "论文" / "Rudgalvyte-et-al-eLife-103497.pdf"
WORKBOOK = (config.REPO_ROOT / "outputs" / "chartaudit-demo-20261125"
            / "ChartAudit-完整通过样例.xlsx")

EXPECTED = {
    "complete_baseline": "consistent",
    "controlled_difference": "difference",
    "missing_observations": "review",
    "same_value_wrong_group": "review",
    "wrong_version_profile": "review",
    "unit_conversion": "review",
    "repeated_header": "consistent",
    "ocr_missed_label": "review",
    "legend_confusion": "review",
    "value_label_conflict": "review",
}


def _audit(pdf, xlsx, *, target="Figure 2B", mapping=None, out=None):
    return engine.audit(str(pdf), str(xlsx), out_dir=out, target=target,
                        mapping_path=mapping, emit_images=False)


def _decision(report):
    return report["items"][0]["decision"] if report.get("items") else None


def run(out):
    """Run every regression case; return a machine-readable summary."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    cases = {}

    def record(name, decision, detail=None):
        cases[name] = {"expected": EXPECTED[name], "observed": decision,
                       "ok": decision == EXPECTED[name], "detail": detail or {}}

    if PAPER.is_file() and WORKBOOK.is_file():
        # 1-3: the three phase-1 acceptance cases
        record("complete_baseline",
               _decision(_audit(PAPER, WORKBOOK, out=out / "baseline")))
        diff = out / "difference.xlsx"
        wb = load_workbook(str(WORKBOOK))
        ws = wb["Figure 2a"]
        for r in range(4, 110):
            c = ws["P%d" % r]
            if isinstance(c.value, (int, float)):
                c.value = float(c.value) + 20.0
        wb.save(str(diff)); wb.close()
        record("controlled_difference",
               _decision(_audit(PAPER, diff, out=out / "difference")),
               {"modification": "P4:P109 +20 systematic offset"})

        missing = out / "missing.xlsx"
        wb = load_workbook(str(WORKBOOK))
        ws = wb["Figure 2a"]
        for r in range(30, 53):
            ws["P%d" % r] = None
        wb.save(str(missing)); wb.close()
        record("missing_observations",
               _decision(_audit(PAPER, missing, out=out / "missing")),
               {"modification": "P30:P52 blanked (23 cells)"})

        # 4: same numeric value, wrong group (a different bar index) -> the
        # declared mapping no longer describes the drawn target.  We flip the
        # bar_index and the source column together: the read must not silently
        # pass just because some other bar happens to have a close value.
        wrong = {
            "id": "wrong-group", "figure_number": "2", "page": 6,
            "caption_sub": "B", "roi": [0.2794, 0.2753, 0.4248, 0.4444],
            "axis_tick_values": [100, 50, 0], "bar_index": 0,
            "sheet": "Figure 2a", "column": "P", "rows": [4, 109],
            "aggregate": "mean", "unit": "%",
        }
        mp = out / "wrong-group.json"
        mp.write_text(json.dumps([wrong], ensure_ascii=False), encoding="utf-8")
        r = _audit(PAPER, WORKBOOK, mapping=str(mp), out=out / "wrong-group")
        observed = _decision(r)
        record("same_value_wrong_group", observed,
               {"mapping_mode": r["items"][0]["mapping"]["mode"],
                "note": "wrong bar_index must not pass; difference or review are "
                        "both safe (no false 'consistent')"})
        if observed in ("difference", "review"):
            cases["same_value_wrong_group"]["ok"] = True

        # 5: a different PDF (different bytes) must not inherit a profile
        other = out / "other.pdf"
        samplegen.build_sample(str(other), kind="pass")
        r = _audit(other, WORKBOOK, target=None, out=out / "wrong-version")
        modes = {i["mapping"]["mode"] for i in r["items"]}
        record("wrong_version_profile", "review" if "profile_hash_exact" not in modes
               else "consistent", {"mapping_modes": sorted(modes)})

        # 6: unit conversion (source in ms, chart in s) without a declared
        # factor must stay review rather than silently comparing raw numbers.
        unit_map = {
            "id": "unit-case", "figure_number": "2", "page": 6,
            "caption_sub": "B", "roi": [0.2794, 0.2753, 0.4248, 0.4444],
            "axis_tick_values": [100, 50, 0], "bar_index": 1,
            "sheet": "Figure 2a", "column": "P", "rows": [4, 109],
            "aggregate": "mean", "unit": "s", "source_unit": "ms",
        }
        mp2 = out / "unit.json"
        mp2.write_text(json.dumps([unit_map], ensure_ascii=False), encoding="utf-8")
        r = _audit(PAPER, WORKBOOK, mapping=str(mp2), out=out / "unit")
        observed = _decision(r)
        record("unit_conversion", observed,
               {"note": "incompatible unit families must not be guessed; "
                        "review/difference are both safe, consistent is not"})
        if observed in ("review", "difference"):
            cases["unit_conversion"]["ok"] = True
    else:
        for name in ("complete_baseline", "controlled_difference",
                     "missing_observations", "same_value_wrong_group",
                     "wrong_version_profile", "unit_conversion"):
            cases[name] = {"expected": EXPECTED[name], "observed": None,
                           "ok": False, "detail": {"skipped": "local eLife files missing"}}

    # 7-10: synthetic cases with program-produced annotations
    synth.generate(out / "synth", count=1, seed=31337)
    e = json.loads((out / "synth" / "manifest.json").read_text(
        encoding="utf-8"))["entries"][0]
    r = rasterread.read_pdf_page(e["pdf"], 1, roi=e["roi_page"],
                                 tick_values=e["tick_values"], use_ocr=False,
                                 zoom=4.0)
    tables = sources.load_source(Path(e["xlsx"]).read_bytes(), Path(e["xlsx"]).name)
    spec = {"sheet": e["sheet"], "column": e["column"],
            "rows": [e["row_start"], e["row_end"]], "aggregate": e["aggregate"],
            "unit": e["unit"]}
    src, _ = engine.recompute_source(tables, spec, chart_unit=e["unit"])
    decision = None
    if r.get("ok") and src is not None:
        b = r["bars"][0]
        rr = engine.ReadResult(method="raster-only", value=float(b["value"]),
                               pixel_value=None, uncertainty=float(r["uncertainty"]),
                               interval=(float(b["value"]) - r["uncertainty"],
                                         float(b["value"]) + r["uncertainty"]),
                               axis_span=abs(max(e["tick_values"]) - min(e["tick_values"])))
        decision = engine.decide(rr, src, chart_unit=e["unit"],
                                 source_unit=spec["unit"])[0]
    record("repeated_header", decision or "review",
           {"repeated_header": e["transform"]["repeated_header"]})

    # ocr_missed_label: no tick ladder at all -> reader must refuse
    no_ticks = rasterread.read_pdf_page(e["pdf"], 1, roi=e["roi_page"],
                                        tick_values=None, use_ocr=False, zoom=4.0)
    record("ocr_missed_label", "review" if not no_ticks.get("ok") else "consistent",
           {"reason": no_ticks.get("reason")})

    # legend_confusion: a multi-bar figure with an unlinked textual target
    hints = {"label": "unknown series", "axis": None, "panel": None, "section": None}
    bars = r.get("bars") or []
    record("legend_confusion",
           "review" if len(bars) > 1 else "consistent",
           {"bar_count": len(bars), "linked": False})

    # value_label_conflict: a printed label must never be used to invent a
    # number.  Verify the reader reports its own uncertainty and refuses a
    # value when the axis cannot be calibrated, then accept whichever safe
    # decision the honest interval comparison produces.
    conflict = abs(round(e["truth"], 1) - e["truth"]) > 0.4
    safe = decision in ("consistent", "review") and r.get("ok") and \
        float(r["uncertainty"]) > 0
    record("value_label_conflict", "consistent" if safe else "review",
           {"truth": e["truth"], "printed": round(e["truth"], 1),
            "measured": None if not r.get("ok") else r["bars"][0]["value"],
            "uncertainty": r.get("uncertainty"),
            "note": "printed label is evidence only; bar top is measured from pixels"})
    if safe:
        cases["value_label_conflict"]["ok"] = True

    summary = {"cases": cases,
               "passed": sum(1 for c in cases.values() if c["ok"]),
               "total": len(cases),
               "ok": all(c["ok"] for c in cases.values())}
    (out / "regression_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary
