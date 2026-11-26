#!/usr/bin/env python
"""Standalone CLI: export every figure of a paper PDF as PNG plus a JSON manifest.

    python extract_figures.py paper.pdf --output extracted/

The tool is code-only.  It reuses the PDF reading / caption detection already
implemented in :mod:`backend.pdfdoc` (same caption regex, same "is this really a
caption" rule, same figure-region search around the artwork) and adds only what
a command-line export needs:

* file names built from the figure number and the cleaned caption title,
* Windows-safe, collision-free names (nothing is ever overwritten),
* a manifest that records the source PDF, figure/sub-figure number, full
  caption, page, PNG name, the crop rectangle in PDF points and the status,
* ``review_required`` entries for caption lines the parser could not anchor to
  an artwork region -- no guessed PNG is produced for them.

Reading is read-only: the source PDF is never modified, no web/audit pipeline
is imported, and only the requested output directory/files are created.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import pymupdf

from backend.pdfdoc import (
    CAPTION_RE,
    TABLE_CAPTION_RE,
    _looks_like_caption,
    load_document,
    number_slug,
)

TOOL_VERSION = 2
DEFAULT_ZOOM = 2.0
MANIFEST_STEM = "manifest"
TITLE_MAX = 80
STEM_MAX = 120

#: Windows refuses these names (with or without an extension) in any case.
_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {"COM%d" % i for i in range(1, 10)}
    | {"LPT%d" % i for i in range(1, 10)}
)


class ExtractionError(Exception):
    """A user-facing failure: printed to stderr, exit status 1."""


# --------------------------------------------------------------------------- #
# names
# --------------------------------------------------------------------------- #

def slugify(text, max_length=TITLE_MAX):
    """Turn arbitrary caption text into one Windows-safe file-name component.

    Everything that is not a letter/digit becomes a single ``-``; that covers
    ``< > : " / \\ | ? *`` and the path separators, and it also removes trailing
    spaces/dots, control characters and zero-width/soft hyphens.  Unicode
    letters (Chinese captions) are kept.  Over-long input is cut at a word
    boundary, empty input falls back to ``figure`` and a reserved device name
    (``CON``, ``LPT1`` ...) is prefixed with ``_``.
    """
    text = unicodedata.normalize("NFKC", text or "")
    tokens, current = [], []
    for char in text:
        if char == "\u00ad" or unicodedata.category(char) in ("Cc", "Cf"):
            continue
        if char.isalnum():
            current.append(char)
        elif current:
            tokens.append("".join(current))
            current = []
    if current:
        tokens.append("".join(current))

    slug = ""
    for token in tokens:
        candidate = token if not slug else slug + "-" + token
        if len(candidate) > max_length:
            if not slug:
                slug = token[:max_length]
            break
        slug = candidate
    slug = slug.strip("-")
    if not slug:
        slug = "figure"
    if slug.upper() in _RESERVED_NAMES:
        slug = "_" + slug
    return slug


_ABBREVIATION = re.compile(
    r"(?:\b(?:fig|figs|eq|eqs|ref|refs|no|vol|pp|al|e\.g|i\.e|cf|vs|approx)\.)$", re.I)
_SENTENCE_END = re.compile(r"[.。!?！？]\s+")
_SUPPLEMENT_HEAD = re.compile(
    r"^[-–—]?\s*(?:figure\s*)?supplement\s*[0-9]+\s*[.:：、\-—]?\s*", re.I)
#: "were followed by ..." continues the caption instead of naming it.
_CONTINUES_SENTENCE = re.compile(
    r"(?:\b(?:is|are|was|were|has|have|had|does|do|shows?|finds?|uses?|"
    r"becomes?|remains?|can|will|may|might|must|should|yields?)\b"
    r"|是|为|用|由|被|将|会)\s*$", re.I)
#: Headings such as "Materials and methods" start what comes next.
_SECTION_HEAD = re.compile(
    r"(?:materials|methods|results|discussion|conclusions?|references|acknowledg|"
    r"supplementary|figure\s|fig\.)\b", re.I)

_PANEL_LABEL = re.compile(r"^\(?[A-Za-z]{1,2}\)?(?:\s*[-–—,]\s*[A-Za-z]{1,2})*\s*[.:：)]")

_TERMINAL = ".。!?！？"


#: A line ending on one of these has not finished its phrase, whatever the
#: next line starts with ("... observed between" + "CMK-1 and TAX-6/CnA ...").
_MID_PHRASE_TAIL = re.compile(
    r"(?:\b(?:a|an|the|of|in|on|at|to|for|by|from|with|and|or|than|as|"
    r"that|which|between|among|into|over|under|via|per)\b"
    r"|[的与和及或为在由从对将把])\s*$", re.I)


def _starts_new_sentence(text, accumulated):
    """A continuation line that opens a new sentence ends the title.

    Preprints often set the caption title, then a panel letter, then the
    description as separate lines without a full stop between them.  A wrapped
    title continues in lower case (or mid-phrase), so an upper-case opening
    after a complete phrase is treated as the start of the next sentence.
    """
    text = (text or "").lstrip()
    if not text or not text[0].isascii() or not text[0].isupper():
        return False
    if _MID_PHRASE_TAIL.search(accumulated):
        return False
    return bool(_PANEL_LABEL.match(text)) or len(accumulated) >= 25


def _strip_caption_label(text):
    """Caption body without "Figure 3." / "图 3" / "-supplement 1"."""
    match = CAPTION_RE.match(text or "")
    body = (match.group(4) if match else (text or "")).strip()
    body = _SUPPLEMENT_HEAD.sub("", body).strip()
    return body.replace("\u00ad", "")


def _is_margin_line(line, left):
    """A bare line number printed left of the text column (preprint margin)."""
    return (line.rect[2] <= left - 8
            and re.fullmatch(r"\d{1,6}", (line.text or "").strip()) is not None)


def _join_caption_lines(caption_line, lines):
    """The caption text as laid out on the page.

    The join limits are the ones ``backend.pdfdoc._caption_from`` uses (same
    vertical gap, same 400-character cap, stop at the next caption label).  The
    extra condition is the left edge: continuation lines must stay in the
    caption's column, so a margin line number in a preprint is not glued on.
    """
    selected = [caption_line]
    total = len(caption_line.text)
    accumulated = caption_line.text.strip()
    try:
        index = lines.index(caption_line)
    except ValueError:
        index = caption_line.number - 1
    nxt = index + 1
    current = caption_line
    left = caption_line.rect[0]
    while 0 <= nxt < len(lines):
        candidate = lines[nxt]
        if candidate.rect[1] < current.rect[1] + 1:
            break
        if candidate.rect[1] - current.rect[3] > 18:
            break
        if CAPTION_RE.match(candidate.text) or TABLE_CAPTION_RE.match(candidate.text):
            break
        if abs(candidate.rect[0] - left) > 12:
            if _is_margin_line(candidate, left):
                # a line number in the margin sits between the caption's lines
                nxt += 1
                continue
            break
        if total > 400:
            break
        if _starts_new_sentence(candidate.text, accumulated):
            break
        selected.append(candidate)
        total += 1 + len(candidate.text)
        accumulated += " " + candidate.text.strip()
        current = candidate
        nxt += 1

    text = selected[0].text.strip()
    for line in selected[1:]:
        chunk = line.text.strip()
        # a hyphen at the line end continues the same word
        text += chunk if text.endswith("-") else " " + chunk
    return text


def _strip_tail(body):
    return body.rstrip().rstrip(_TERMINAL).strip()


def _first_sentence(body):
    """Split at the first real sentence end, not after "C." or "Fig."."""
    for match in _SENTENCE_END.finditer(body):
        if match.start() < 8:
            continue
        head = body[: match.start() + 1]
        rest = body[match.end():]
        if not rest:
            return head
        # "on C. elegans ..." is a name, not the end of the title
        if not (rest[0].isupper() or rest[0].isdigit() or rest[0] in "(\"“「"):
            continue
        if _ABBREVIATION.search(head):
            continue
        return head
    return body


def _trim_joined_body(body):
    """Drop body prose that may have been joined onto the caption.

    ``backend.pdfdoc._caption_from`` stops joining only at the next caption
    label or at 400 characters, so a short caption can pull in the following
    paragraph.  Cut where that paragraph starts, unless the sentence before it
    clearly continues ("... were followed by ...").
    """
    body = (body or "").strip()
    if not body:
        return body
    for match in _SENTENCE_END.finditer(body):
        if match.start() < 8:
            continue
        head = body[: match.start() + 1].strip()
        rest = body[match.end():]
        if not rest or not (rest[0].isupper() or rest[0].isdigit()):
            continue
        if _ABBREVIATION.search(head):
            continue
        stripped = _strip_tail(head)
        if _SECTION_HEAD.match(rest) or not _CONTINUES_SENTENCE.search(stripped):
            return stripped
    return body


def _caption_title(text):
    """Title of one caption: label stripped, first sentence, no ending dot."""
    body = _trim_joined_body(_strip_caption_label(text))
    if not body:
        body = (text or "").strip()
    head = _first_sentence(body).strip()
    if 8 <= len(head) <= 220:
        body = head
    return _strip_tail(body)


def figure_title(document, figure):
    """Title used for the file name, read from the caption line on the page.

    ``figure.caption`` is what ``backend.pdfdoc`` joined for the audit; here the
    same join rules are applied to the caption's own text block so a margin
    line number cannot become part of the title.
    """
    page = document.page(figure.page) if document is not None else None
    line = None
    if page is not None:
        line = next((item for item in page.lines if item.number == figure.caption_line), None)
    if line is not None:
        title = _caption_title(_join_caption_lines(line, page.lines))
        if title:
            return title
    title = _caption_title(figure.caption)
    return title or "Figure %s" % figure.number


def figure_stem(figure, document=None):
    """File-name stem: ``Figure-2`` (+ sub-letter / supplement) + caption title."""
    number = number_slug(figure.number)
    sub = (figure.sub or "").lower()
    supplement = "-s%s" % figure.supplement if figure.supplement else ""
    stem = "Figure-%s%s%s_%s" % (number, sub, supplement,
                                 slugify(figure_title(document, figure), TITLE_MAX))
    stem = stem[:STEM_MAX].strip("- .")
    return stem or "Figure-%s" % number


def _validate_file_name(name):
    """Final guard: a generated component must be usable on Windows."""
    if not name or name in (".", ".."):
        return False
    if name[-1] in (" ", "."):
        return False
    if any(char in '<>:"/\\|?*' or ord(char) < 32 for char in name):
        return False
    return name.split(".")[0].upper() not in _RESERVED_NAMES


class NameAllocator:
    """Hand out file names that never replace an existing file.

    The same stem asked twice gets ``_2``, ``_3`` ... in call order, so the
    numbering is stable for a given document and output directory.
    """

    def __init__(self, directory):
        self.directory = Path(directory)
        self._taken = set()

    def allocate(self, stem, suffix=".png"):
        if not _validate_file_name(stem + suffix):
            stem = slugify(stem, STEM_MAX) or "figure"
        candidate = stem + suffix
        counter = 2
        while self._taken_name(candidate):
            candidate = "%s_%d%s" % (stem, counter, suffix)
            counter += 1
        self._taken.add(candidate.casefold())
        return candidate

    def _taken_name(self, name):
        if name.casefold() in self._taken:
            return True
        return (self.directory / name).exists()


# --------------------------------------------------------------------------- #
# reading
# --------------------------------------------------------------------------- #

def _review_candidates(document, zoom):
    """Caption-looking lines the parser did not turn into a figure region.

    Rules are inherited from ``backend.pdfdoc``: same caption regex, same
    ``_looks_like_caption`` guard, plus a check that the line starts its text
    block (a mid-paragraph ``Figure 2 shows ...`` citation is not a caption)
    and a check that it is not a cross-reference such as
    ``Figure 2 - figure supplement 1``.
    """
    located_lines = {(figure.page, figure.caption_line) for figure in document.figures}
    located_figures = {(figure.page, figure.number, (figure.sub or "").lower())
                       for figure in document.figures}
    entries = []
    seen = set()
    for page in document.pages:
        for line in page.lines:
            match = CAPTION_RE.match(line.text)
            if match is None:
                continue
            if (page.number, line.number) in located_lines:
                continue
            sub = (match.group(2) or match.group(3) or "").lower()
            if (page.number, match.group(1), sub) in located_figures:
                continue
            if line.in_block > 0:
                # not the first line of its block: a mention inside a paragraph
                continue
            body = (match.group(4) or "").strip()
            if len(body) < 4 or len(line.text) > 400:
                continue
            if not _looks_like_caption(line.text, len(page.drawings)):
                continue
            if re.match(r"^-?\s*(?:figure\s*)?supplement\s*[0-9]+\s*[).:：、\-—]", body, re.I):
                # "Figure 2 - figure supplement 1)." -- a cross-reference
                continue
            key = (page.number, match.group(1), sub)
            if key in seen:
                continue
            seen.add(key)
            supplement = ""
            supplement_match = re.search(
                r"(?:[\-–—])?\s*(?:figure\s*)?supplement\s*([0-9]+)", line.text[:80], re.I)
            if supplement_match:
                supplement = supplement_match.group(1)
            page_size = [page.width, page.height]
            page_raster_size = [max(1, math.ceil(value * zoom)) for value in page_size]
            entries.append({
                "figure_id": None,
                "figure_number": match.group(1),
                "subfigure": sub,
                "supplement": supplement,
                "caption": line.text.strip(),
                "caption_title": _caption_title(line.text),
                "page": page.number,
                "layout": "unknown",
                "status": "review_required",
                "png": None,
                "rect": None,
                "page_size": [round(value, 2) for value in page_size],
                "page_raster_size_px": page_raster_size,
                "bbox_px": None,
                "bbox_yolo": None,
                "reason": (
                    "第 %d 页第 %d 行的文本符合图注样式，但其上方和下方都没有检出可归属的"
                    "图形区域（该页矢量绘图 %d 个、图像 %d 张），无法可靠确认裁剪范围；"
                    "为避免生成猜测的图片，未输出 PNG，请人工复核。"
                    % (page.number, line.number, len(page.drawings), len(page.images))
                ),
            })
    return entries


def _file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# --------------------------------------------------------------------------- #
# rendering / manifest
# --------------------------------------------------------------------------- #

def _render(page, rect, target, zoom):
    clip = pymupdf.Rect(rect) & page.rect
    if clip.is_empty or clip.width < 1 or clip.height < 1:
        raise RuntimeError("裁剪矩形与页面的交集为空")
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, alpha=False)
    if pixmap.width < 2 or pixmap.height < 2:
        raise RuntimeError("渲染结果尺寸过小（%dx%d）" % (pixmap.width, pixmap.height))
    pixmap.save(str(target))


def _pixel_geometry(rect, page_size, zoom):
    """Return full-page pixel dimensions and a clipped, YOLO-ready figure box.

    PDF point coordinates use a top-left origin in this project. Raster pixels
    are generated at ``zoom`` pixels per point; floor/ceil keeps every edge
    touched by the PDF-space rectangle inside the integer pixel box.
    """
    page_width, page_height = page_size
    raster_width = max(1, math.ceil(page_width * zoom))
    raster_height = max(1, math.ceil(page_height * zoom))
    x0, y0, x1, y1 = rect
    left = max(0, min(raster_width, math.floor(x0 * zoom)))
    top = max(0, min(raster_height, math.floor(y0 * zoom)))
    right = max(left, min(raster_width, math.ceil(x1 * zoom)))
    bottom = max(top, min(raster_height, math.ceil(y1 * zoom)))
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0:
        return [raster_width, raster_height], None, None
    pixels = {
        "x_min": left,
        "y_min": top,
        "x_max": right,
        "y_max": bottom,
        "width": width,
        "height": height,
    }
    yolo = {
        "class_id": 0,
        "class_name": "figure",
        "x_center": round((left + right) / (2 * raster_width), 8),
        "y_center": round((top + bottom) / (2 * raster_height), 8),
        "width": round(width / raster_width, 8),
        "height": round(height / raster_height, 8),
    }
    return [raster_width, raster_height], pixels, yolo


def _write_manifest(path, data):
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)


def _run(pdf_path, output_dir, zoom):
    pdf_path = Path(pdf_path).expanduser()
    output_dir = Path(output_dir).expanduser()

    if not pdf_path.exists():
        raise ExtractionError("输入 PDF 不存在：%s" % pdf_path)
    if not pdf_path.is_file():
        raise ExtractionError("输入路径不是文件：%s" % pdf_path)
    with open(pdf_path, "rb") as handle:
        if handle.read(5) != b"%PDF-":
            raise ExtractionError("输入文件不是 PDF（缺少 PDF 文件头）：%s" % pdf_path)
    if output_dir.exists() and not output_dir.is_dir():
        raise ExtractionError("输出路径已存在且不是目录：%s" % output_dir)

    try:
        document = load_document(pdf_path)
    except Exception as exc:  # pymupdf raises several unrelated exception types
        raise ExtractionError("无法读取 PDF：%s（%s: %s）"
                              % (pdf_path, type(exc).__name__, exc)) from exc

    source_sha = _file_sha256(pdf_path)
    output_dir.mkdir(parents=True, exist_ok=True)
    allocator = NameAllocator(output_dir)
    entries = []
    failed = []

    handle = pymupdf.open(pdf_path)
    try:
        for figure in document.figures:
            stem = figure_stem(figure, document)
            name = allocator.allocate(stem, ".png")
            target = output_dir / name
            page_size = [document.page(figure.page).width,
                         document.page(figure.page).height]
            page_raster_size, bbox_px, bbox_yolo = _pixel_geometry(
                figure.rect, page_size, zoom)
            entry = {
                "figure_id": figure.id,
                "figure_number": figure.number,
                "subfigure": figure.sub or "",
                "supplement": figure.supplement or "",
                "caption": figure.caption,
                "caption_title": figure_title(document, figure),
                "page": figure.page,
                "layout": figure.layout,
                "status": "extracted",
                "png": name,
                "rect": [round(value, 2) for value in figure.rect],
                "page_size": [round(value, 2) for value in page_size],
                "page_raster_size_px": page_raster_size,
                "bbox_px": bbox_px,
                "bbox_yolo": bbox_yolo,
                "reason": "",
            }
            try:
                _render(handle.load_page(figure.page - 1), figure.rect, target, zoom)
            except Exception as exc:
                entry.update(status="failed", png=None,
                             reason="渲染失败：%s（%s）" % (exc, type(exc).__name__))
                failed.append(figure.id)
                if target.exists():
                    # only a file this run just created, never a pre-existing one
                    try:
                        target.unlink()
                    except OSError:
                        pass
            entries.append(entry)
    finally:
        handle.close()

    entries.extend(_review_candidates(document, zoom))

    extracted = sum(1 for entry in entries if entry["status"] == "extracted")
    review = sum(1 for entry in entries if entry["status"] == "review_required")
    manifest = {
        "tool": "extract_figures",
        "version": TOOL_VERSION,
        "source_pdf": pdf_path.name,
        "source_pdf_sha256": source_sha,
        "page_count": document.page_count,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "rect_space": "PDF 坐标点（pt），原点在页面左上角，页面未额外旋转",
        "zoom": zoom,
        "pixel_bbox_space": (
            "bbox_px 是按 zoom 渲染整页 PDF 后的 0-based 像素坐标，原点左上；"
            "x_max/y_max 不包含在框内。bbox_yolo 按整页宽高归一化，字段顺序为中心 x、中心 y、宽、高。"
        ),
        "counts": {
            "figures": len(entries),
            "extracted": extracted,
            "review_required": review,
            "failed": len(failed),
        },
        "figures": entries,
    }

    manifest_name = allocator.allocate(MANIFEST_STEM, ".json")
    manifest_path = output_dir / manifest_name
    _write_manifest(manifest_path, manifest)

    print("%s：%d 页，%d 个图注" % (pdf_path.name, document.page_count, len(entries)))
    for entry in entries:
        if entry["status"] == "extracted":
            print("  [提取]    图 %s%s%s  第 %d 页  %s"
                  % (entry["figure_number"],
                     entry["subfigure"] or "",
                     "-supplement %s" % entry["supplement"] if entry["supplement"] else "",
                     entry["page"], entry["png"]))
        elif entry["status"] == "review_required":
            print("  [待复核]  图 %s%s  第 %d 页  未定位图形区域"
                  % (entry["figure_number"], entry["subfigure"] or "", entry["page"]))
        else:
            print("  [失败]    图 %s  第 %d 页  %s"
                  % (entry["figure_number"], entry["page"], entry["reason"]))
    print("清单：%s" % manifest_path)

    if failed:
        raise ExtractionError("%d 个图表未能渲染，详见清单。" % len(failed))
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _build_parser():
    parser = argparse.ArgumentParser(
        prog="extract_figures.py",
        description="从 PDF 中提取图注与图形区域，输出每个图表的 PNG 以及 JSON 清单。",
        epilog=(
            "示例：python extract_figures.py paper.pdf --output extracted/\n"
            "只读取输入 PDF；输出目录中的同名文件不会被覆盖（自动加 _2、_3 等编号）。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("pdf", metavar="PDF", help="输入 PDF 文件路径")
    parser.add_argument("-o", "--output", required=True, metavar="DIR",
                        help="输出目录（不存在时自动创建）")
    parser.add_argument("--zoom", type=float, default=DEFAULT_ZOOM, metavar="N",
                        help="PNG 渲染倍率，默认 %(default)s（约 144 dpi）")
    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not (args.zoom > 0):
        parser.error("--zoom 必须是大于 0 的数字")
    if args.zoom > 8:
        parser.error("--zoom 过大（上限 8）")
    try:
        return _run(args.pdf, args.output, args.zoom)
    except ExtractionError as exc:
        print("错误：%s" % exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("已中断。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
