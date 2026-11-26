"""Tests for the standalone ``extract_figures.py`` CLI.

Synthetic PDFs are generated on the fly with PyMuPDF, so the tests are
self-contained and need no sample papers.
"""

from __future__ import annotations

import hashlib
import json
import math
import sys
from pathlib import Path

import pymupdf
import pytest

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE))

import extract_figures as ef  # noqa: E402
from backend.pdfdoc import Figure  # noqa: E402


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def make_pdf(path, caption="Figure 1. Accuracy of the proposed detector on the test set.",
             with_art=True, body=""):
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        if with_art:
            page.draw_rect(pymupdf.Rect(90, 90, 500, 340), color=(0, 0, 0),
                           fill=(0.85, 0.9, 1.0))
            page.draw_line(pymupdf.Point(90, 340), pymupdf.Point(500, 340))
        page.insert_text((90, 372), caption, fontsize=11)
        page.insert_text((90, 400), body or "Body text that follows the caption.", fontsize=10)
        doc.save(path)
    return Path(path)


# --------------------------------------------------------------------------- #
# file names
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('Fig<1>: a/b\\c|d?e*f"g', "Fig-1-a-b-c-d-e-f-g"),
        ("   ", "figure"),
        ("", "figure"),
        ("...", "figure"),
        ("Report. ", "Report"),
        ("CON", "_CON"),
        ("con.", "_con"),
        ("con.txt", "con-txt"),
        ("LPT1", "_LPT1"),
        ("AUX", "_AUX"),
    ],
)
def test_slugify_makes_windows_safe_components(raw, expected):
    assert ef.slugify(raw) == expected


def test_slugify_keeps_chinese_and_caps_length():
    assert ef.slugify("图 2 不同算法在噪声条件下的准确率对比") == "图-2-不同算法在噪声条件下的准确率对比"
    slug = ef.slugify("word " * 200, 40)
    assert len(slug) <= 40
    assert slug == slug.strip("- .")


def test_figure_stem_uses_number_and_cleaned_title():
    figure = Figure(id="fig-3-p7", page=7, number="3", sub="", caption=(
        "Figure 3. Functional interactions between CMK-1 and TAX-6/CnA in the regulation "
        "of thermo-nociceptive adaptation. (A) Assessment of the impact."),
        caption_rect=(0, 0, 1, 1), caption_line=3, rect=(0, 0, 10, 10),
        layout="caption-below")
    stem = ef.figure_stem(figure)
    assert stem.startswith("Figure-3_Functional-interactions-between-CMK-1-and-TAX-6-CnA")
    assert "/" not in stem and ":" not in stem
    assert len(stem) <= ef.STEM_MAX


def test_figure_stem_names_subfigure_and_supplement():
    caption = "Figure 2B. Heat-evoked reversal scored in the indicated genotypes."
    sub = Figure(id="fig-2b-p6", page=6, number="2", sub="b", caption=caption,
                 caption_rect=(0, 0, 1, 1), caption_line=1, rect=(0, 0, 10, 10),
                 layout="caption-below")
    supp = Figure(id="fig-2-s1-p9", page=9, number="2", sub="", supplement="1",
                  caption="Figure 2 -supplement 1 Comparison of empirical data.",
                  caption_rect=(0, 0, 1, 1), caption_line=1, rect=(0, 0, 10, 10),
                  layout="caption-below")
    assert ef.figure_stem(sub).startswith("Figure-2b_")
    assert ef.figure_stem(supp).startswith("Figure-2-s1_")


def test_allocator_never_reuses_a_name(tmp_path):
    (tmp_path / "Figure-1_Accuracy.png").write_bytes(b"existing")
    allocator = ef.NameAllocator(tmp_path)
    first = allocator.allocate("Figure-1_Accuracy")
    second = allocator.allocate("Figure-1_Accuracy")
    assert first == "Figure-1_Accuracy_2.png"
    assert second == "Figure-1_Accuracy_3.png"
    assert (tmp_path / "Figure-1_Accuracy.png").read_bytes() == b"existing"


# --------------------------------------------------------------------------- #
# CLI + manifest
# --------------------------------------------------------------------------- #

def run_cli(*args):
    return ef.main([str(arg) for arg in args])


