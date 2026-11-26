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

Sub-figures (panels) are cut out of a retained parent figure, never replacing
it.  A panel exists only where the PDF itself carries a real panel letter
(``A``/``B``/``C`` ... as a text glyph or as a vector glyph outline); the plate
is then partitioned on whitespace so a crop can never include the neighbouring
panel.  When the letters or the separators are missing or ambiguous the parent
figure is kept and the split is reported for review instead of being guessed.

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
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pymupdf

try:  # optional: only sub-figure splitting needs a pixel profile
    import numpy as np
except Exception:  # pragma: no cover - the parent extraction works without it
    np = None

from backend import figure_ai_fallback
from backend.panels import build_panels

from backend.pdfdoc import (
    CAPTION_RE,
    TABLE_CAPTION_RE,
    _LOW_CONFIDENCE,
    _looks_like_caption,
    load_document,
    number_slug,
)

TOOL_VERSION = 3
#: Bumped separately: the on-disk manifest keeps its old ``version`` so the
#: legacy viewer / ``--enrich-existing`` stay compatible, while the new
#: location/export fields are advertised by ``schema_extension``.
SCHEMA_EXTENSION = 4
DEFAULT_ZOOM = 2.0
MANIFEST_STEM = "manifest"
TITLE_MAX = 80
STEM_MAX = 120

#: Panel glyph detection: a panel letter is one bold capital in the top-left
#: corner of its panel, drawn either as text or as a filled vector outline.
_PANEL_LETTERS = "ABCDEFGHIJ"
#: Raster zoom used to profile a plate; low zoom is enough for whitespace.
_PROFILE_ZOOM = 3.0
#: Raster zoom used to fingerprint a letter outline.
_GLYPH_ZOOM = 16.0
_GLYPH_GRID = 40
#: Minimum accepted glyph/text similarity for "this really is an <X>".
_GLYPH_MIN_SCORE = 0.78
#: Minimum margin over the runner-up letter.
_GLYPH_MIN_MARGIN = 0.12
#: A panel letter may not be taller than this fraction of its plate's height.
_GLYPH_MAX_HEIGHT_RATIO = 0.06
#: A whitespace separator between two panels is at least this wide (points).
_MIN_SEPARATOR = 4.0
#: Ink coverage (per row/column) below which a gutter counts as blank.
_GUTTER_INK = 0.004
#: A gutter must also be at least this fraction of the block's cross-axis ink
#: free of it, so a dense panel is not cut through a gap between two bars.
_GUTTER_RELATIVE = 0.10
#: A stroke running across this fraction of the plate is its border, not content.
_PLATE_RULE_FRACTION = 0.55
#: Padding around a panel's ink box, in points, clipped to its own block.
_CROP_PAD = 2.0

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
                "layout_type": "unknown",
                "column": "full",
                "confidence": 0.0,
                "candidates": [],
                "confirmation": "manual_review_required",
                "review_reason": "未检出可归属的图形区域",
                "review_source": "none",
                "export_method": "render",
                "embedded_image": None,
                "image_blocks": [],
                "caption_form_review": "",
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
# sub-figure (panel) detection
# --------------------------------------------------------------------------- #

@dataclass
class PanelLetter:
    """One panel letter that really exists on the page."""

    text: str                      # "A"
    rect: tuple                    # x0, y0, x1, y1 in points
    source: str                    # "text" | "vector"
    score: float = 1.0             # similarity against the glyph template

    @property
    def center(self):
        return ((self.rect[0] + self.rect[2]) / 2.0,
                (self.rect[1] + self.rect[3]) / 2.0)


@dataclass
class Panel:
    """A sub-figure region inside its parent plate."""

    letter: str
    rect: tuple                    # points, clipped to the parent plate
    letter_rect: tuple             # where the letter itself sits
    source: str                    # how the letter was recognised
    axes_groups: int = 0           # build_panels groups whose centre falls inside
    has_plot_axes: bool = False    # True when at least one axis group overlaps


class PanelSplit:
    """Why a parent figure was or was not split, with the panels that were."""

    def __init__(self, status, reason, panels=None, letters=None):
        self.status = status       # "split" | "review_required"
        self.reason = reason
        self.panels = panels or []
        self.letters = letters or []


_GLYPH_TEMPLATES = None


