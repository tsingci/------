"""Extract checkable claims from body text, each keeping its page and line."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .util import nfkc, parse_number

FIGURE_REF_RE = re.compile(
    r"(?:Fig(?:ure)?\.?|图)\s*([0-9]+(?:\.[0-9]+)?)\s*(?:\(?([a-zA-Z])\)?)?",
    re.IGNORECASE,
)

_COMPARATIVES = {
    "higher": "greater", "greater": "greater", "larger": "greater", "more": "greater",
    "better": "greater", "above": "greater", "exceeds": "greater", "exceed": "greater",
    "lower": "less", "smaller": "less", "less": "less", "worse": "less",
    "fewer": "less", "below": "less",
    "高": "greater", "大": "greater", "多": "greater", "强": "greater",
    "低": "less", "小": "less", "少": "less", "弱": "less",
}

_DIRECTIONAL_RE = re.compile(
    r"([A-Za-z][A-Za-z0-9_\-]{0,24}|[\u4e00-\u9fff]{1,8}?)"
    r"\s*(?:的[\u4e00-\u9fff]{0,8})?\s*"
    r"(?:is|are|was|were|is\s+still|remains?)?\s*"
    r"(higher|greater|larger|more|better|lower|smaller|less|worse|fewer|above|below"
    r"|exceeds?|高于|低于|大于|小于|高于|高于)\s*"
    r"(?:than|compared\s+with|compared\s+to|比|较)?\s*"
    r"([A-Za-z][A-Za-z0-9_\-]{0,24}|[\u4e00-\u9fff]{1,8})",
    re.IGNORECASE,
)

_CJK_DIRECTIONAL_RE = re.compile(
    r"([\u4e00-\u9fffA-Za-z0-9_\-]{1,12}?)\s*(?:比|较|相比)\s*"
    r"([\u4e00-\u9fffA-Za-z0-9_\-]{1,12}?)\s*(高|低|大|小|多|少|强|弱)"
)

_DELTA_RE = re.compile(
    r"(?:by|increased?\s+by|higher\s+by|greater\s+by)\s*"
    r"([0-9]+(?:\.[0-9]+)?)\s*(percentage\s*points?|%|percent|pp)?",
    re.IGNORECASE,
)
_CJK_DELTA_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(个百分点|%)?")

_VALUE_RE = re.compile(
    r"([A-Za-z][A-Za-z0-9_\-]{0,24}|[\u4e00-\u9fff]{1,8})\s*"
    r"(?:'s)?\s*(?:accuracy|value|score|rate|time|speed|performance|结果|数值|准确率|值)?\s*"
    r"(?:is|was|of|为|是|=|:|：)\s*"
    r"([0-9]+(?:\.[0-9]+)?)\s*(%|％|percentage\s*points?|ms|s|seconds?)?",
    re.IGNORECASE,
)

_SKIP_ENTITY = {
    "figure", "fig", "table", "the", "this", "that", "these", "those", "it", "we",
    "our", "result", "results", "value", "values", "it", "in", "of", "and", "which",
    "图", "表", "这", "该", "结果", "数值", "其", "分别",
}


@dataclass
class Claim:
    id: str
    kind: str                  # direction | delta | value
    text: str                  # the sentence
    page: int
    line: int
    rect: tuple
    figure_ref: str | None = None
    sub_ref: str = ""
    subject: str | None = None
    obj: str | None = None
    relation: str | None = None      # greater | less
    delta: float | None = None
    delta_unit: str | None = None
    value: float | None = None
    value_unit: str | None = None
    entities: list = field(default_factory=list)

    def to_dict(self):
        return {
            "id": self.id, "kind": self.kind, "text": self.text,
            "page": self.page, "line": self.line,
            "figure_ref": self.figure_ref, "subject": self.subject,
            "obj": self.obj, "relation": self.relation,
            "delta": self.delta, "delta_unit": self.delta_unit,
            "value": self.value,
        }


def _clean_entity(text):
    if not text:
        return None
    value = nfkc(text).strip(" .,;:()[]")
    if not value:
        return None
    if value.casefold() in _SKIP_ENTITY:
        return None
    if len(value) > 32:
        return None
    return value


def _sentences(lines):
    """Yield (sentence, page, line_number, rect) walking the reading order."""
    buffer = ""
    rect = None
    page = None
    first_line = None
    for line in lines:
        text = line.text.strip()
        if not text:
            continue
        if rect is None:
            page, first_line, rect = line.page, line.number, line.rect
        else:
            rect = (min(rect[0], line.rect[0]), min(rect[1], line.rect[1]),
                    max(rect[2], line.rect[2]), max(rect[3], line.rect[3]))
        buffer = (buffer + " " + text).strip() if buffer else text
        parts = re.split(r"(?<=[.!?。！？])\s*", buffer)
        if len(parts) > 1:
            for part in parts[:-1]:
                part = part.strip()
                if part:
                    yield part, page, first_line, rect
            buffer = parts[-1].strip()
            rect = None
        if len(buffer) > 1200:
            yield buffer, page, first_line, rect
            buffer = ""
            rect = None
    if buffer.strip():
        yield buffer.strip(), page, first_line, rect


def extract_claims(document, exclude_rects):
    """All checkable claims, ignoring captions and figure-internal labels."""
    claims = []
    counter = 0
    for sentence, page, line_no, rect in _sentences(document.all_lines()):
        if rect is None or page is None:
            continue
        if any(_inside(rect, r) for r in exclude_rects):
            continue
        if len(sentence) < 8:
            continue
        refs = list(FIGURE_REF_RE.finditer(sentence))
        if not refs:
            continue
        if _looks_like_caption(sentence):
            continue
        ref = refs[0]
        figure_ref = ref.group(1)
        sub = (ref.group(2) or "").lower()

        dir_match = _DIRECTIONAL_RE.search(sentence)
        cjk_match = _CJK_DIRECTIONAL_RE.search(sentence)
        if dir_match and _valid_pair(dir_match.group(1), dir_match.group(3)):
            subject = _clean_entity(dir_match.group(1))
            obj = _clean_entity(dir_match.group(3))
            relation = _COMPARATIVES.get(dir_match.group(2).casefold())
        elif cjk_match and _valid_pair(cjk_match.group(1), cjk_match.group(2)):
            subject = _clean_entity(cjk_match.group(1))
            obj = _clean_entity(cjk_match.group(2))
            relation = _COMPARATIVES.get(cjk_match.group(3))
            if relation is None:
                relation = "greater" if cjk_match.group(3) in "高大多少强" else "less"
        else:
            subject = obj = relation = None

        if subject and obj and relation:
            counter += 1
            claim = Claim(
                id="c%d" % counter, kind="direction", text=sentence,
                page=page, line=line_no, rect=rect,
                figure_ref=figure_ref, sub_ref=sub,
                subject=subject, obj=obj, relation=relation,
                entities=[subject, obj],
            )
            delta, delta_unit = _find_delta(sentence)
            if delta is not None:
                claim.kind = "delta"
                claim.delta, claim.delta_unit = delta, delta_unit
            claims.append(claim)
            continue

        value_claims = _value_claims(sentence, page, line_no, rect, figure_ref, sub)
        if value_claims:
            claims.extend(value_claims)
    return claims


def _valid_pair(subject, obj):
    if not subject or not obj:
        return False
    a = nfkc(subject).strip().casefold()
    b = nfkc(obj).strip().casefold()
    if not a or not b or a == b:
        return False
    if a in _SKIP_ENTITY or b in _SKIP_ENTITY:
        return False
    return True


def _find_delta(sentence):
    m = _DELTA_RE.search(sentence)
    if m:
        unit = (m.group(2) or "").strip().casefold()
        if unit in ("percentage point", "percentage points", "pp"):
            return float(m.group(1)), "pp"
        if unit in ("%", "percent"):
            return float(m.group(1)), "%"
        return None, None
    m = _CJK_DELTA_RE.search(sentence)
    if m:
        unit = (m.group(2) or "").strip()
        if unit == "个百分点":
            return float(m.group(1)), "pp"
        if unit == "%":
            return float(m.group(1)), "%"
    return None, None


def _value_claims(sentence, page, line_no, rect, figure_ref, sub):
    out = []
    seen = set()
    for m in _VALUE_RE.finditer(sentence):
        label = _clean_entity(m.group(1))
        if not label:
            continue
        value = parse_number(m.group(2))
        if value is None:
            continue
        unit = (m.group(3) or "").strip()
        key = (label, value)
        if key in seen:
            continue
        seen.add(key)
        out.append(Claim(
            id="", kind="value", text=sentence, page=page, line=line_no, rect=rect,
            figure_ref=figure_ref, sub_ref=sub, subject=label,
            value=value, value_unit=unit or None, entities=[label],
        ))
    return out


def _looks_like_caption(text):
    body = FIGURE_REF_RE.sub("", text).strip(" .:：、-—")
    if not body:
        return True
    return False


def _inside(rect, outer):
    cx = (rect[0] + rect[2]) / 2.0
    cy = (rect[1] + rect[3]) / 2.0
    return outer[0] <= cx <= outer[2] and outer[1] <= cy <= outer[3]
