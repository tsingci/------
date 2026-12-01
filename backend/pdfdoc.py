"""PDF reading with full provenance: page numbers, line numbers, boxes.

Everything the audit reports is anchored to one of these records, so the UI can
jump back to the exact place in the document.
"""

from __future__ import annotations

import re
import unicodedata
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

#: Max gap (points) at which two embedded image blocks still belong to one plate.
_IMAGE_CLUSTER_GAP = 4.0
#: A cluster is "wide" only if it reaches this far on both sides of the gutter.
_WIDE_REACH = 12.0
#: Caption wider than this fraction of the text width is treated as page-wide.
_WIDE_CAPTION_FRACTION = 0.72
#: Two captions whose chosen boxes overlap this much is a hard conflict.
_DUPLICATE_IOU = 0.85
#: Score below this is a low-confidence entry (offered to the AI fallback hook).
_LOW_CONFIDENCE = 0.62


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
    # --- whole-figure location metadata (additive; older callers ignore it) ---
    layout_type: str = "single-column"   # single-column | two-column | wide | mixed
    column: str = "full"                 # left | right | wide | full
    confidence: float = 1.0              # rule-based evidence score, 0..1
    candidates: list = field(default_factory=list)   # [{box, source, column, score, reasons}]
    review_reason: str = ""              # why this figure needs / needed review
    confirmation: str = "program_confirmed"  # program_confirmed | manual_review_required
    export_method: str = "render"        # render | embedded_image
    embedded_image: dict | None = None   # {xref, bbox, width, height, ext} when direct-exportable
    caption_form_review: str = ""        # unsupported caption form (needs review)


