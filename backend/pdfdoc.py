"""PDF reading with full provenance: page numbers, line numbers, boxes.

Everything the audit reports is anchored to one of these records, so the UI can
jump back to the exact place in the document.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import pymupdf

from . import config

CAPTION_RE = re.compile(
    r"^\s*(?:Fig(?:ure)?\.?|图)\s*([0-9]+(?:\.[0-9]+)?)"
    r"\s*(?:\(\s*([a-zA-Z])\s*\)|([a-zA-Z])(?=[.:：、\-—]))?"
    r"\s*[.:：、\-—]?\s*(.*)$",
    re.IGNORECASE,
)
TABLE_CAPTION_RE = re.compile(
    r"^\s*(?:Table|表)\s*([0-9]+(?:\.[0-9]+)?)\s*[.:：、\-—]?\s*(.*)$",
    re.IGNORECASE,
)
SUPPLEMENT_RE = re.compile(
    r"(?:[\-–—]|—)?\s*(?:figure\s*)?supplement\s*([0-9]+)",
    re.IGNORECASE,
)


@dataclass
class Line:
    page: int          # 1-based
    number: int        # 1-based, reading order within the page
    text: str
    rect: tuple        # x0, y0, x1, y1 in points
    spans: list = field(default_factory=list)   # [{"text","rect","size"}]
    block: int = 0
    in_block: int = 0

    def normalized(self, size):
        w, h = size
        return [round(self.rect[0] / w, 5), round(self.rect[1] / h, 5),
                round(self.rect[2] / w, 5), round(self.rect[3] / h, 5)]


@dataclass
class Drawing:
    rect: tuple
    fill: tuple | None
    stroke: tuple | None
    width: float
    kind: str          # "f" | "s" | "fs"
    item_count: int

    def norm_color(self):
        """Return an RGB colour for fills or strokes, normalised to 0..1."""
        color = self.fill if self.fill is not None else self.stroke
        if color is None:
            return None
        if len(color) == 1:
            color = (color[0], color[0], color[0])
        if len(color) == 3:
            return tuple(float(c) for c in color)
        if len(color) == 4:
            c, m, y, k = [float(v) for v in color]
            return (1 - min(1.0, c + k), 1 - min(1.0, m + k), 1 - min(1.0, y + k))
        return None


@dataclass
class Figure:
    id: str
    page: int
    number: str                 # "3" or "4"
    sub: str                    # "a" / ""
    caption: str
    caption_rect: tuple
    caption_line: int
    rect: tuple                 # figure region in points
    layout: str                 # caption-below | caption-above | unknown
    supplement: str = ""        # "1" for Figure 2 -supplement 1
    drawings: list = field(default_factory=list)
    lines: list = field(default_factory=list)
    has_image: bool = False
    ocr_lines: list = field(default_factory=list)


@dataclass
class Page:
    number: int
    width: float
    height: float
    lines: list
    drawings: list
    images: list
    drawings_raw: list = field(default_factory=list)


@dataclass
class Document:
    path: str
    page_count: int
    pages: list
    figures: list

    def page(self, number):
        for p in self.pages:
            if p.number == number:
                return p
        return None

    def all_lines(self):
        for p in self.pages:
            for line in p.lines:
                yield line


def _line_text(spans):
    parts = []
    for span in spans:
        chunk = span.get("text", "")
        if chunk:
            parts.append(chunk)
    return "".join(parts).strip()


def _line_spans(spans):
    out = []
    for span in spans:
        chunk = span.get("text", "")
        if not chunk.strip():
            continue
        bbox = span.get("bbox") or (0, 0, 0, 0)
        out.append({
            "text": chunk,
            "rect": (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])),
            "size": float(span.get("size") or 0.0),
        })
    return out


def _read_page(page, page_no):
    width, height = page.rect.width, page.rect.height
    data = page.get_text("dict")
    lines = []
    number = 0
    for b_index, block in enumerate(data.get("blocks", [])):
        if block.get("type") != 0:
            continue
        for in_block, ln in enumerate(block.get("lines", [])):
            text = _line_text(ln.get("spans", []))
            if not text:
                continue
            x0, y0, x1, y1 = ln.get("bbox", (0, 0, 0, 0))
            number += 1
            lines.append(Line(page_no, number, text,
                              (float(x0), float(y0), float(x1), float(y1)),
                              _line_spans(ln.get("spans", [])),
                              b_index, in_block))
    lines.sort(key=lambda l: (round(l.rect[1], 1), l.rect[0]))
    for idx, line in enumerate(lines, start=1):
        line.number = idx

    drawings = []
    try:
        raw_drawings = page.get_drawings()
    except Exception:
        raw_drawings = []
    kept_raw = []
    for item in raw_drawings[:20000]:
        rect = item.get("rect")
        if rect is None:
            continue
        try:
            box = (float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1))
        except Exception:
            continue
        drawings.append(Drawing(
            rect=box,
            fill=tuple(item["fill"]) if item.get("fill") is not None else None,
            stroke=tuple(item["color"]) if item.get("color") is not None else None,
            width=float(item.get("width") or 0.0),
            kind=str(item.get("type") or ""),
            item_count=len(item.get("items") or []),
        ))

    images = []
    try:
        for info in page.get_image_info():
            bbox = info.get("bbox")
            if bbox:
                images.append((float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])))
    except Exception:
        pass
    return Page(page_no, float(width), float(height), lines, drawings, images, raw_drawings)


def _union(rects):
    xs0 = [r[0] for r in rects]
    ys0 = [r[1] for r in rects]
    xs1 = [r[2] for r in rects]
    ys1 = [r[3] for r in rects]
    return (min(xs0), min(ys0), max(xs1), max(ys1))


def _caption_from(lines, index):
    """Join a caption line with its immediate continuation lines."""
    line = lines[index]
    text = line.text
    rect = line.rect
    nxt = index + 1
    # the next line is a continuation when it starts lower, overlaps the same
    # column and does not itself start a new caption or section
    while nxt < len(lines):
        cand = lines[nxt]
        if cand.rect[1] < line.rect[3] - 1:
            break
        if cand.rect[1] - line.rect[3] > 18:
            break
        if CAPTION_RE.match(cand.text) or TABLE_CAPTION_RE.match(cand.text):
            break
        if len(text) > 400:
            break
        text = text + " " + cand.text
        rect = (min(rect[0], cand.rect[0]), rect[1], max(rect[2], cand.rect[2]), cand.rect[3])
        line = cand
        nxt += 1
    return text, rect


def _artwork(page, cap_rect, top_bound):
    """Vector drawings / images that sit above the caption."""
    out = [
        d.rect for d in page.drawings
        if d.rect[3] <= cap_rect[1] + 1 and d.rect[1] >= top_bound - 1
        and (d.rect[2] - d.rect[0]) > 1 and (d.rect[3] - d.rect[1]) > 1
    ]
    out += [
        img for img in page.images
        if img[3] <= cap_rect[1] + 1 and img[1] >= top_bound - 1
    ]
    return out


def _looks_like_caption(text, artwork_count):
    """A caption is short, noun-ish and belongs to artwork, not to a sentence."""
    body = (CAPTION_RE.match(text).group(4) or "").strip() if CAPTION_RE.match(text) else text
    if not body or len(body) > 300:
        return False
    if body.endswith(".") or body.endswith("。") or body.endswith("？") or body.endswith("?"):
        # "Fig. 1 shows B is higher than A." is a sentence, not a caption
        if re.search(r"\b(shows?|show|indicates?|demonstrates?|suggests?|"
                     r"presents?|reports?|displays?|compares?|illustrates?|"
                     r"we|our|is|are|was|were|can|may)\b", body, re.IGNORECASE):
            return False
    return True


def _find_figures(pages):
    figures = []
    for page in pages:
        lines = page.lines
        for index, line in enumerate(lines):
            m = CAPTION_RE.match(line.text)
            if not m:
                continue
            body = (m.group(4) or "").strip()
            if len(body) < 4:
                continue
            if len(line.text) > 400:
                continue
            caption, cap_rect = _caption_from(lines, index)
            region = _figure_region(page, line, cap_rect, len(page.drawings))
            layout = "caption-below"
            if region is None:
                region = _figure_region_above(page, line, cap_rect)
                layout = "caption-above" if region else "unknown"
            if region is None:
                continue
            supp_match = SUPPLEMENT_RE.search(line.text[:80])
            supplement = supp_match.group(1) if supp_match else ""
            slug = number_slug(m.group(1))
            if supplement:
                slug += "-s" + supplement
            elif m.group(2) or m.group(3):
                slug += (m.group(2) or m.group(3)).lower()
            fig_id = "fig-%s-p%d" % (slug, page.number)
            fig_drawings = [
                d for d in page.drawings
                if _inside(d.rect, region, slack=2.0) and (d.rect[2] - d.rect[0]) > 0.5
                and (d.rect[3] - d.rect[1]) > 0.5
            ]
            fig_lines = [l for l in page.lines if _inside(l.rect, region, slack=1.0)]
            has_image = any(_inside(img, region, slack=2.0) for img in page.images)
            figures.append(Figure(
                id=fig_id, page=page.number,
                number=m.group(1),
                sub=(m.group(2) or m.group(3) or "").lower(),
                supplement=supplement,
                caption=caption, caption_rect=cap_rect, caption_line=line.number,
                rect=region, layout=layout, drawings=fig_drawings,
                lines=fig_lines, has_image=has_image,
            ))
    # de-duplicate: prefer the earliest figure for a given id on a page
    unique, seen = [], set()
    for fig in sorted(figures, key=lambda f: (f.page, f.caption_rect[1])):
        if fig.id in seen:
            continue
        seen.add(fig.id)
        unique.append(fig)
    return unique


def number_slug(number):
    return str(number).replace(".", "-")


def _inside(rect, outer, slack=0.0):
    cx = (rect[0] + rect[2]) / 2.0
    cy = (rect[1] + rect[3]) / 2.0
    return (outer[0] - slack <= cx <= outer[2] + slack
            and outer[1] - slack <= cy <= outer[3] + slack)


_TEXT_BAND_SLACK = 46.0


def _figure_region(page, caption_line, cap_rect, artwork_total):
    """Region of the artwork drawn above its caption."""
    top_bound = max(0.0, cap_rect[1] - 460.0)
    artwork = _artwork(page, cap_rect, top_bound)
    if not artwork:
        return None
    # reject a "caption" that merely precedes ordinary body text
    if not _caption_candidate(page, caption_line, cap_rect, artwork):
        return None
    box = _union(artwork)
    for line in page.lines:
        if not (top_bound <= line.rect[1] and line.rect[3] <= cap_rect[1] - 1):
            continue
        cx = (line.rect[0] + line.rect[2]) / 2.0
        cy = (line.rect[1] + line.rect[3]) / 2.0
        if (box[0] - 90 <= cx <= box[2] + 90
                and box[1] - 60 <= cy <= box[3] + 60):
            box = _union([box, line.rect])
    box = (max(0.0, box[0] - 4), max(top_bound, box[1] - 4),
           min(page.width, box[2] + 4), min(cap_rect[1] - 1, box[3] + 4))
    if box[2] - box[0] < 40 or box[3] - box[1] < 40:
        return None
    return box


def _caption_candidate(page, caption_line, cap_rect, artwork):
    """Text immediately above a caption must be figure labels, not prose."""
    box = _union(artwork)
    for line in page.lines:
        if line is caption_line:
            continue
        if not (box[3] - 2 <= line.rect[1] <= cap_rect[1] + 1):
            continue
        if line.rect[1] > cap_rect[3]:
            continue
        # a body sentence right above the caption means the caption is body text
        if len(line.text) > 160 and not _is_axis_text(line.text):
            return False
    return True


def _is_axis_text(text):
    return len(text) < 24


def _figure_region_above(page, caption_line, cap_rect):
    limit_bottom = page.height
    for line in page.lines:
        if line.rect[1] >= cap_rect[3] + 2:
            limit_bottom = min(limit_bottom, line.rect[1])
    bottom = min(limit_bottom, cap_rect[3] + 380)
    candidates = [
        d.rect for d in page.drawings
        if d.rect[1] >= cap_rect[3] - 1 and d.rect[3] <= bottom + 1
    ] + [img for img in page.images
         if img[1] >= cap_rect[3] - 1 and img[3] <= bottom + 1]
    if not candidates:
        return None
    box = _union(candidates)
    box = (max(0.0, box[0] - 22), cap_rect[3] + 1,
           min(page.width, box[2] + 22), min(page.height, box[3] + 20))
    if box[2] - box[0] < 40 or box[3] - box[1] < 40:
        return None
    return box


def _ocr_lines(page, number, clip, on_ocr):
    from .ocr_engine import lines_from_page

    on_ocr("running", f"第 {number} 页 OCR", "读取图像中的标签或正文")
    try:
        detections = lines_from_page(page, clip)
    except (ImportError, RuntimeError, ValueError, OSError) as exc:
        on_ocr("failed", f"第 {number} 页 OCR", f"无法提取文字（{type(exc).__name__}）")
        return []
    detections.sort(key=lambda item: (round(item[1][1], 1), item[1][0]))
    on_ocr("done", f"第 {number} 页 OCR", f"识别到 {len(detections)} 个可用文字区域")
    return [Line(number, i, text, rect, block=i) for i, (text, rect, _) in enumerate(detections, 1)]


def load_document(path, on_ocr=None):
    document = pymupdf.open(path)
    try:
        if document.page_count > config.MAX_PDF_PAGES:
            raise ValueError("PDF 页数超过限制 %d" % config.MAX_PDF_PAGES)
        pages = [_read_page(document.load_page(i), i + 1) for i in range(document.page_count)]
        remaining_ocr = 4
        scanned = set()
        if on_ocr:
            for page in pages:
                if remaining_ocr <= 0:
                    break
                if len(page.lines) >= 4 or not page.images:
                    continue
                page.lines = _ocr_lines(document[page.number - 1], page.number, None, on_ocr)
                scanned.add(page.number)
                remaining_ocr -= 1

        figures = _find_figures(pages)
        if on_ocr:
            for figure in figures:
                if remaining_ocr <= 0:
                    break
                if figure.page in scanned:
                    continue
                tick_lines = [line for line in figure.lines if re.fullmatch(
                    r"\s*[+-]?\d+(?:\.\d+)?%?\s*", line.text)]
                if len(tick_lines) >= 2 or not (figure.has_image or figure.drawings):
                    continue
                recognized = _ocr_lines(document[figure.page - 1], figure.page, figure.rect, on_ocr)
                figure.ocr_lines = [line for line in recognized if not any(
                    old.text == line.text and abs(old.rect[1] - line.rect[1]) < 8
                    for old in figure.lines
                )]
                remaining_ocr -= 1
    finally:
        document.close()
    return Document(path=str(path), page_count=len(pages), pages=pages, figures=figures)


def rect_normalized(rect, size):
    w, h = size
    if w <= 0 or h <= 0:
        return [0.0, 0.0, 0.0, 0.0]
    x0 = max(0.0, min(1.0, rect[0] / w))
    y0 = max(0.0, min(1.0, rect[1] / h))
    x1 = max(0.0, min(1.0, rect[2] / w))
    y1 = max(0.0, min(1.0, rect[3] / h))
    return [round(x0, 5), round(y0, 5), round(x1, 5), round(y1, 5)]