def _glyph_mask(page, rect, zoom=_GLYPH_ZOOM):
    """A boolean ink mask of ``rect`` normalised to a fixed grid, plus its aspect."""
    if np is None:
        return None
    clip = pymupdf.Rect(rect)
    if clip.is_empty or clip.width < 0.5 or clip.height < 0.5:
        return None
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, alpha=False)
    if pixmap.width < 2 or pixmap.height < 2:
        return None
    samples = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(
        pixmap.height, pixmap.width, pixmap.n)
    ink = samples[:, :, :3].mean(axis=2) < 160
    rows = np.nonzero(ink.any(axis=1))[0]
    cols = np.nonzero(ink.any(axis=0))[0]
    if len(rows) < 2 or len(cols) < 1:
        return None
    box = ink[rows[0]:rows[-1] + 1, cols[0]:cols[-1] + 1]
    height, width = box.shape
    if height < 3 or width < 1:
        return None
    out = np.zeros((_GLYPH_GRID, _GLYPH_GRID), dtype=bool)
    yi = (np.arange(_GLYPH_GRID) * height // _GLYPH_GRID).clip(0, height - 1)
    xi = (np.arange(_GLYPH_GRID) * width // _GLYPH_GRID).clip(0, width - 1)
    out[:] = box[yi][:, xi]
    return out, width / float(height)


def _glyph_templates():
    """Bold capital templates rendered once from a built-in font.

    The panel letters of real plates are usually outlined vectors (the PDF has
    no text for them), so the only code-only way to read one is to compare its
    silhouette with a known set of capitals.
    """
    global _GLYPH_TEMPLATES
    if _GLYPH_TEMPLATES is not None:
        return _GLYPH_TEMPLATES
    templates = {}
    if np is None:
        _GLYPH_TEMPLATES = templates
        return templates
    with pymupdf.open() as doc:
        for char in _PANEL_LETTERS:
            page = doc.new_page(width=200, height=200)
            page.insert_text((50, 120), char, fontsize=24, fontname="hebo")
            hits = page.search_for(char)
            if not hits:
                continue
            mask = _glyph_mask(page, hits[0])
            if mask is not None:
                templates[char] = mask
    _GLYPH_TEMPLATES = templates
    return templates


def _glyph_match(mask):
    """Best matching capital, its similarity and its margin over the runner-up."""
    if mask is None:
        return None, 0.0, 0.0
    shape, aspect = mask
    scored = []
    for char, (template, template_aspect) in _glyph_templates().items():
        inter = float((shape & template).sum())
        union = float((shape | template).sum())
        iou = inter / union if union else 0.0
        penalty = 0.25 * abs(aspect - template_aspect) / max(template_aspect, 0.01)
        scored.append((iou - penalty, iou, char))
    if not scored:
        return None, 0.0, 0.0
    scored.sort(reverse=True)
    margin = scored[0][0] - scored[1][0] if len(scored) > 1 else 1.0
    return scored[0][2], round(float(scored[0][1]), 4), margin


def _text_panel_letters(record, region):
    """Single capital letters that already exist as text in the text layer."""
    out = []
    for line in record.lines:
        text = (line.text or "").strip()
        if len(text) != 1 or text not in _PANEL_LETTERS:
            continue
        rect = line.rect
        if not (region[0] - 2 <= rect[0] and rect[2] <= region[2] + 2
                and region[1] - 2 <= rect[1] and rect[3] <= region[3] + 2):
            continue
        sizes = [span.get("size") or 0.0 for span in (line.spans or [])]
        if sizes and max(sizes) > 40:
            continue
        out.append(PanelLetter(text=text, rect=tuple(rect), source="text"))
    return out


def _vector_panel_letters(raw_page, record, region):
    """Capital letters drawn as filled vector outlines (no text layer)."""
    out = []
    if np is None:
        return out
    templates = _glyph_templates()
    if not templates:
        return out
    plate_height = max(1.0, region[3] - region[1])
    drawn = []
    for item in getattr(record, "drawings_raw", []) or []:
        rect = item.get("rect")
        if rect is None:
            continue
        try:
            box = (float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1))
        except Exception:
            continue
        width, height = box[2] - box[0], box[3] - box[1]
        if not (2.0 <= width <= 16.0 and 4.0 <= height <= 20.0):
            continue
        if height > plate_height * _GLYPH_MAX_HEIGHT_RATIO:
            continue
        if item.get("type") not in ("f", "fs"):
            continue
        if not (region[0] - 1 <= box[0] and box[2] <= region[2] + 1
                and region[1] - 1 <= box[1] and box[3] <= region[3] + 1):
            continue
        drawn.append(box)
    # a letter drawn as several paths is several boxes on the same baseline, and
    # a glyph inside running text always has a neighbour; a panel letter stands
    # alone, so anything with a same-row shape within 3 pt is not accepted
    for box in drawn:
        if box[2] - box[0] < 3.0:
            continue
        mask = _glyph_mask(raw_page, box)
        char, iou, margin = _glyph_match(mask)
        if char is None or iou < _GLYPH_MIN_SCORE or margin < _GLYPH_MIN_MARGIN:
            continue
        crowded = False
        for other in drawn:
            if other is box or abs(other[1] - box[1]) >= 1.5:
                continue
            gap = max(box[0] - other[2], other[0] - box[2])
            if gap < 3.0:
                crowded = True
                break
        if crowded:
            continue
        out.append(PanelLetter(text=char, rect=box, source="vector", score=iou))
    return out


def detect_panel_letters(raw_page, record, region):
    """Every panel letter that is genuinely on the page, deduplicated by letter."""
    letters = (_text_panel_letters(record, region)
               + _vector_panel_letters(raw_page, record, region))
    chosen = {}
    for letter in letters:
        # a text glyph is authoritative; a vector match only fills a gap
        best = chosen.get(letter.text)
        if best is None or (best.source == "vector" and letter.source == "text"):
            chosen[letter.text] = letter
        elif best.source == letter.source == "vector" and letter.score > best.score:
            chosen[letter.text] = letter
    return sorted(chosen.values(), key=lambda l: (round(l.rect[1] / 12.0), l.rect[0]))


def _longest_ink_run(flags):
    """Length of the longest run of True values."""
    best = current = 0
    for flag in flags:
        current = current + 1 if flag else 0
        if current > best:
            best = current
    return best


def _strip_plate_rules(ink):
    """Remove the plate's own border strokes from an ink mask.

    A journal plate is usually fenced by a thin rectangle.  Those strokes are one
    pixel wide yet reach almost the whole plate, which makes them survive a
    plain "column is more than 85 % ink" test, and they then inflate every
    panel's bounding box to the plate itself.  A stroke that individually runs
    across most of the plate is therefore erased wherever it appears.
    """
    height, width = ink.shape
    out = ink.copy()
    row_limit = max(12, int(_PLATE_RULE_FRACTION * width))
    col_limit = max(12, int(_PLATE_RULE_FRACTION * height))
    rows = [y for y in range(height) if _longest_ink_run(ink[y, :]) >= row_limit]
    cols = [x for x in range(width) if _longest_ink_run(ink[:, x]) >= col_limit]
    for y in rows:
        out[y, :] = False
    for x in cols:
        out[:, x] = False
    return out


def _ink_mask(page, rect, zoom, furniture=None):
    """Ink (non-white) mask of ``rect`` with rules and page furniture removed."""
    clip = pymupdf.Rect(rect)
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, alpha=False)
    samples = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(
        pixmap.height, pixmap.width, pixmap.n)
    ink = samples[:, :, :3].mean(axis=2) < 248
    height, width = ink.shape
    if height < 4 or width < 4:
        return None
    # the running header/footer of the journal is not part of the plate
    for band in furniture or ():
        top = max(0, int(round((band[0] - rect[1]) * zoom)))
        bottom = min(height, int(round((band[1] - rect[1]) * zoom)))
        if bottom > top:
            ink[top:bottom, :] = False
    return _strip_plate_rules(ink)