@dataclass
class Page:
    number: int
    width: float
    height: float
    lines: list
    drawings: list
    images: list
    drawings_raw: list = field(default_factory=list)
    #: raw ``get_image_info(xrefs=True)`` records (kept for direct image export)
    images_info: list = field(default_factory=list)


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
    images_info = []
    try:
        for info in page.get_image_info(xrefs=True):
            bbox = info.get("bbox")
            if not bbox:
                continue
            box = (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
            images.append(box)
            images_info.append({
                "xref": int(info.get("xref") or 0),
                "bbox": box,
                "width": int(info.get("width") or 0),
                "height": int(info.get("height") or 0),
                "has_mask": bool(info.get("has-mask")),
            })
    except Exception:
        pass
    return Page(page_no, float(width), float(height), lines, drawings, images,
                raw_drawings, images_info)


def _union(rects):
    xs0 = [r[0] for r in rects]
    ys0 = [r[1] for r in rects]
    xs1 = [r[2] for r in rects]
    ys1 = [r[3] for r in rects]
    return (min(xs0), min(ys0), max(xs1), max(ys1))


def _is_bare_caption_label(line):
    """``"Fig. 8."`` / ``"Fig. 9."`` printed alone, with the body beside/below."""
    match = CAPTION_RE.match(line.text or "")
    if not match:
        return False
    body = (match.group(4) or "").strip()
    return not body and (line.text or "").rstrip().endswith(".")


def _caption_head(lines, index, gutter=None):
    """Caption line text, including a body printed next to / below a bare label.

    Some journals set the label and the first words of the caption as two text
    runs on the same baseline (``"Fig. 8."`` at x=312, ``"Illustration ..."`` at
    x=344), or put a bare ``"Fig. 9."`` on its own line and wrap the description
    below it.  A bare label has no caption body and would otherwise be dropped.
    """
    line = lines[index]
    match = CAPTION_RE.match(line.text)
    if match and len((match.group(4) or "").strip()) >= 4:
        return line.text, line.rect
    for other in lines[index + 1:]:
        if other.rect[1] > line.rect[3] + 14:
            break
        if other.rect[1] < line.rect[1] - 2:
            continue
        if gutter is not None and ((other.rect[0] < gutter) != (line.rect[0] < gutter)):
            continue
        same_line = abs(other.rect[1] - line.rect[1]) <= 3
        if not same_line and other.rect[1] - line.rect[3] > 12:
            continue
        if not (line.rect[2] - 2 <= other.rect[0] <= line.rect[2] + 28
                or (same_line is False and other.rect[0] >= line.rect[0] - 2)):
            continue
        if CAPTION_RE.match(other.text) or TABLE_CAPTION_RE.match(other.text):
            continue
        text = line.text.rstrip() + " " + other.text.strip()
        rect = (line.rect[0], line.rect[1], max(line.rect[2], other.rect[2]),
                max(line.rect[3], other.rect[3]))
        return text, rect
    return line.text, line.rect


def _caption_from(lines, index, gutter=None):
    """Join a caption line with its immediate continuation lines.

    ``gutter`` (the inter-column split of a two-column page) keeps a caption in
    one column from absorbing the neighbouring column's text: on a two-column
    page the two captions and their continuation lines sit at the same heights,
    so a purely vertical join produces one fake full-width caption and loses the
    second figure.  A page-wide caption (one that itself spans both columns) is
    allowed to wrap across the gutter.
    """
    line = lines[index]
    head_text, head_rect = _caption_head(lines, index, gutter=gutter)
    text = head_text
    rect = head_rect
    first_centre = (rect[0] + rect[2]) / 2.0
    first_wide = (gutter is not None
                  and rect[0] < gutter - _WIDE_REACH
                  and rect[2] > gutter + _WIDE_REACH)
    # On a two-column page the two captions of a row sit at the SAME y.  A
    # purely vertical join would stop at (or absorb) the parallel caption in
    # the other column.  Restrict continuation lines to this caption's own
    # column first, then apply the ordinary vertical / new-caption rules.
    if gutter is not None and not first_wide:
        following = [cand for cand in lines[index + 1:]
                     if ((cand.rect[0] + cand.rect[2]) / 2.0 < gutter)
                     == (first_centre < gutter)]
    else:
        following = lines[index + 1:]
    for cand in following:
        if cand.rect[1] < line.rect[3] - 1:
            break
        if cand.rect[1] - line.rect[3] > 18:
            break
        if (CAPTION_RE.match(_caption_probe(cand.text))
                or TABLE_CAPTION_RE.match(_caption_probe(cand.text))):
            break
        if len(text) > 400:
            break
        text = text + " " + cand.text
        rect = (min(rect[0], cand.rect[0]), rect[1], max(rect[2], cand.rect[2]), cand.rect[3])
        line = cand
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
        for index, line, match, caption, cap_rect, location in _locate_page(page):
            m = match
            region = location["rect"]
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
            method, embedded, _ = _embedded_export(page, location)
            form_review = _caption_form_review(caption)
            if form_review:
                location["review_reason"] = (
                    (location.get("review_reason") or "") + " " + form_review).strip()
                location["confidence"] = min(location["confidence"], 0.40)
                location["confirmation"] = "manual_review_required"
            figures.append(Figure(
                id=fig_id, page=page.number,
                number=m.group(1),
                sub=(m.group(2) or m.group(3) or "").lower(),
                supplement=supplement,
                caption=caption, caption_rect=cap_rect, caption_line=line.number,
                rect=region, layout=location["layout"], drawings=fig_drawings,
                lines=fig_lines, has_image=has_image,
                layout_type=location["layout_type"],
                column=location["column"],
                confidence=location["confidence"],
                candidates=location["candidates"],
                review_reason=location.get("review_reason", ""),
                confirmation=location.get("confirmation", "program_confirmed"),
                export_method=method,
                embedded_image=embedded,
                caption_form_review=form_review,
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
_FIGURE_LOOKBACK = 460.0


def _figure_region(page, caption_line, cap_rect, artwork_total, layout=None):
    """Region of the artwork drawn above its caption.

    The legacy caller (single-column / pure-vector pages) grows the artwork
    union by a generous text slack so small axis labels stay inside the crop.
    On a mixed page that slack is dangerous: it can pull the *other* column's
    prose into a one-column figure.  When a real column layout is known, the
    growth is clipped to the caption's own column (a genuinely wide figure is
    still allowed both columns).
    """
    top_bound = max(0.0, cap_rect[1] - _FIGURE_LOOKBACK)
    artwork = _artwork(page, cap_rect, top_bound)
    if not artwork:
        return None
    # reject a "caption" that merely precedes ordinary body text
    if not _caption_candidate(page, caption_line, cap_rect, artwork):
        return None
    box = _union(artwork)
    column = _caption_column(cap_rect, layout) if (layout and layout.two_column) else None
    wide = column is None or column == "wide"
    for line in page.lines:
        if not (top_bound <= line.rect[1] and line.rect[3] <= cap_rect[1] - 1):
            continue
        cx = (line.rect[0] + line.rect[2]) / 2.0
        cy = (line.rect[1] + line.rect[3]) / 2.0
        if not wide:
            # never let a neighbouring column's text widen a column figure
            if column == "left" and cx > layout.gutter + 2:
                continue
            if column == "right" and cx < layout.gutter - 2:
                continue
        if (box[0] - 90 <= cx <= box[2] + 90
                and box[1] - 60 <= cy <= box[3] + 60):
            box = _union([box, line.rect])
    box = (max(0.0, box[0] - 4), max(top_bound, box[1] - 4),
           min(page.width, box[2] + 4), min(cap_rect[1] - 1, box[3] + 4))
    if not wide:
        # a column figure must stay on its own side of the gutter
        if column == "left":
            box = (box[0], box[1], min(box[2], layout.gutter + 2), box[3])
        else:
            box = (max(box[0], layout.gutter - 2), box[1], box[2], box[3])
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


# --------------------------------------------------------------------------- #
# column-aware whole-figure location
#
# The legacy ``_figure_region`` unions every artwork item above a caption across
# the whole page.  On a two-column page that makes two captions (one per column)
# share one full-width box -- the "串图" bug.  The code below keeps the legacy
# behaviour for single-column / pure-vector pages and adds a per-column decision
# for pages that really are two-column and carry embedded bitmap artwork.
# --------------------------------------------------------------------------- #

@dataclass
class ColumnLayout:
    two_column: bool
    gutter: float
    left: tuple            # (x0, x1)
    right: tuple           # (x0, x1)
    left_margin: float
    right_margin: float


@dataclass
class FigureCandidate:
    box: tuple
    source: str            # image-cluster | wide-image-cluster | artwork
    column: str            # left | right | wide | full
    score: float
    reasons: list
    image_blocks: list     # bboxes of embedded images inside the box
    xrefs: list            # xrefs of those images


#: A line wider than this fraction of the text width is page-wide furniture
#: (title, abstract, keywords, running head, a wide caption) rather than a
#: column body line.  Such lines bridge the gutter and must not take part in
#: the column-coverage histogram: on a first page with a full-width abstract
#: they would hide the real two-column body layout entirely.
_WIDE_LINE_FRACTION = 0.72
#: Fraction of the page height below which the body must show both columns
#: before a *front-matter fallback* is allowed.  Front matter (title/abstract)
#: lives in the top band; the actual body columns start below it.
_BODY_TOP_FRACTION = 0.30


def _column_profile(page, body):
    """Coverage histogram -> ``(two_column, gutter, peak, left, right)``."""
    width = page.width
    coverage = [0] * (int(width) + 2)
    for line in body:
        x_from = max(0, int(line.rect[0] + 1))
        x_to = min(int(width) + 1, int(line.rect[2] - 1))
        for x in range(x_from, x_to + 1):
            coverage[x] += 1
    peak = max(coverage) if coverage else 0
    low, high = int(0.36 * width), int(0.64 * width)
    gutter_x = min(range(low, high),
                   key=lambda x: (coverage[x], abs(x - width / 2.0)))
    # widen to the centre of the whole low run so the gutter is not a single point
    start = gutter_x
    while start > low and coverage[start - 1] <= coverage[gutter_x]:
        start -= 1
    end = gutter_x
    while end < high - 1 and coverage[end + 1] <= coverage[gutter_x]:
        end += 1
    gutter = (start + end) / 2.0
    left_lines = sum(1 for line in body if line.rect[2] <= gutter - 4)
    right_lines = sum(1 for line in body if line.rect[0] >= gutter + 4)
    two = (peak >= 4 and coverage[int(gutter)] <= max(1, 0.25 * peak)
           and left_lines >= 3 and right_lines >= 3)
    return two, gutter, peak, left_lines, right_lines


def _detect_columns(page):
    """Find a real two-column text layout and its gutter, or ``None``.

    A coverage histogram of *column body* lines across the page has a deep
    valley at the inter-column gutter of a two-column paper.  Requiring *both*
    sides to carry several full lines prevents a single-column page with one
    centred figure from being mistaken for two columns.

    Two safeguards make this work on mixed front pages (common in Chinese
    journals): the title, abstract, keywords and DOI are printed as one
    full-width band above the real two-column body.  Those page-wide lines
    would fill the histogram valley, so

    * lines wider than ``_WIDE_LINE_FRACTION`` of the text width are excluded
      from the histogram (they are cross-column furniture, not body columns);
    * if that still fails, the histogram is recomputed from the lower body
      band alone, which is where the actual two-column text starts.

    Margins are always taken from *all* text lines, so a page-wide caption or
    a full-width abstract still defines the true text width for wide figures.
    """
    width = page.width
    height = page.height
    xs0 = [line.rect[0] for line in page.lines]
    xs1 = [line.rect[2] for line in page.lines]
    if not xs0:
        return ColumnLayout(False, width / 2.0, (0.0, width / 2.0),
                            (width / 2.0, width), min(xs0 or [0.0]), max(xs1 or [width]))
    left_margin, right_margin = min(xs0), max(xs1)
    content_width = max(1.0, right_margin - left_margin)
    body = [line for line in page.lines
            if line.rect[1] < height - 45 and line.rect[3] > 45
            and (line.rect[2] - line.rect[0]) >= 0.28 * content_width]

    # 1) column body lines only: page-wide front matter / wide captions do not
    #    vote in the gutter histogram.
    column_body = [line for line in body
                   if (line.rect[2] - line.rect[0]) < _WIDE_LINE_FRACTION * content_width]
    two, gutter, _, _, _ = _column_profile(page, column_body)

    # 2) front-matter fallback: a first page whose title/abstract occupies the
    #    top band can still have ordinary narrow lines up there (author list,
    #    short centred headings).  Restrict to the lower body band, where a
    #    two-column article always prints its real columns.
    if not two:
        lower = [line for line in column_body
                 if line.rect[1] >= _BODY_TOP_FRACTION * height]
        if lower is not column_body and len(lower) >= 8:
            two, gutter, _, _, _ = _column_profile(page, lower)

    return ColumnLayout(two, gutter, (left_margin, gutter),
                        (gutter, right_margin), left_margin, right_margin)


def _cluster_rects(rects, gap=_IMAGE_CLUSTER_GAP):
    """Indices of transitively adjacent rectangles (edges within ``gap``)."""
    count = len(rects)
    parent = list(range(count))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for i in range(count):
        for j in range(i + 1, count):
            a, b = rects[i], rects[j]
            gap_x = max(a[0] - b[2], b[0] - a[2], 0.0)
            gap_y = max(a[1] - b[3], b[1] - a[3], 0.0)
            if gap_x <= gap and gap_y <= gap:
                root_a, root_b = find(i), find(j)
                if root_a != root_b:
                    parent[root_b] = root_a
    groups = {}
    for index in range(count):
        groups.setdefault(find(index), []).append(index)
    return list(groups.values())


#: Page furniture lives in these edge bands; a small bitmap there is a logo.
_FURNITURE_MARGIN = 45.0


def _is_page_furniture(rect, page):
    """A header/footer/logo band item must never inflate a figure candidate."""
    top_band = rect[1] < _FURNITURE_MARGIN
    bottom_band = rect[3] > page.height - _FURNITURE_MARGIN
    if not (top_band or bottom_band):
        return False
    width, height = rect[2] - rect[0], rect[3] - rect[1]
    # running text lines, thin rules and small logos in the margin
    return height <= 18 or width <= 120


def _is_table_rule(rect, page):
    """A long thin horizontal/vertical stroke is a table grid line, not art."""
    width, height = rect[2] - rect[0], rect[3] - rect[1]
    return ((width >= 0.45 * page.width and height <= 2.5)
            or (height >= 0.45 * page.height and width <= 2.5))


def _image_clusters(page, layout):
    """Group embedded image blocks into plates and label their column."""
    infos = [info for info in page.images_info
             if info["bbox"][2] - info["bbox"][0] > 1
             and info["bbox"][3] - info["bbox"][1] > 1
             and not _is_page_furniture(info["bbox"], page)
             and not _is_table_rule(info["bbox"], page)]
    clusters = []
    for group in _cluster_rects([info["bbox"] for info in infos]):
        members = [infos[index] for index in group]
        box = _union([info["bbox"] for info in members])
        crosses = box[0] < layout.gutter - _WIDE_REACH and box[2] > layout.gutter + _WIDE_REACH
        if crosses:
            column = "wide"
        elif (box[0] + box[2]) / 2.0 < layout.gutter:
            column = "left"
        else:
            column = "right"
        clusters.append({"box": box, "column": column, "members": members})
    return clusters


def _caption_column(cap_rect, layout):
    """The local column a caption belongs to (never guessed from caption width)."""
    centre = (cap_rect[0] + cap_rect[2]) / 2.0
    if cap_rect[0] < layout.gutter - _WIDE_REACH and cap_rect[2] > layout.gutter + _WIDE_REACH:
        return "wide"
    return "left" if centre < layout.gutter else "right"


def _is_wide_caption(cap_rect, layout):
    span = layout.right_margin - layout.left_margin
    return span > 0 and (cap_rect[2] - cap_rect[0]) >= _WIDE_CAPTION_FRACTION * span


def _band(page, cap_rect, above):
    """Vertical search window for artwork relative to a caption."""
    if not above:
        return max(0.0, cap_rect[1] - 460.0), cap_rect[1] - 1.0
    bottom = page.height
    for line in page.lines:
        if line.rect[1] >= cap_rect[3] + 2:
            bottom = min(bottom, line.rect[1])
    return cap_rect[3] + 1.0, min(bottom, cap_rect[3] + 380.0)


def _column_artwork(page, cap_rect, layout, column, above):
    """Legacy artwork (drawings + images) restricted to one column."""
    top, bottom = _band(page, cap_rect, above)
    out = []
    for rect in [d.rect for d in page.drawings] + list(page.images):
        if not (rect[3] <= bottom + 1 and rect[1] >= top - 1):
            continue
        if rect[2] - rect[0] <= 1 or rect[3] - rect[1] <= 1:
            continue
        if _is_page_furniture(rect, page) or _is_table_rule(rect, page):
            continue
        cx = (rect[0] + rect[2]) / 2.0
        if column == "left" and cx > layout.gutter + 2:
            continue
        if column == "right" and cx < layout.gutter - 2:
            continue
        out.append(rect)
    return out


def _pad_box(page, box, cap_rect, above):
    """Small margin, clipped to the page and to the caption's side."""
    if above:
        return (max(0.0, box[0] - 4), cap_rect[3] + 1,
                min(page.width, box[2] + 4), min(page.height, box[3] + 4))
    return (max(0.0, box[0] - 4), max(0.0, box[1] - 4),
            min(page.width, box[2] + 4), min(cap_rect[1] - 1, box[3] + 4))


def _iou(a, b):
    ix = min(a[2], b[2]) - max(a[0], b[0])
    iy = min(a[3], b[3]) - max(a[1], b[1])
    if ix <= 0 or iy <= 0:
        return 0.0
    inter = ix * iy
    area_a = max(1.0, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1.0, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / (area_a + area_b - inter)


def _two_column_candidates(page, cap_rect, layout, column, above, clusters):
    """Ordered candidates for one caption on a two-column page."""
    top, bottom = _band(page, cap_rect, above)
    in_band = [c for c in clusters
               if c["box"][3] <= bottom + 1 and c["box"][1] >= top - 1]
    candidates = []
    wide_caption = _is_wide_caption(cap_rect, layout)

    same = [c for c in in_band if c["column"] == column]
    if same:
        # Two same-column figures stacked in one column belong to two captions.
        # Keep only the cluster immediately adjacent to this caption, unless
        # the caption is page-wide (a wide plate may sit above a column figure).
        if not wide_caption and len(same) > 1 and not above:
            nearest_bottom = max(c["box"][3] for c in same)
            same = [c for c in same if nearest_bottom - c["box"][3] <= 8]
        box = _union([c["box"] for c in same])
        blocks = [m["bbox"] for c in same for m in c["members"]]
        xrefs = [m["xref"] for c in same for m in c["members"]]
        candidates.append(FigureCandidate(
            box=_pad_box(page, box, cap_rect, above),
            source="image-cluster", column=column, score=0.0,
            reasons=["图注与候选同栏", "相邻内嵌图片块已合并（%d 块）" % len(blocks)],
            image_blocks=blocks, xrefs=xrefs))

    wide = [c for c in in_band if c["column"] == "wide"]
    if wide:
        box = _union([c["box"] for c in wide])
        blocks = [m["bbox"] for c in wide for m in c["members"]]
        xrefs = [m["xref"] for c in wide for m in c["members"]]
        candidates.append(FigureCandidate(
            box=_pad_box(page, box, cap_rect, above),
            source="wide-image-cluster", column="wide", score=0.0,
            reasons=["候选跨过分栏间隙，判为跨栏宽图", "相邻内嵌图片块已合并（%d 块）" % len(blocks)],
            image_blocks=blocks, xrefs=xrefs))

    # Pure-vector figures (or a column with no bitmap) use column-filtered artwork.
    artwork = _column_artwork(page, cap_rect, layout, column, above)
    if artwork and not in_band:
        box = _union(artwork)
        candidates.append(FigureCandidate(
            box=_pad_box(page, box, cap_rect, above),
            source="artwork", column=column, score=0.0,
            reasons=["该栏无内嵌图片，采用同栏矢量绘图区域"],
            image_blocks=[], xrefs=[]))
    return candidates, wide_caption


def _score_candidate(candidate, cap_rect, layout, column, above, wide_caption,
                     other_captions):
    """Rule-based evidence score; reasons are written into the manifest."""
    box = candidate.box
    reasons = list(candidate.reasons)
    score = 0.30
    if candidate.column == "wide":
        score += 0.14
        reasons.append("跨栏宽图覆盖整页图形区域")
    elif candidate.column == column:
        score += 0.24
        reasons.append("图注与候选同栏")
    else:
        score -= 0.10
        reasons.append("候选栏与图注栏不一致")
    if candidate.source != "artwork":
        score += 0.14
        reasons.append("候选由页面上真实的内嵌图片块构成")
    if candidate.image_blocks:
        score += 0.08
    gap = (box[1] - cap_rect[3]) if above else (cap_rect[1] - box[3])
    if 0 <= gap <= 60:
        score += 0.12
        reasons.append("图形与图注纵向紧邻")
    elif gap > 60:
        score -= min(0.12, (gap - 60) / 1000.0)
        reasons.append("图形与图注纵向间隔偏大")
    if wide_caption and candidate.column != "wide":
        score -= 0.16
        reasons.append("图注横跨双栏但候选不是跨栏宽图")
    if column in ("left", "right") and candidate.column != "wide":
        # A caption confined to one column must not claim a box that reaches
        # far into the opposite column: that is the neighbour's prose/plate,
        # not this figure.  A genuinely page-wide plate is exempt (handled by
        # the wide-candidate rules above).
        if column == "left" and box[2] > layout.gutter + _WIDE_REACH:
            score -= 0.20
            reasons.append("候选框越过分栏间隙进入右栏，疑似并入邻栏正文")
        elif column == "right" and box[0] < layout.gutter - _WIDE_REACH:
            score -= 0.20
            reasons.append("候选框越过分栏间隙进入左栏，疑似并入邻栏正文")
    if candidate.column == "wide":
        # a wide plate is only credible when no second caption's *artwork*
        # (rather than a distant prose cross-reference) shares its band
        rivals = [cap for cap in other_captions
                  if _iou(cap[4], box) > 0.01
                  or (cap[4][1] >= box[1] - 8 and cap[4][1] <= box[3] + 8)]
        if rivals:
            score -= 0.30
            reasons.append("跨栏候选与同页另一条图注冲突（疑似吞掉邻图）")
        else:
            score += 0.10
            reasons.append("同页纵向区域内只有这一条图注，跨栏归属明确")
    for cap in other_captions:
        other_rect = cap[4]
        cx = (other_rect[0] + other_rect[2]) / 2.0
        cy = (other_rect[1] + other_rect[3]) / 2.0
        if box[0] < cx < box[2] and box[1] < cy < box[3]:
            score -= 0.28
            reasons.append("候选框覆盖了另一条图注")
    if box[2] - box[0] < 40 or box[3] - box[1] < 40:
        score -= 0.35
        reasons.append("候选框过小")
    return max(0.0, min(1.0, round(score, 4))), reasons


def _has_artwork_between(page, top, bottom, column=None, gutter=None):
    """Whether a vertical band actually contains graphics (not just prose).

    A cluster that spans both columns is *wide* artwork: it cannot anchor a
    caption confined to the left or right column, otherwise a distant prose
    cross-reference would claim the page-wide figure of another caption.
    """
    for info in page.images_info:
        r = info["bbox"]
        if not (r[3] <= bottom + 1 and r[1] >= top - 1):
            continue
        if _is_page_furniture(r, page) or _is_table_rule(r, page):
            continue
        crosses = (gutter is not None
                   and r[0] < gutter - _WIDE_REACH
                   and r[2] > gutter + _WIDE_REACH)
        if gutter is not None and column in ("left", "right"):
            if crosses:
                continue
            centre = (r[0] + r[2]) / 2.0
            if column == "left" and centre > gutter + 2:
                continue
            if column == "right" and centre < gutter - 2:
                continue
        return True
    for drawing in page.drawings:
        r = drawing.rect
        if r[3] - r[1] <= 1 or r[2] - r[0] <= 1:
            continue
        if not (r[3] <= bottom + 1 and r[1] >= top - 1):
            continue
        if _is_page_furniture(r, page) or _is_table_rule(r, page):
            continue
        crosses = (gutter is not None
                   and r[0] < gutter - _WIDE_REACH
                   and r[2] > gutter + _WIDE_REACH)
        if gutter is not None and column in ("left", "right"):
            if crosses:
                continue
            centre = (r[0] + r[2]) / 2.0
            if column == "left" and centre > gutter + 2:
                continue
            if column == "right" and centre < gutter - 2:
                continue
        return True
    return False


#: Full-width digits (图３), dash sub-numbering (图 1-1) and a caption that
#: restates itself in both languages are real layouts but need explicit review.
_FULLWIDTH_DIGIT_RE = re.compile(r"[０-９]")
_DASH_SUBNUMBER_RE = re.compile(
    r"^\s*(?:Fig(?:ure)?\.?|图)\s*[0-9０-９]+\s*[-–—]\s*[0-9０-９]+")
_BILINGUAL_CAPTION_RE = re.compile(
    r"(?:Fig(?:ure)?\.?|图)\s*[0-9０-９]+.{0,160}?(?:Fig(?:ure)?\.?|图)\s*[0-9０-９]+",
    re.IGNORECASE)


def _caption_probe(text):
    """NFKC-normalised text so ``图３`` / ``Ｆｉｇ．３`` still match the regex."""
    return unicodedata.normalize("NFKC", text or "")


def _caption_form_review(text):
    """Return a review reason for caption forms this locator does not support.

    Full-width digits are normalised for *matching*, but the figure number is
    still written from the normalised form and the sub-numbering / bilingual
    duplication cannot be resolved safely by rules alone, so those entries are
    explicitly flagged rather than silently mis-numbered.
    """
    reasons = []
    if _FULLWIDTH_DIGIT_RE.search(text or ""):
        reasons.append("图注含全角数字（已做 NFKC 归一化匹配，图号按半角记录）")
    if _DASH_SUBNUMBER_RE.match(_caption_probe(text)):
        reasons.append("图注使用「图 1-1」连字符子编号，当前规则未拆分子编号，需人工确认")
    if _BILINGUAL_CAPTION_RE.search(text or ""):
        reasons.append("同一行疑似中英重复图注，当前规则未拆分双语图注，需人工确认")
    return "；".join(reasons)


def _is_prose_mention(line_text):
    """``"Fig. 9 presents ..."`` / ``"Figure 2 shows ..."`` is body prose.

    Only the *first words* of the label line are inspected, so a long genuine
    caption ("Figure 2. Impact of loss and gain ... (A) ...") is never rejected.
    """
    match = CAPTION_RE.match(line_text or "")
    if not match:
        return False
    body = (match.group(4) or "").strip()
    return bool(re.match(
        r"(?:shows?|presents?|poses|indicates?|demonstrates?|suggests?|"
        r"reports?|displays?|compares?|illustrates?|is|are|was|were|can|may|"
        r"we|our|has|have|had|does|do|depicts?|reveals?)\b",
        body, re.IGNORECASE))


def _refine_two_column_captions(page, layout, captions):
    """Two-column-only cleanup that the legacy single-column path must not see.

    Three independent defects on the regression paper are handled here:

    * a bare ``"Fig. 9."`` label gets its body from the same/next line;
    * a prose sentence such as ``"Fig. 10. This poses ..."`` is not a caption;
    * two lines with the same figure number (a caption and a cross-reference)
      must not both become figures with the same id / identical box.
    """
    gutter = layout.gutter
    kept = []
    for item in captions:
        line = item[1]
        if _is_prose_mention(line.text) and not _is_bare_caption_label(line):
            continue
        kept.append(item)

    by_id = {}
    for item in kept:
        line, match, cap_rect = item[1], item[2], item[4]
        key = (match.group(1), (match.group(2) or match.group(3) or "").lower())
        column = _caption_column(cap_rect, layout)
        top, bottom = _band(page, cap_rect, False)
        anchored = _has_artwork_between(page, top, bottom, column, gutter)
        if not anchored:
            top, bottom = _band(page, cap_rect, True)
            anchored = _has_artwork_between(page, top, bottom, column, gutter)
        score = (1 if anchored else 0, 1 if _is_bare_caption_label(line) else 0,
                 0 if _is_prose_mention(line.text) else 1)
        previous = by_id.get(key)
        if previous is None or score > previous[0]:
            by_id[key] = (score, item)
    return [record[1] for record in by_id.values()]


def _tall_image_above_caption(page, caption_line, cap_rect):
    """Anchor a tall embedded figure whose top falls outside the legacy window."""
    if _is_prose_mention(caption_line.text):
        return None
    left, top, right, _ = cap_rect
    candidates = []
    for image in page.images:
        x0, y0, x1, y1 = image
        width = x1 - x0
        overlap = min(right, x1) - max(left, x0)
        if not (y0 < top - _FIGURE_LOOKBACK and 0 <= top - y1 <= 20
                and width >= 0.5 * page.width and overlap >= 0.75 * width):
            continue
        # Body text between the image and caption breaks the association.
        if any(line is not caption_line and len(line.text.strip()) > 24
               and y1 + 1 <= line.rect[1] < top - 1
               and min(x1, line.rect[2]) > max(x0, line.rect[0])
               for line in page.lines):
            continue
        candidates.append(image)
    return candidates[0] if len(candidates) == 1 else None


def _locate_page(page):
    """Locate every caption on one page, jointly, with columns and candidates.

    Returns a list of ``(index, line, match, caption, cap_rect, location)`` where
    ``location`` is a dict with region/layout/metadata.  Captions that cannot be
    anchored are simply absent (the CLI reports them as review candidates).
    """
    layout = _detect_columns(page)
    two_column = layout.two_column
    gutter = layout.gutter if two_column else None
    captions = []
    for index, line in enumerate(page.lines):
        match = CAPTION_RE.match(_caption_probe(line.text))
        if not match:
            continue
        caption, cap_rect = _caption_from(page.lines, index, gutter=gutter)
        cap_match = CAPTION_RE.match(_caption_probe(caption))
        body = (cap_match.group(4) or "").strip() if cap_match else ""
        # The original acceptance rule is kept verbatim for single-column
        # papers: the audit pipeline (checks/chartread/architecture_rules/...)
        # depends on the exact same figure set as before.
        if len(body) < 4 or len(line.text) > 400:
            continue
        captions.append((index, line, match, caption, cap_rect))

    if two_column:
        captions = _refine_two_column_captions(page, layout, captions)

    clusters = _image_clusters(page, layout) if two_column else []
    located = []
    for item in captions:
        index, line, match, caption, cap_rect = item
        others = [cap for cap in captions if cap is not item]
        if two_column and clusters:
            column = _caption_column(cap_rect, layout)
            for above in (False, True):
                candidates, wide = _two_column_candidates(
                    page, cap_rect, layout, column, above, clusters)
                if not candidates:
                    continue
                for candidate in candidates:
                    candidate.score, candidate.reasons = _score_candidate(
                        candidate, cap_rect, layout, column, above, wide, others)
                candidates.sort(key=lambda c: c.score, reverse=True)
                chosen = candidates[0]
                located.append((index, line, match, caption, cap_rect, {
                    "rect": chosen.box,
                    "layout": "caption-above" if above else "caption-below",
                    "layout_type": "mixed" if len(captions) > 1 else "wide"
                                  if chosen.column == "wide" else "two-column",
                    "column": column,
                    "confidence": chosen.score,
                    "candidates": [_candidate_record(c) for c in candidates],
                    "image_blocks": chosen.image_blocks,
                    "xrefs": chosen.xrefs,
                }))
                break
        else:
            # Legacy single-column / pure-vector path.  ``layout`` is passed so
            # that on a mixed (front-matter + two-column) page the artwork union
            # cannot grow across the gutter into the neighbouring column's text.
            region = _figure_region(page, line, cap_rect, len(page.drawings),
                                    layout=layout)
            figure_layout = "caption-below"
            source = "artwork"
            reasons = ["单栏版面，沿用原有图形区域搜索"]
            if layout.two_column:
                reasons.append("混合版面：图形区域按图注所属栏裁剪，避免并入邻栏正文")
            if region is None:
                region = _tall_image_above_caption(page, line, cap_rect)
                if region:
                    source = "tall-embedded-image"
                    reasons = ["贴近图注的唯一宽幅内嵌图，使用其完整边界"]
            if region is None:
                region = _figure_region_above(page, line, cap_rect)
                figure_layout = "caption-above" if region else "unknown"
            if region is None:
                continue
            score = 0.90
            located.append((index, line, match, caption, cap_rect, {
                "rect": region,
                "layout": figure_layout,
                "layout_type": "single-column",
                "column": "full",
                "confidence": score,
                "candidates": [{
                    "box": [round(v, 2) for v in region], "source": source,
                    "column": "full", "score": score, "reasons": reasons,
                    "image_blocks": [], "xrefs": [],
                }],
                "image_blocks": [],
                "xrefs": [],
            }))

    _resolve_conflicts(located, layout)
    return located


def _candidate_record(candidate):
    return {
        "box": [round(v, 2) for v in candidate.box],
        "source": candidate.source,
        "column": candidate.column,
        "score": candidate.score,
        "reasons": list(candidate.reasons),
        "image_blocks": [[round(v, 2) for v in b] for b in candidate.image_blocks],
        "xrefs": list(candidate.xrefs),
    }


def _resolve_conflicts(located, layout):
    """Hard checks: duplicate boxes and a box swallowing a neighbour's artwork."""
    for i, first in enumerate(located):
        first_loc = first[5]
        for second in located[i + 1:]:
            second_loc = second[5]
            if _iou(first_loc["rect"], second_loc["rect"]) > _DUPLICATE_IOU:
                for loc in (first_loc, second_loc):
                    loc["confidence"] = min(loc["confidence"], 0.30)
                    loc["review_reason"] = (
                        "两条图注选中了几乎相同的裁剪框（IoU>%.2f），疑似双栏串图；"
                        "已保留区域渲染结果但标记为待复核。" % _DUPLICATE_IOU)
    for item in located:
        loc = item[5]
        if loc["confidence"] < _LOW_CONFIDENCE and not loc.get("review_reason"):
            loc["review_reason"] = (
                "候选证据不足（置信度 %.2f < %.2f），未自动确认图框归属。"
                % (loc["confidence"], _LOW_CONFIDENCE))
        loc["confirmation"] = ("manual_review_required"
                               if loc.get("review_reason") else "program_confirmed")


def _embedded_export(page, location, document=None):
    """Decide whether the figure is *only* one embedded image with no overlay.

    A direct pixel export is safe only when one embedded image covers (almost)
    the whole confirmed figure box and no vector drawing, text line or second
    image is drawn on top of / inside that box.  Otherwise the PDF region must
    be rendered so labels, arrows and legends are not lost.
    """
    box = location["rect"]
    candidates = [info for info in page.images_info
                  if _inside(info["bbox"], box, slack=1.0)]
    if len(candidates) != 1:
        return "render", None, "图框内嵌图片数量为 %d（不是单个完整内嵌图）" % len(candidates)
    info = candidates[0]
    if info["xref"] <= 0 or info["width"] < 2 or info["height"] < 2:
        return "render", None, "内嵌图片缺少可用的 xref 或尺寸"
    bbox = info["bbox"]
    box_area = max(1.0, (box[2] - box[0]) * (box[3] - box[1]))
    img_area = max(1.0, (bbox[2] - bbox[0]) * (bbox[3] - bbox[1]))
    if img_area / box_area < 0.85:
        return "render", None, "单个内嵌图片未覆盖图框主体（面积占比 %.2f）" % (img_area / box_area)
    overlays = []
    for drawing in page.drawings:
        d = drawing.rect
        if d[2] - d[0] <= 1 or d[3] - d[1] <= 1:
            continue
        if _is_page_furniture(d, page) or _is_table_rule(d, page):
            continue
        if min(d[2], box[2]) - max(d[0], box[0]) > 1 and min(d[3], box[3]) - max(d[1], box[1]) > 1:
            overlays.append("矢量绘图")
            break
    for line in page.lines:
        r = line.rect
        if _is_page_furniture(r, page):
            continue
        if min(r[2], box[2]) - max(r[0], box[0]) > 1 and min(r[3], box[3]) - max(r[1], box[1]) > 1:
            overlays.append("文字层")
            break
    if overlays:
        return "render", None, "图框内存在外叠元素（%s），不能只导出内嵌像素" % "、".join(overlays)
    return "embedded_image", {
        "xref": info["xref"],
        "bbox": [round(v, 2) for v in bbox],
        "width": info["width"],
        "height": info["height"],
        "ext": None,
    }, ""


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
