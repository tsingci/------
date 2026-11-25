import pymupdf
import pytest

from backend.checks import run_audit
from backend.pdfdoc import load_document
from backend.samplegen import COLORS, _bar_chart
from backend.sources import Table


@pytest.mark.parametrize(
    ("chart_ticks", "expected_state"),
    [(["1000", "2000", "3000"], "fail"), (["1", "2", "3"], "pass")],
)
def test_horizontal_unit_reads_drawn_ticks_and_links_the_source(tmp_path, chart_ticks, expected_state):
    path = tmp_path / "time-axis.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        _bar_chart(page, 120, 300, 340, 190, [35, 60, 85], 0, 100, 20, "%",
                   chart_ticks, COLORS)
        page.insert_text((265, 330), "Time (s)", fontsize=9)
        page.insert_text((120, 365), "Fig. 1 Comparison across sampling times.", fontsize=10)
        doc.save(path)

    rows = [["Time (ms)", "Accuracy (%)"], [1000, 35], [2000, 60], [3000, 85]]
    findings, _, _ = run_audit(load_document(path), [Table("Figure 1", rows)])
    finding, = (item for item in findings if item.get("details", {}).get("axis") == "x")
    assert finding["status"] == expected_state
    assert finding["source"][0]["range"] == "A2:A4"
    assert finding["pdf"][0]["label"] == "横轴单位"
