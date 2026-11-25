"""Trace simple, explicitly labelled architecture arrows back to a PDF."""

from __future__ import annotations

from math import hypot
import re

import pymupdf

from .pdfdoc import rect_normalized


_ARCHITECTURE = re.compile(r"architecture|flow\s*chart|flow\s*diagram|流程图|架构图|系统架构", re.I)
_ARROW_VERB = r"(?:->|→|calls?|access(?:es)?|connects?\s+to|sends?\s+data\s+to|调用|访问|连接)"
_FIGURE_NUMBER = r"(?:Fig(?:ure)?\.?|图)\s*%s(?![\d.])"


def _valid_node_label(raw):
    label = " ".join(raw.split())
    return label if 1 <= len(label) <= 48 and any(char.isalpha() for char in label) else ""


def _node_boxes(page, region, paths):
    nodes = {}
    for path in paths:
        for item in path["items"]:
            if item[0] != "re":
                continue
            box = pymupdf.Rect(item[1])
            if not (region.contains(box) and 38 <= box.width <= 260 and 14 <= box.height <= 100):
                continue
            label = _valid_node_label(page.get_text(clip=box))
            if label:
                nodes.setdefault(label, box)
    return nodes


def _near_box(point, node):
    x = max(node.x0 - point.x, point.x - node.x1, 0)
    y = max(node.y0 - point.y, point.y - node.y1, 0)
    return hypot(x, y) <= 3


def _touching_node(point, nodes):
    matches = [name for name, box in nodes.items() if _near_box(point, box)]
    return matches[0] if len(matches) == 1 else None


def _points_to(start, tip, fragments):
    a, b = tip.x - start.x, tip.y - start.y
    length = hypot(a, b)
    wings = set()
    for left, right in fragments:
        for join, wing in ((left, right), (right, left)):
            if join.distance_to(tip) > 2.2:
                continue
            dx, dy = wing.x - tip.x, wing.y - tip.y
            if not (2.2 <= hypot(dx, dy) <= 18):
                continue
            overlap = (a * dx + b * dy) / length
            side = (a * dy - b * dx) / length
            if overlap < -1.0 and abs(side) >= 1.5:
                wings.add(side > 0)
    return len(wings) == 2


def _read_edges(nodes, region, paths):
    segments = [(item[1], item[2]) for path in paths for item in path["items"] if item[0] == "l"
                and region.contains(item[1]) and region.contains(item[2])]
    fragments = [(a, b) for a, b in segments if 2.2 <= a.distance_to(b) <= 18]
    edges = {}
    for first, second in segments:
        if first.distance_to(second) < 16:
            continue
        for start, tip in ((first, second), (second, first)):
            source, target = _touching_node(start, nodes), _touching_node(tip, nodes)
            if not source or not target or source == target or not _points_to(start, tip, fragments):
                continue
            edges[(source, target)] = (
                min(start.x, tip.x) - 5, min(start.y, tip.y) - 5,
                max(start.x, tip.x) + 5, max(start.y, tip.y) + 5,
            )
    return edges


def _claims(document, figure, names):
    choices = "|".join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    nodes = {name.casefold(): name for name in names}
    expression = r"(?=(" + choices + r")\s*(?:directly\s+)?"+ _ARROW_VERB + r"\s*(?:the\s+)?(" + choices + r"))"
    pairs = re.compile(expression, re.I)
    citation = re.compile(_FIGURE_NUMBER % re.escape(figure.number), re.I)
    claims = []
    for line in document.all_lines():
        if citation.search(line.text) is None and not (
            line.page == figure.page and figure.caption_rect[3] < line.rect[1] <= figure.caption_rect[3] + 180
        ):
            continue
        for match in pairs.finditer(line.text):
            claims.append(((nodes[match[1].casefold()], nodes[match[2].casefold()]), line))
    return claims


def compare_architecture(document, figure):
    """Return supported two-way comparisons or None for ambiguous diagrams."""
    if not _ARCHITECTURE.search(figure.caption):
        return None
    region = pymupdf.Rect(figure.rect)
    with pymupdf.open(document.path) as pdf:
        page = pdf[figure.page - 1]
        paths = page.get_drawings()
        nodes = _node_boxes(page, region, paths)
        if len(nodes) < 2:
            return None
        edges = _read_edges(nodes, region, paths)
    if not edges:
        return None
    claims = _claims(document, figure, nodes)
    if not claims:
        return None

    evidence = []
    conflicts = []
    for claimed, line in claims:
        if claimed in edges:
            observed = claimed
        else:
            alternatives = [edge for edge in edges if edge[0] == claimed[0] or edge == claimed[::-1]]
            if len(alternatives) != 1:
                return None
            observed = alternatives[0]
            conflicts.append("正文写 %s → %s，图上读到 %s → %s。" % (*claimed, *observed))
        item = document.page(line.page)
        chart = document.page(figure.page)
        refs = [
            {"page": line.page, "line": line.number, "label": "正文原句",
             "rect": rect_normalized(line.rect, (item.width, item.height))},
            {"page": figure.page, "label": "图中箭头 %s → %s" % observed,
             "rect": rect_normalized(edges[observed], (chart.width, chart.height))},
        ]
        evidence.extend(ref for ref in refs if ref not in evidence)

    summary = " ".join(conflicts) or "图和正文一致，已核对：" + "、".join(
        "%s → %s" % edge for edge, _ in claims) + "。"
    return {"status": "fail" if conflicts else "pass", "summary": summary,
            "pdf": evidence, "checks": ["图中方框标签", "箭头起点与终点", "正文对应连接"],
            "details": {"source_scope": "仅检查论文图与正文，未核实实际部署或日志。"}}
