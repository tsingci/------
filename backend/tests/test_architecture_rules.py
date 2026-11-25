import pymupdf
import pytest

from backend.architecture_rules import compare_architecture
from backend.checks import run_audit
from backend.pdfdoc import load_document
from backend.samplegen import build_sample


@pytest.mark.parametrize(("opposite", "status"), [(False, "pass"), (True, "fail")])
def test_arrows_have_real_pdf_and_text_evidence(tmp_path, opposite, status):
    source = tmp_path / "architecture.pdf"
    build_sample(source, "architecture")
    if opposite:
        with pymupdf.open(source) as doc:
            page = doc[0]
            page.add_redact_annot((88, 241, 509, 273), fill=(1, 1, 1))
            page.apply_redactions()
            page.insert_text((90, 260), "Figure 6: Frontend calls Database.", fontsize=10)
            changed = tmp_path / "mismatch.pdf"
            doc.save(changed)
        source = changed

    doc = load_document(source)
    outcome = compare_architecture(doc, doc.figures[0])
    assert outcome["status"] == status
    assert any(ref["label"] == "正文原句" and ref["line"] > 0 for ref in outcome["pdf"])
    assert any("Frontend → Flask" in ref["label"] for ref in outcome["pdf"])
    findings, _, _ = run_audit(doc, [])
    structural = next(item for item in findings if item["kind"] == "structure")
    assert structural["status"] == status
    assert structural["pdf"] == outcome["pdf"]