def page_furniture(document):
    """Y bands occupied by running headers/footers shared by most pages.

    A figure's plate region often reaches into the journal header band because
    the caption-driven search starts above the artwork.  Those lines are page
    furniture, not panel content, so sub-figure crops must not include them.
    Only text that repeats near the top/bottom edge on at least half the pages
    counts; a one-off heading is left alone.  A band that starts in the page
    margin is widened to the paper edge, which also swallows the journal logo
    printed above the running head.
    """
    if document is None or not getattr(document, "pages", None):
        return []
    margin = 60.0
    occurrences = {}
    for page in document.pages:
        seen = set()
        for line in page.lines:
            top = line.rect[1]
            bottom = line.rect[3]
            if not (top < margin or bottom > page.height - margin):
                continue
            key = re.sub(r"\s+", " ", (line.text or "").strip()).casefold()
            if len(key) < 4:
                continue
            if key in seen:
                continue
            seen.add(key)
            occurrences.setdefault(key, []).append((top, bottom))
    bands = []
    minimum = max(2, len(document.pages) // 2)
    for key, boxes in occurrences.items():
        if len(boxes) < minimum:
            continue
        top = min(b[0] for b in boxes)
        bottom = max(b[1] for b in boxes)
        if top < margin:
            top = 0.0
        if bottom > (document.pages[0].height - margin):
            bottom = document.pages[0].height
        bands.append((top, bottom))
    bands.sort()
    return bands


def _project_letters(letters, region, zoom):
    """Letter positions in absolute mask pixel coordinates."""
    out = []
    for letter in letters:
        cx, cy = letter.center
        out.append({"letter": letter,
                    "cx": (cx - region[0]) * zoom,
                    "cy": (cy - region[1]) * zoom})
    return out


def _blank_runs(profile, min_len, eps):
    """Blank runs of a coverage profile: [(length, start, end)], longest first.

    ``eps`` allows a sliver of ink (anti-aliasing, a stray dot) inside a gutter;
    a strictly zero profile finds no separator at all on real plates.
    """
    runs = []
    index, total = 0, len(profile)
    while index < total:
        if profile[index] <= eps:
            end = index
            while end < total and profile[end] <= eps:
                end += 1
            if end - index >= min_len:
                runs.append((end - index, index, end))
            index = end
        else:
            index += 1
    runs.sort(reverse=True)
    return runs


def _trim(mask, offset):
    """Crop ``mask`` to its ink and shift ``offset`` accordingly."""
    rows = np.nonzero(mask.any(axis=1))[0]
    cols = np.nonzero(mask.any(axis=0))[0]
    if len(rows) == 0 or len(cols) == 0:
        return None
    sub = mask[rows[0]:rows[-1] + 1, cols[0]:cols[-1] + 1]
    return sub, (offset[0] + cols[0], offset[1] + rows[0])


def _split_once(sub, offset, letters, min_len):
    """Split a block on the widest gutter that really divides its letters.

    ``offset`` is the block's absolute pixel origin; ``letters`` use the same
    absolute coordinates, so a candidate gutter only counts when it falls
    strictly between two groups of letters.
    """
    height, width = sub.shape
    col_profile = sub.sum(axis=0) / float(height)
    row_profile = sub.sum(axis=1) / float(width)
    candidates = []
    for length, start, end in _blank_runs(row_profile, min_len, _GUTTER_INK):
        candidates.append((length, "y", start, end))
    for length, start, end in _blank_runs(col_profile, min_len, _GUTTER_INK):
        candidates.append((length, "x", start, end))
    candidates.sort(key=lambda item: (-item[0], item[1]))
    for length, axis, start, end in candidates:
        middle = offset[1] + (start + end) / 2.0 if axis == "y" else offset[0] + (start + end) / 2.0
        if axis == "y":
            before = [l for l in letters if l["cy"] < middle]
            after = [l for l in letters if l["cy"] >= middle]
        else:
            before = [l for l in letters if l["cx"] < middle]
            after = [l for l in letters if l["cx"] >= middle]
        if not before or not after:
            continue
        cut = (start + end) // 2
        if axis == "y" and not (0 < cut < height):
            continue
        if axis == "x" and not (0 < cut < width):
            continue
        return axis, cut
    return None, None


def _xy_cut(mask, letters, offset, depth=0):
    """Recursively split ``mask`` on real gutters until one letter per block.

    ``letters`` carry absolute mask coordinates (``cx``/``cy``); ``offset`` is
    the absolute pixel origin of ``mask``.  Returns ``(absolute_offset, mask,
    letters)`` triples.  Only gutters that actually separate two groups of
    letters are used, so the plate's outer margin can never cut a panel in two.
    A block that cannot be split further is returned whole.
    """
    trimmed = _trim(mask, offset)
    if trimmed is None:
        return []
    sub, absolute = trimmed
    if len(letters) <= 1 or depth >= 10:
        return [(absolute, sub, letters)]
    min_len = max(2, int(round(_MIN_SEPARATOR * _PROFILE_ZOOM)))
    axis, cut = _split_once(sub, absolute, letters, min_len)
    if axis is None:
        return [(absolute, sub, letters)]
    if axis == "y":
        parts = [(sub[:cut, :], (absolute[0], absolute[1])),
                 (sub[cut:, :], (absolute[0], absolute[1] + cut))]
    else:
        parts = [(sub[:, :cut], (absolute[0], absolute[1])),
                 (sub[:, cut:], (absolute[0] + cut, absolute[1]))]
    out = []
    for part_mask, part_offset in parts:
        keep = [item for item in letters
                if part_offset[0] <= item["cx"] < part_offset[0] + part_mask.shape[1]
                and part_offset[1] <= item["cy"] < part_offset[1] + part_mask.shape[0]]
        if not keep:
            return [(absolute, sub, letters)]
        out.extend(_xy_cut(part_mask, keep, part_offset, depth + 1))
    return out


def _content_box(mask, offset, zoom):
    """Bounding box of the ink inside a mask, in points."""
    rows = np.nonzero(mask.any(axis=1))[0]
    cols = np.nonzero(mask.any(axis=0))[0]
    if len(rows) == 0 or len(cols) == 0:
        return None
    return (offset[0] + cols[0] / zoom, offset[1] + rows[0] / zoom,
            offset[0] + (cols[-1] + 1) / zoom, offset[1] + (rows[-1] + 1) / zoom)


def _letter_has_whitespace_before(mask, letter, region, zoom):
    """A panel letter sits at the left edge of its panel, not inside content.

    The band immediately left of the letter's own top-left corner must be blank;
    otherwise the "letter" is a shape drawn inside a diagram (an arrowhead, a
    network node glyph) and must not anchor a panel.
    """
    lx0, ly0, lx1, ly1 = letter.rect
    if lx0 - region[0] < 3.0:
        return True                      # flush with the plate edge
    x_from = max(0, int((lx0 - region[0] - 3.0) * zoom))
    x_to = max(0, int((lx0 - region[0] - 0.6) * zoom))
    y_from = max(0, int((ly0 - region[1] - 1.0) * zoom))
    y_to = min(mask.shape[0], int((ly1 - region[1] + 1.0) * zoom))
    if x_to <= x_from or y_to <= y_from:
        return True
    band = mask[y_from:y_to, x_from:x_to]
    if band.size == 0:
        return True
    return float(band.mean()) < 0.02


def split_panels(raw_page, region, record=None, furniture=None):
    """Cut a composite plate into its lettered panels, or explain why not.

    ``raw_page`` is the PyMuPDF page (used for rasterised glyph comparison);
    ``record`` is this project's page record holding the text lines and raw
    drawing dictionaries; ``furniture`` is the list of running header/footer
    Y bands (see :func:`page_furniture`) that must not become panel content.

    The split is purely geometric: only letters that exist on the page count,
    and the boundaries come from real whitespace between the panels.  A crop is
    reported only when it (a) contains its own letter, (b) is separated from
    every other crop by a real gap and (c) shrinks the parent meaningfully.
    """
    if np is None:
        return PanelSplit("review_required", "缺少 numpy，未执行子图切分。")
    page = raw_page
    record = record if record is not None else raw_page
    letters = detect_panel_letters(page, record, region)
    if not letters:
        return PanelSplit(
            "review_required",
            "该图内没有检出页面上真实存在的 A/B/C/D 子图字母（文字层与矢量轮廓都没有），"
            "按“不猜测”规则保留整图，未切分子图，请人工确认是否存在未标注子图。")
    mask = _ink_mask(page, region, _PROFILE_ZOOM, furniture)
    if mask is None:
        return PanelSplit("review_required", "图形区域过小，无法做像素留白分析。", letters=letters)
    anchored = [letter for letter in letters
                if _letter_has_whitespace_before(mask, letter, region, _PROFILE_ZOOM)]
    dropped = [letter.text for letter in letters if letter not in anchored]
    letters = anchored
    if not letters:
        return PanelSplit(
            "review_required",
            "检出的单字母都落在图形内部（左侧没有留白），无法确认它们是子图标签，"
            "保留整图待复核。")
    if len(letters) < 2:
        return PanelSplit(
            "review_required",
            "只检出 1 个可信子图字母 %s%s，无法据此可靠切分，保留整图待复核。"
            % (letters[0].text,
               "（另有 %s 位于图形内部已排除）" % "、".join(dropped) if dropped else ""),
            letters=letters)
    steps = _project_letters(letters, region, _PROFILE_ZOOM)
    blocks = _xy_cut(mask, steps, (0, 0))

    panels = []
    for offset_px, sub_mask, group in blocks:
        if len(group) != 1:
            continue
        letter = group[0]["letter"]
        offset = (region[0] + offset_px[0] / _PROFILE_ZOOM,
                  region[1] + offset_px[1] / _PROFILE_ZOOM)
        # this block's own extent in points: the separator boundary
        block_rect = (offset[0], offset[1],
                      offset[0] + sub_mask.shape[1] / _PROFILE_ZOOM,
                      offset[1] + sub_mask.shape[0] / _PROFILE_ZOOM)
        box = _content_box(sub_mask, offset, _PROFILE_ZOOM)
        if box is None:
            continue
        # the crop must show its own label: a text line rect is taller than the
        # glyph ink, so the letter's own rect is folded into the crop first
        lx0, ly0, lx1, ly1 = letter.rect
        box = (min(box[0], lx0), min(box[1], ly0), max(box[2], lx1), max(box[3], ly1))
        # Pad for legibility but never past the block's own border, because that
        # border is the separator and padding beyond it would graze the
        # neighbouring panel.  The letter's own rect may stick out of the ink
        # box (a text line bbox includes ascender space), so the allowance is
        # widened to contain it -- the letter always belongs to this block.
        allowed = (min(block_rect[0], lx0), min(block_rect[1], ly0),
                   max(block_rect[2], lx1), max(block_rect[3], ly1))
        allowed = (max(region[0], allowed[0]), max(region[1], allowed[1]),
                   min(region[2], allowed[2]), min(region[3], allowed[3]))
        box = (max(allowed[0], box[0] - _CROP_PAD),
               max(allowed[1], box[1] - _CROP_PAD),
               min(allowed[2], box[2] + _CROP_PAD),
               min(allowed[3], box[3] + _CROP_PAD))
        # the letter must sit inside its own crop
        if not (box[0] - 1 <= lx0 and lx1 <= box[2] + 1
                and box[1] - 1 <= ly0 and ly1 <= box[3] + 1):
            continue
        if box[2] - box[0] < 20 or box[3] - box[1] < 20:
            continue
        panels.append(Panel(letter=letter.text, rect=tuple(round(v, 2) for v in box),
                            letter_rect=tuple(round(v, 2) for v in letter.rect),
                            source=letter.source))

    if len(panels) < 2:
        return PanelSplit(
            "review_required",
            "检出了 %d 个子图字母，但留白分析无法把它们分成互不重叠的矩形，"
            "为避免裁到相邻子图，保留整图。" % len(letters),
            letters=letters)
    panels.sort(key=lambda p: (round(p.rect[1] / 12.0), p.rect[0]))
    overlap = _overlapping_pair(panels)
    if overlap:
        return PanelSplit(
            "review_required",
            "子图 %s 与 %s 的矩形互相重叠（实际是同一个版面块），保留整图待复核。"
            % (overlap[0], overlap[1]),
            letters=letters)
    # independent geometric corroboration (never a source of letters)
    for letter, verdict in _axes_corroboration(record, region, panels).items():
        for panel in panels:
            if panel.letter == letter:
                panel.axes_groups = verdict["axes_groups_overlapping"]
                panel.has_plot_axes = verdict["has_plot_axes"]
    return PanelSplit("split", "", panels=panels, letters=letters)


def _overlapping_pair(panels):
    for i, first in enumerate(panels):
        for second in panels[i + 1:]:
            ax0, ay0, ax1, ay1 = first.rect
            bx0, by0, bx1, by1 = second.rect
            if min(ax1, bx1) - max(ax0, bx0) > 6 and min(ay1, by1) - max(ay0, by0) > 6:
                return first.letter, second.letter
    return None


def _axes_corroboration(record, region, panels):
    """Cross-check panels against ``backend.panels.build_panels``.

    ``build_panels`` groups plot axes into panels and then **invents** a letter
    for every group it cannot label (it reuses free alphabet letters), and it
    never sees a panel that has no axes at all (a schematic, a diagram).  Its
    letters are therefore unusable: on the eLife Figure 2 plate it returns three
    boxes whose letters are "A"/"B"/"C" for what are really C, B and D, and it
    misses the schematic panel entirely.

    Its *geometric* output is still useful as independent corroboration, so it
    is consumed here for exactly one purpose: counting how many of its
    axis-derived regions fall inside each of our panels.  Nothing from it ever
    becomes a letter, a name or a rectangle in the manifest.
    """
    try:
        groups = build_panels(record, region)
    except Exception:
        return {}
    result = {}
    for panel in panels:
        px0, py0, px1, py1 = panel.rect
        hits = 0
        for group in groups:
            gx0, gy0, gx1, gy1 = group.rect
            overlap_x = min(px1, gx1) - max(px0, gx0)
            overlap_y = min(py1, gy1) - max(py0, gy0)
            if overlap_x <= 0 or overlap_y <= 0:
                continue
            centre_x = (gx0 + gx1) / 2.0
            centre_y = (gy0 + gy1) / 2.0
            if px0 - 2 <= centre_x <= px1 + 2 and py0 - 2 <= centre_y <= py1 + 2:
                hits += 1
        result[panel.letter] = {"axes_groups_overlapping": hits,
                                "has_plot_axes": hits > 0}
    return result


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
    return [pixmap.width, pixmap.height]


def _save_embedded_image(document, xref, target):
    """Export one embedded PDF image object straight to PNG.

    ``backend.pdfdoc._embedded_export`` has already established that this single
    object is the whole figure and that no vector/text overlay sits inside the
    figure box, so the raw pixels need no re-rendering.  CMYK / masked images
    are converted to RGB before saving (PNG cannot store CMYK).
    """
    pixmap = pymupdf.Pixmap(document, xref)
    if pixmap.colorspace is not None and pixmap.colorspace.n > 3:
        pixmap = pymupdf.Pixmap(pymupdf.csRGB, pixmap)
    if pixmap.alpha:
        pixmap = pymupdf.Pixmap(pymupdf.csRGB, pixmap)
    if pixmap.width < 2 or pixmap.height < 2:
        raise RuntimeError("内嵌图片像素尺寸过小（%dx%d）" % (pixmap.width, pixmap.height))
    pixmap.save(str(target))
    return [pixmap.width, pixmap.height]


def _export_method(figure):
    """Whether the confirmed figure may bypass page rendering.

    Only a *confirmed* figure whose box is exactly one overlay-free embedded
    image is exported from the image object.  Anything else (multiple blocks,
    vector art, text/arrow overlays, low confidence) is rendered from the PDF
    region so axes, legends and arrows are never lost.
    """
    if (figure.export_method == "embedded_image"
            and figure.embedded_image
            and figure.confirmation == "program_confirmed"):
        return "embedded_image"
    return "render"


def _location_fields(figure):
    """New manifest fields describing *how* a figure was located and exported."""
    return {
        "layout_type": figure.layout_type,
        "column": figure.column,
        "confidence": round(float(figure.confidence), 4),
        "candidates": figure.candidates,
        "confirmation": figure.confirmation,
        "review_reason": figure.review_reason,
        "review_source": "none" if figure.confirmation == "program_confirmed" else "pending",
        "export_method": "render",          # decided after any AI review
        "embedded_image": None,
        "image_blocks": [],
        "caption_form_review": figure.caption_form_review,
    }


def _ai_review_entry(figure, cropped_png, document):
    """Offer one low-confidence entry to the optional local AI hook.

    The hook is off by default and never calls a network.  When a provider does
    return a suggestion, only a *candidate selection* is accepted (never a free
    box invented by the model), and only if the caller re-validates it.  A
    missing/broken provider leaves the entry as 待复核.
    """
    context = {
        "page": figure.page,
        "figure_number": figure.number,
        "caption": figure.caption,
        "column": figure.column,
        "rect": [round(v, 2) for v in figure.rect],
    }
    candidates = [dict(candidate) for candidate in figure.candidates]
    result = figure_ai_fallback.review(str(cropped_png) if cropped_png else None,
                                       candidates, context)
    accepted = False
    index = result.get("selected_candidate")
    if result.get("status") == "ok" and isinstance(index, int):
        if 0 <= index < len(candidates):
            accepted = True
    return {
        "review_source": result.get("provider") or "none",
        "review_status": result.get("status") or "unavailable",
        "review_result": result,
        "ai_selected_candidate": index if accepted else None,
        "ai_verified": accepted,
    }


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


def _geometry(rect, page_size, zoom):
    """Pixel bbox, YOLO box and crop size for one PDF-space rectangle."""
    page_raster_size, bbox_px, bbox_yolo = _pixel_geometry(rect, page_size, zoom)
    return page_raster_size, bbox_px, bbox_yolo

def _panel_entry(panel, parent, parent_name, document, allocator, zoom, page):
    """One manifest entry for a sub-figure cut out of ``parent``."""
    page_size = [document.page(parent.page).width, document.page(parent.page).height]
    page_raster_size, bbox_px, bbox_yolo = _geometry(panel.rect, page_size, zoom)
    parent_stem = Path(parent_name).stem
    stem = "%s-(%s)" % (parent_stem, panel.letter)
    name = allocator.allocate(stem, ".png")
    target = allocator.directory / name
    entry = {
        "figure_id": "%s-%s" % (parent.id, panel.letter.lower()),
        "parent_id": parent.id,
        "figure_number": parent.number,
        "subfigure": "",
        "panel_letter": panel.letter,
        "supplement": parent.supplement or "",
        "caption": parent.caption,
        "caption_title": getattr(parent, "caption_title", "") or "",
        "page": parent.page,
        "layout": parent.layout,
        "status": "extracted",
        "png": name,
        "parent_png": parent_name,
        "rect": [round(value, 2) for value in panel.rect],
        "letter_rect": [round(value, 2) for value in panel.letter_rect],
        "letter_source": panel.source,
        "axes_groups_overlapping": panel.axes_groups,
        "has_plot_axes": panel.has_plot_axes,
        "page_size": [round(value, 2) for value in page_size],
        "page_raster_size_px": page_raster_size,
        "bbox_px": bbox_px,
        "bbox_yolo": bbox_yolo,
        "png_size_px": None,
        "reason": "",
        "export_method": "render",
        "embedded_image": None,
        "confidence": getattr(parent, "confidence", 1.0),
        "confirmation": getattr(parent, "confirmation", "program_confirmed"),
        "layout_type": getattr(parent, "layout_type", "single-column"),
        "column": getattr(parent, "column", "full"),
    }
    try:
        entry["png_size_px"] = _render(page, panel.rect, target, zoom)
    except Exception as exc:
        entry.update(status="failed", png=None,
                     reason="渲染失败：%s（%s）" % (exc, type(exc).__name__))
        try:
            if target.exists():
                target.unlink()
        except OSError:
            pass
    return entry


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
    furniture = page_furniture(document)
    entries = []
    failed = []
    panels_total = 0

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
                "panel_children": [],
                "panel_status": "review_required",
                "panel_reason": "尚未执行子图切分。",
            }
            entry.update(_location_fields(figure))
            # The embedded image blocks that form this figure (whole-figure
            # provenance), taken from the highest-scoring candidate.
            chosen = max(figure.candidates, key=lambda c: c.get("score", 0)) \
                if figure.candidates else None
            entry["image_blocks"] = [list(block) for block in
                                     (chosen or {}).get("image_blocks", [])]

            low_score = (figure.confirmation != "program_confirmed"
                         or figure.confidence < _LOW_CONFIDENCE)
            method = _export_method(figure) if not low_score else "render"
            entry["export_method"] = method
            if method == "embedded_image":
                entry["embedded_image"] = figure.embedded_image
            page = handle.load_page(figure.page - 1)
            try:
                if method == "embedded_image":
                    entry["png_size_px"] = _save_embedded_image(
                        handle, figure.embedded_image["xref"], target)
                    entry["export_note"] = (
                        "单个内嵌 PDF 图片直出（xref %s，原始 %d×%d 像素）；"
                        "右侧定位框仍按 PDF 页面坐标绘制。"
                        % (figure.embedded_image["xref"],
                           figure.embedded_image["width"], figure.embedded_image["height"]))
                else:
                    entry["png_size_px"] = _render(page, figure.rect, target, zoom)
                    entry["export_note"] = "按确认的 PDF 区域渲染，保留轴标签、图例与叠层元素。"
            except Exception as exc:
                entry.update(status="failed", png=None, export_method="render",
                             reason="导出失败：%s（%s）" % (exc, type(exc).__name__))
                failed.append(figure.id)
                if target.exists():
                    # only a file this run just created, never a pre-existing one
                    try:
                        target.unlink()
                    except OSError:
                        pass
            if low_score and entry["status"] == "extracted":
                review = _ai_review_entry(figure, target, document)
                entry.update(review_source=review["review_source"],
                             review_status=review["review_status"],
                             review_result=review["review_result"],
                             ai_selected_candidate=review["ai_selected_candidate"])
                if review["ai_verified"]:
                    entry["confirmation"] = "ai_suggested_verified"
                    entry["reason"] = (
                        "低置信度条目经 AI 候选选择并复验通过：%s"
                        % (review["review_result"].get("reason") or "选中候选 %s" % review["ai_selected_candidate"]))
                else:
                    entry["status"] = "review_required"
                    entry["reason"] = (
                        (figure.review_reason or "候选证据不足，未自动确认图框归属。")
                        + " " + (review["review_result"].get("reason") or "AI 复核未提供可信建议。"))
            elif figure.review_reason:
                entry["reason"] = figure.review_reason
            entries.append(entry)
            if entry["status"] != "extracted":
                # no parent image means nothing to cut panels from
                entry["panel_reason"] = "父图未成功渲染，未尝试子图切分。"
                continue
            split = split_panels(page, figure.rect, document.page(figure.page), furniture)
            entry["panel_status"] = split.status
            entry["panel_reason"] = split.reason
            if split.status != "split":
                continue
            for panel in split.panels:
                child = _panel_entry(panel, figure, name, document, allocator, zoom, page)
                entries.append(child)
                panels_total += 1
                if child["status"] != "extracted":
                    failed.append(child["figure_id"])
                else:
                    entry["panel_children"].append(child["figure_id"])
            if not entry["panel_children"]:
                entry["panel_status"] = "review_required"
                entry["panel_reason"] = "所有子图裁剪都渲染失败，请复核该图版面。"
    finally:
        handle.close()

    entries.extend(_review_candidates(document, zoom))

    extracted = sum(1 for entry in entries if entry["status"] == "extracted")
    review = sum(1 for entry in entries if entry["status"] == "review_required")
    manifest = {
        "tool": "extract_figures",
        "version": TOOL_VERSION,
        "schema_extension": SCHEMA_EXTENSION,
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
        "manifest_schema": (
            "父图条目含 png/rect/bbox_px/bbox_yolo 与 panel_status/panel_reason/"
            "panel_children（子图 figure_id 列表）；子图条目额外含 parent_id、parent_png、"
            "panel_letter、letter_rect、letter_source、png_size_px，rect 为子图自身的 PDF 矩形。"
            "新增（兼容旧结构、旧字段一律保留）：layout_type/column 记录版面与图注栏归属；"
            "candidates 为该图所有候选框及分数与理由；confidence 为规则置信度；"
            "confirmation 为 program_confirmed / ai_suggested_verified / manual_review_required；"
            "export_method 为 embedded_image（单个无外叠元素的内嵌图直出）或 render（按 PDF 区域渲染）；"
            "embedded_image 记录 xref/原始像素尺寸/页面矩形；image_blocks 为合并后的内嵌图片块；"
            "review_source / review_reason / review_status 记录复核来源与原因。"
            "counts.figures 只计父图/独立图注，counts.panels 只计子图；"
            "counts.extracted / review_required / failed 计全部条目（含子图）。"
        ),
        "counts": {
            "figures": sum(1 for entry in entries if not entry.get("parent_id")),
            "panels": panels_total,
            "parent_extracted": sum(1 for entry in entries
                                    if not entry.get("parent_id")
                                    and entry["status"] == "extracted"),
            "extracted": extracted,
            "review_required": review,
            "failed": len(failed),
        },
        "figures": entries,
    }

    manifest_name = allocator.allocate(MANIFEST_STEM, ".json")
    manifest_path = output_dir / manifest_name
    _write_manifest(manifest_path, manifest)

    print("%s：%d 页，%d 个父图，%d 个子图"
          % (pdf_path.name, document.page_count,
             manifest["counts"]["figures"], panels_total))
    for entry in entries:
        if entry.get("parent_id"):
            if entry["status"] == "extracted":
                print("  [子图]    %s %s  第 %d 页  %s  %s"
                      % (entry["figure_number"], "(%s)" % entry["panel_letter"],
                         entry["page"], entry["png"], entry["png_size_px"]))
            else:
                print("  [子图失败] %s (%s) 第 %d 页  %s"
                      % (entry["figure_number"], entry["panel_letter"],
                         entry["page"], entry["reason"]))
            continue
        if entry["status"] == "extracted":
            print("  [提取]    图 %s%s%s  第 %d 页  %s"
                  % (entry["figure_number"],
                     entry["subfigure"] or "",
                     "-supplement %s" % entry["supplement"] if entry["supplement"] else "",
                     entry["page"], entry["png"]))
            if entry["panel_status"] == "split":
                print("            子图：%s" % "、".join(entry["panel_children"]))
            else:
                print("            未切分子图（%s）：%s"
                      % (entry["panel_status"], entry["panel_reason"]))
        elif entry["status"] == "review_required":
            if entry.get("png"):
                print("  [待复核]  图 %s%s  第 %d 页  %s（%s）"
                      % (entry["figure_number"], entry["subfigure"] or "",
                         entry["page"], entry["png"],
                         entry.get("review_reason") or entry.get("reason") or "需人工确认"))
            else:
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
# enrich an existing manifest with sub-figures only
# --------------------------------------------------------------------------- #