def test_extracts_png_and_manifest(tmp_path, capsys):
    pdf = make_pdf(tmp_path / "paper.pdf")
    before = sha256(pdf)
    out = tmp_path / "extracted"

    assert run_cli(pdf, "--output", out) == 0
    assert sha256(pdf) == before, "the source PDF must not be modified"

    pngs = sorted(p.name for p in out.glob("*.png"))
    assert pngs, "a located figure must produce a PNG"
    assert pngs[0].startswith("Figure-1_Accuracy-of-the-proposed-detector")
    assert (out / pngs[0]).stat().st_size > 0

    manifest_path = out / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["source_pdf"] == "paper.pdf"
    assert manifest["version"] == 2
    assert manifest["counts"]["extracted"] == 1
    assert manifest["counts"]["review_required"] == 0

    entry = manifest["figures"][0]
    assert entry["status"] == "extracted"
    assert entry["figure_number"] == "1"
    assert entry["page"] == 1
    assert entry["png"] == pngs[0]
    assert not Path(entry["png"]).is_absolute()
    assert entry["caption"].startswith("Figure 1. Accuracy")
    assert len(entry["rect"]) == 4
    assert entry["rect"][2] > entry["rect"][0] and entry["rect"][3] > entry["rect"][1]
    assert entry["page_raster_size_px"] == [1190, 1684]
    bbox = entry["bbox_px"]
    assert bbox["x_min"] == math.floor(entry["rect"][0] * manifest["zoom"])
    assert bbox["y_min"] == math.floor(entry["rect"][1] * manifest["zoom"])
    assert bbox["x_max"] == math.ceil(entry["rect"][2] * manifest["zoom"])
    assert bbox["y_max"] == math.ceil(entry["rect"][3] * manifest["zoom"])
    assert bbox["width"] == bbox["x_max"] - bbox["x_min"]
    assert bbox["height"] == bbox["y_max"] - bbox["y_min"]
    yolo = entry["bbox_yolo"]
    assert yolo["class_id"] == 0 and yolo["class_name"] == "figure"
    assert 0 <= yolo["x_center"] <= 1 and 0 <= yolo["y_center"] <= 1
    assert 0 < yolo["width"] <= 1 and 0 < yolo["height"] <= 1
    assert yolo["x_center"] == round((bbox["x_min"] + bbox["x_max"]) / (2 * 1190), 8)
    assert yolo["y_center"] == round((bbox["y_min"] + bbox["y_max"]) / (2 * 1684), 8)
    assert pngs[0] in capsys.readouterr().out


def test_unlocated_caption_is_review_required(tmp_path, capsys):
    pdf = make_pdf(tmp_path / "scan.pdf", with_art=False,
                   caption="Figure 4. A caption whose artwork could not be located.")
    out = tmp_path / "out"

    assert run_cli(pdf, "--output", out) == 0
    assert list(out.glob("*.png")) == [], "no guessed PNG may be produced"

    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    entry, = manifest["figures"]
    assert entry["status"] == "review_required"
    assert entry["png"] is None
    assert entry["rect"] is None
    assert entry["bbox_px"] is None
    assert entry["bbox_yolo"] is None
    assert entry["figure_number"] == "4"
    assert entry["caption"].startswith("Figure 4.")
    assert entry["reason"]
    assert manifest["counts"]["review_required"] == 1


def test_paragraph_mention_is_not_reported_as_a_figure(tmp_path):
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        page.insert_text((80, 120), "As shown before, the trend is clear.", fontsize=10)
        page.insert_text((80, 140), "Figure 2 shows that accuracy improves with training.", fontsize=10)
        page.insert_text((80, 160), "The rest of the paragraph continues here.", fontsize=10)
        doc.save(tmp_path / "mention.pdf")
    out = tmp_path / "out_mention"

    assert run_cli(tmp_path / "mention.pdf", "--output", out) == 0
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["figures"] == []
    assert manifest["counts"]["review_required"] == 0


def test_multiline_caption_title_is_joined(tmp_path):
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(80, 80, 500, 330), color=(0, 0, 0),
                       fill=(0.9, 0.9, 0.9))
        page.insert_text((70, 360), "Figure 1 Model of the multiple antagonistic",
                         fontsize=11)
        page.insert_text((70, 374), "interactions observed between", fontsize=11)
        page.insert_text((70, 388), "CMK-1 and TAX-6/CnA signaling", fontsize=11)
        page.insert_text((70, 402), "A. Schematic of the model and its components",
                         fontsize=11)
        doc.save(tmp_path / "wrapped.pdf")
    out = tmp_path / "out_wrapped"

    assert run_cli(tmp_path / "wrapped.pdf", "--output", out) == 0
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    entry, = manifest["figures"]
    assert entry["caption_title"] == (
        "Model of the multiple antagonistic interactions observed between "
        "CMK-1 and TAX-6/CnA signaling")
    assert entry["png"].startswith("Figure-1_Model-of-the-multiple-antagonistic")