class _ParentRef:
    """Minimal parent-figure view a panel entry needs."""

    def __init__(self, entry):
        self.id = entry.get("figure_id")
        self.number = entry.get("figure_number")
        self.supplement = entry.get("supplement") or ""
        self.caption = entry.get("caption") or ""
        self.caption_title = entry.get("caption_title") or ""
        self.page = int(entry.get("page") or 0)
        self.layout = entry.get("layout") or "unknown"


def _enrich_manifest(pdf_path, output_dir, zoom):
    """Add sub-figure entries to an existing manifest, leaving parents intact.

    Every parent record and every existing PNG is preserved byte for byte; only
    the compatibility fields ``panel_status`` / ``panel_reason`` /
    ``panel_children`` are added, and child entries are appended.  Existing
    files are never replaced -- a name already on disk gets a ``_2`` suffix.
    """
    pdf_path = Path(pdf_path).expanduser()
    output_dir = Path(output_dir).expanduser()
    manifest_path = output_dir / (MANIFEST_STEM + ".json")
    if not manifest_path.is_file():
        raise ExtractionError("没有可补充的清单：%s" % manifest_path)
    if not pdf_path.is_file():
        raise ExtractionError("输入 PDF 不存在：%s" % pdf_path)
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ExtractionError("无法读取清单 %s：%s" % (manifest_path, exc)) from exc

    expected_sha = manifest.get("source_pdf_sha256")
    if not expected_sha:
        raise ExtractionError("清单缺少源 PDF 校验值，无法安全补充子图：%s" % manifest_path)
    actual_sha = _file_sha256(pdf_path)
    if actual_sha.lower() != str(expected_sha).lower():
        raise ExtractionError(
            "输入 PDF 与清单记录的源文件不一致，未修改清单或图片：%s" % pdf_path)

    try:
        document = load_document(pdf_path)
    except Exception as exc:
        raise ExtractionError("无法读取 PDF：%s（%s: %s）"
                              % (pdf_path, type(exc).__name__, exc)) from exc

    allocator = NameAllocator(output_dir)
    furniture = page_furniture(document)
    old_entries = manifest.get("figures") or []
    parents = [entry for entry in old_entries if not entry.get("parent_id")]
    existing_children = [entry for entry in old_entries if entry.get("parent_id")]
    already = {}
    for child in existing_children:
        already.setdefault(child.get("parent_id"), []).append(child)
    entries = list(parents)

    added = []
    skipped = []
    taken_ids = {child.get("figure_id") for child in existing_children}
    handle = pymupdf.open(pdf_path)
    try:
        for entry in parents:
            name = entry.get("png")
            rect = entry.get("rect")
            prior = already.get(entry.get("figure_id")) or []
            if prior and all((output_dir / str(child.get("png"))).is_file() for child in prior):
                # already enriched by an earlier run: keep it byte for byte
                entries.extend(prior)
                continue
            if not name or not rect or entry.get("status") != "extracted":
                entry["panel_status"] = "review_required"
                entry["panel_reason"] = "父图没有可用的裁剪矩形，未尝试子图切分。"
                entry["panel_children"] = []
                continue
            if not (output_dir / name).is_file():
                entry["panel_status"] = "review_required"
                entry["panel_reason"] = "父图 PNG 不在目录中，未尝试子图切分。"
                entry["panel_children"] = []
                skipped.append(name)
                continue
            page_number = int(entry.get("page") or 0)
            if not (1 <= page_number <= document.page_count):
                entry["panel_status"] = "review_required"
                entry["panel_reason"] = "清单中的页码超出 PDF 范围。"
                entry["panel_children"] = []
                continue
            raw_page = handle.load_page(page_number - 1)
            split = split_panels(raw_page, tuple(rect), document.page(page_number), furniture)
            entry["panel_status"] = split.status
            entry["panel_reason"] = split.reason
            children = []
            for panel in split.panels:
                child = _panel_entry(panel, _ParentRef(entry), name, document,
                                     allocator, zoom, raw_page)
                if child["figure_id"] in taken_ids:
                    child["figure_id"] = child["figure_id"] + "-2"
                taken_ids.add(child["figure_id"])
                added.append(child)
                if child["status"] == "extracted":
                    children.append(child["figure_id"])
            entry["panel_children"] = children
            if split.status == "split" and not children:
                entry["panel_status"] = "review_required"
                entry["panel_reason"] = "所有子图裁剪都渲染失败，请复核该图版面。"
    finally:
        handle.close()

    entries.extend(added)
    manifest["figures"] = entries
    manifest["tool"] = "extract_figures"
    manifest["version"] = TOOL_VERSION
    counts = manifest.setdefault("counts", {})
    counts["figures"] = sum(1 for entry in entries if not entry.get("parent_id"))
    counts["panels"] = sum(1 for entry in entries if entry.get("parent_id"))
    counts["parent_extracted"] = sum(
        1 for entry in entries
        if not entry.get("parent_id") and entry.get("status") == "extracted")
    counts["extracted"] = sum(1 for entry in entries if entry.get("status") == "extracted")
    counts["review_required"] = sum(
        1 for entry in entries if entry.get("status") == "review_required")
    counts["failed"] = sum(1 for entry in entries if entry.get("status") == "failed")
    _write_manifest(manifest_path, manifest)

    print("已为 %s 补充子图：新增 %d 个子图，保留 %d 个父图记录"
          % (manifest_path.name, len(added), counts["figures"]))
    for child in added:
        if child["status"] == "extracted":
            print("  [子图]    %s (%s)  第 %s 页  %s  %s"
                  % (child["figure_number"], child["panel_letter"], child["page"],
                     child["png"], child["png_size_px"]))
        else:
            print("  [子图失败] %s (%s)  第 %s 页  %s"
                  % (child["figure_number"], child["panel_letter"], child["page"],
                     child["reason"]))
    for entry in parents:
        if entry.get("panel_status") != "split":
            print("  [未切分] 图 %s  第 %s 页  %s"
                  % (entry.get("figure_number"), entry.get("page"),
                     entry.get("panel_reason") or ""))
    if skipped:
        print("  跳过（父图 PNG 缺失）：%s" % "、".join(skipped))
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
    parser.add_argument("--enrich-existing", action="store_true",
                        help="只向输出目录已有的 manifest.json 追加子图信息，"
                             "父图记录与已有 PNG 一律不改")
    return parser


def main(argv=None):
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not (args.zoom > 0):
        parser.error("--zoom 必须是大于 0 的数字")
    if args.zoom > 8:
        parser.error("--zoom 过大（上限 8）")
    try:
        if args.enrich_existing:
            return _enrich_manifest(args.pdf, args.output, args.zoom)
        return _run(args.pdf, args.output, args.zoom)
    except ExtractionError as exc:
        print("错误：%s" % exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("已中断。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