def test_pdf_without_figures_does_not_crash(tmp_path):
    pdf = make_pdf(tmp_path / "plain.pdf", with_art=False, caption="Just one sentence.")
    out = tmp_path / "empty"
    assert run_cli(pdf, "--output", out) == 0
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["figures"] == []
    assert manifest["counts"]["figures"] == 0


def test_second_run_does_not_overwrite_previous_output(tmp_path):
    pdf = make_pdf(tmp_path / "paper.pdf")
    out = tmp_path / "extracted"

    assert run_cli(pdf, "--output", out) == 0
    first = sorted(p.name for p in out.glob("*.png"))
    first_bytes = {name: (out / name).read_bytes() for name in first}

    assert run_cli(pdf, "--output", out) == 0
    second = sorted(p.name for p in out.glob("*.png"))
    assert len(second) == 2 * len(first)
    assert {name: (out / name).read_bytes() for name in first} == first_bytes

    renamed = [name for name in second if name not in first]
    assert renamed and all(name.endswith("_2.png") for name in renamed)
    assert (out / "manifest_2.json").is_file(), "an existing manifest is kept too"


def test_duplicate_titles_in_one_document_get_stable_numbers(tmp_path):
    with pymupdf.open() as doc:
        for _ in range(2):
            page = doc.new_page(width=595, height=842)
            page.draw_rect(pymupdf.Rect(90, 90, 500, 340), color=(0, 0, 0),
                           fill=(0.9, 0.9, 0.9))
            page.insert_text((90, 372), "Figure 1. Accuracy of the detector.",
                             fontsize=11)
        doc.save(tmp_path / "two.pdf")
    out = tmp_path / "out"

    assert run_cli(tmp_path / "two.pdf", "--output", out) == 0
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    names = [entry["png"] for entry in manifest["figures"]]
    assert len(names) == 2
    assert names[0] == "Figure-1_Accuracy-of-the-detector.png"
    assert names[1] == "Figure-1_Accuracy-of-the-detector_2.png"
    assert manifest["counts"]["extracted"] == 2


def test_chinese_caption_is_extracted_and_named(tmp_path):
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        page.draw_rect(pymupdf.Rect(80, 80, 500, 330), color=(0, 0, 0),
                       fill=(0.9, 0.9, 0.9))
        page.insert_text((80, 360), "图 3 不同算法在噪声条件下的准确率对比",
                         fontsize=11, fontname="china-s")
        doc.save(tmp_path / "cn.pdf")
    out = tmp_path / "out_cn"

    assert run_cli(tmp_path / "cn.pdf", "--output", out) == 0
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    entry, = manifest["figures"]
    assert entry["figure_number"] == "3"
    assert entry["png"] == "Figure-3_不同算法在噪声条件下的准确率对比.png"
    assert (out / entry["png"]).is_file()


def test_non_pdf_input_is_rejected(tmp_path, capsys):
    fake = tmp_path / "paper.pdf"
    fake.write_text("not a pdf at all", encoding="utf-8")
    out = tmp_path / "out"
    assert run_cli(fake, "--output", out) == 1
    assert "不是 PDF" in capsys.readouterr().err
    assert not out.exists()


def test_bad_arguments_are_reported(tmp_path, capsys):
    with pytest.raises(SystemExit) as excinfo:
        run_cli(tmp_path / "paper.pdf")
    assert excinfo.value.code == 2
    assert "--output" in capsys.readouterr().err

    with pytest.raises(SystemExit) as excinfo:
        run_cli(tmp_path / "paper.pdf", "--output", tmp_path / "o", "--zoom", "0")
    assert excinfo.value.code == 2

    assert run_cli(tmp_path / "missing.pdf", "--output", tmp_path / "o") == 1
    assert "不存在" in capsys.readouterr().err


def test_help_is_available(capsys):
    with pytest.raises(SystemExit) as excinfo:
        run_cli("--help")
    assert excinfo.value.code == 0
    assert "usage:" in capsys.readouterr().out
