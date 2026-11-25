"""The audit rules.

Each rule produces findings with three kinds of evidence: a PDF rectangle, the
source-table cell range, and (when a sentence is involved) a line reference.
Nothing is reported as fact unless it can be traced back to one of those.
"""

from __future__ import annotations

import re

from . import architecture_rules, chartread, panels, profiles, sources
from .pdfdoc import rect_normalized
from .util import (a1_range, fmt_num, label_mentioned, nfkc, normalize_label,
                   normalize_unit, parse_number, to_jsonable, tolerance,
                   unit_factor)

CREATE_RE = "create"


class FindingBuilder:
    def __init__(self):
        self.items = []
        self._counter = 0
        self._seen = set()

    def add(self, title, kind, status, summary, pdf=None, src=None, details=None,
            checks=None, options=None, dedupe_key=None):
        if dedupe_key is not None:
            if dedupe_key in self._seen:
                return None
            self._seen.add(dedupe_key)
        self._counter += 1
        finding = {
            "id": "f%03d" % self._counter,
            "title": title,
            "kind": kind,
            "status": status,
            "summary": summary,
            "pdf": pdf or [],
            "source": src or [],
        }
        if details:
            finding["details"] = details
        if checks:
            finding["checks"] = checks
        if options:
            finding["options"] = options
        self.items.append(to_jsonable(finding))
        return finding["id"]


_META_LABEL_RE = re.compile(
    r"^\s*(?:n\s*=|p\s*[<>=]|ns$|time$|replicate|pot-hoc|t0$|t60$|\u56fe|figure|table)",
    re.IGNORECASE,
)


def _is_meta_label(text):
    """Header cells that describe the experiment, not a plotted series."""
    if not isinstance(text, str):
        return True
    value = nfkc(text).strip()
    if not value:
        return True
    if len(value) > 40:
        return True
    if _META_LABEL_RE.match(value):
        return True
    if re.fullmatch(r"[\s0-9.,%+\-]+", value):
        return True
    return False


def tables_for_figure(headers, figure_number):
    """Prefer the worksheet that names this figure; otherwise use them all."""
    named = []
    for header in headers:
        name = header.table.name or ""
        if re.search(r"(?:figure|fig|图)\s*0*%s(?![0-9])" % re.escape(str(figure_number)),
                     name, re.IGNORECASE):
            named.append(header)
    return named or list(headers)


def _pdf_ref(document, page_number, rect, label, line=None):
    page = document.page(page_number)
    size = (page.width, page.height) if page else (1.0, 1.0)
    ref = {
        "page": int(page_number),
        "rect": rect_normalized(rect, size),
        "label": label,
    }
    if line:
        ref["line"] = int(line)
    return ref


def _source_ref(location):
    return {
        "sheet": location.get("sheet"),
        "range": location.get("range"),
        "label": location.get("label"),
    }


def _bar_rect(chart, bar):
    return bar.rect


def run_audit(document, tables, provider=None, mode="manual", mapping=None,
              pdf_sha256=None):
    """Build every finding for one document. Returns (findings, events, meta)."""
    builder = FindingBuilder()
    events = []
    meta = {"charts": [], "claims": []}

    def note(actor, state, title, detail=None, finding_id=None):
        events.append({"actor": actor, "state": state, "title": title,
                       "detail": detail, "finding_id": finding_id})

    note("program", "done", "读取 PDF 完成",
         "共 %d 页，识别到 %d 张带图注的图" % (document.page_count, len(document.figures)))

    headers = sources.detect_headers(tables) if tables else []
    if tables:
        note("program", "done", "读取源表完成",
             "工作表：%s" % "、".join(t.name for t in tables))

    claims = []
    try:
        from . import statements
        claims = statements.extract_claims(document, [f.rect for f in document.figures])
    except Exception as exc:  # pragma: no cover - defensive
        note("program", "failed", "正文结论提取失败", str(exc))
    if claims:
        note("program", "done", "提取正文可核对说法",
             "共 %d 条，含图号引用" % len(claims))

    numeric_figures = set()

    # ---- per-figure checks ------------------------------------------------
    for figure in document.figures:
        structure = architecture_rules.compare_architecture(document, figure)
        if structure:
            title = "图 %s：架构箭头与正文核对" % figure_label(figure)
            result_id = builder.add(title=title, kind="structure", **structure)
            note("program", "done", title, structure["summary"], result_id)
            continue
        page_obj = document.page(figure.page)
        model = None
        is_bar = False
        if page_obj is not None:
            try:
                model = chartread.read_chart(document, page_obj, figure)
            except Exception as exc:  # pragma: no cover - defensive
                note("program", "failed", "读取图形失败",
                     "%s：%s" % (figure.id, exc), None)
                model = None
            is_bar = model is not None and bool(model.bars)

        panel_list = []
        if page_obj is not None:
            try:
                panel_list = panels.build_panels(page_obj, figure.rect)
            except Exception:
                panel_list = []

        matched = None
        try:
            matched = profiles.match(mapping or [], pdf_sha256, figure)
        except Exception:
            matched = None

        if matched is not None:
            meta["charts"].append({"figure": figure, "model": model,
                                   "panels": panel_list, "profile": matched})
            _profile_findings(builder, note, document, figure, page_obj,
                              matched, headers, claims)
            numeric_figures.add(str(figure.number))
            continue

        if len(panel_list) >= 2:
            meta["charts"].append({"figure": figure, "model": model,
                                   "panels": panel_list, "composite": True})
            _composite_findings(builder, note, document, figure, panel_list,
                                headers, claims)
            continue

        if is_bar:
            meta["charts"].append({"figure": figure, "model": model,
                                   "panels": panel_list})
            note("program", "done", "读取图 %s 的柱子与刻度" % figure.number,
                 "刻度 %s；组别 %s" % (
                     "、".join(model.tick_labels[:8]) or "无",
                     "、".join(model.bar_labels()[:8]) or "无"),
                 None)
            _bar_findings(builder, note, document, figure, model, headers, claims)
            if model is not None and model.y_axis is not None and model.bars:
                numeric_figures.add(str(figure.number))
        else:
            _structure_findings(builder, note, document, figure, claims, headers)

    # ---- claims that never matched a figure ------------------------------
    if claims and not document.figures:
        note("program", "review", "未识别到带图注的图",
             "正文引用了图号，但没有找到可定位的图注区域")

    _unverified_claims(builder, note, document, claims, numeric_figures)

    findings = builder.items
    return findings, events, {"charts": meta["charts"], "claims": claims}


def _unverified_claims(builder, note, document, claims, numeric_figures):
    """Sentences that cite a figure whose numbers could not be read."""
    for claim in claims:
        if claim.figure_ref in numeric_figures:
            continue
        if claim.figure_ref not in {str(f.number) for f in document.figures}:
            continue
        builder.add(
            title="正文结论未能与图 %s 核对" % claim.figure_ref,
            kind="unverified_claim", status="review",
            summary="正文说「%s」，但引用的图 %s 的数值无法在不使用 OCR 的前提下独立读取，"
                    "因此这句结论既未被证实，也未被否定。" % (
                        claim.text.strip()[:160], claim.figure_ref),
            pdf=[_pdf_ref(document, claim.page, claim.rect,
                          "正文原句（第 %d 行）" % claim.line, claim.line)],
            details={"claim": claim.to_dict()},
            checks=["正文原句定位", "图 %s 的数值读取（未完成）" % claim.figure_ref],
            options=[{"id": "unverified_ocr", "label": "接入 OCR 后重查"},
                     {"id": "unverified_map", "label": "提供子图 ROI 与源表列"},
                     {"id": "unverified_skip", "label": "本轮跳过"}],
        )
        note("program", "review", "正文结论待复核", claim.text.strip()[:120], None)


def _bar_findings(builder, note, document, figure, model, headers, claims):
    caption = figure.caption
    y_axis = model.y_axis
    headers = tables_for_figure(headers, figure.number)
    unit = y_axis.unit if y_axis else None
    axis_name = (y_axis.name if y_axis else "") or ""

    # 1. uncalibrated figures are reported once, without numeric claims ----
    if y_axis is None or y_axis.scale is None:
        # Without a calibrated axis no bar value exists, so no numeric claim may
        # be made.  Say exactly that and keep the rest of the figure untested.
        builder.add(
            title="图 %s：未找到可标定的数值轴" % figure.number,
            kind="read_quality", status="review",
            summary="该图没有可读的刻度与数值轴，可能是示意图、流程图或刻度为矢量字形。"
                    "未做数值核对，也未据此判断系列是否缺失。",
            pdf=[_pdf_ref(document, figure.page, figure.rect,
                          "图 %s 区域" % figure.number, figure.caption_line)],
            details={"caption": caption[:400],
                     "drawings": len(figure.drawings),
                     "has_image": figure.has_image,
                     "reasons": model.reasons},
            checks=["是否可定位数值轴（否）", "图形元素数量", "未做数值核对"],
            options=[{"id": "structure_skip", "label": "本轮跳过该图"},
                     {"id": "structure_map", "label": "补充该图的子图映射"}],
        )
        note("program", "review", "图 %s 无数值轴" % figure.number,
             "跳过数值核对", None)
        return

    if model.reliability != "ok" or any(
            b.pixel_delta is not None and b.pixel_delta > 3.0 for b in model.bars):
        reasons = list(model.reasons)
        if any(b.pixel_delta is not None and b.pixel_delta > 3.0 for b in model.bars):
            reasons.append("矢量几何与像素读数的差值超过允许误差")
        builder.add(
            title="图 %s：读图可靠性待复核" % figure.number,
            kind="read_quality", status="review",
            summary="读图存在不确定因素，相关数值只作为近似读数保留。",
            pdf=[_pdf_ref(document, figure.page, figure.rect, "图形区域",
                          figure.caption_line)],
            details={"reasons": reasons, "reliability": model.reliability},
            checks=reasons or ["低置信度读图"],
        )
        note("program", "review", "图 %s 读图可靠性" % figure.number,
             "；".join(reasons) or "低置信度", None)

    # 2. axis unit vs source ----------------------------------------------
    if headers and unit:
        _unit_check(builder, note, document, figure, model, headers, unit, axis_name)
    if headers and model.x_axis is not None:
        _x_unit_check(builder, note, document, figure, model.x_axis, headers)

    # 3. missing series vs caption / source -------------------------------
    if model.legend or model.bars:
        _missing_check(builder, note, document, figure, model, headers, caption)

    # 4. text claims referencing this figure ------------------------------
    for claim in claims:
        if claim.figure_ref != figure.number:
            continue
        if claim.sub_ref and figure.sub and claim.sub_ref != figure.sub:
            continue
        _claim_check(builder, note, document, figure, model, headers, claim, unit)

    # 5. source comparison per bar ---------------------------------------
    if headers:
        _value_check(builder, note, document, figure, model, headers, unit)
    else:
        _no_source(builder, note, document, figure, model)


def _bar_value(model, name, unit=None):
    name_n = normalize_label(name)
    for bar in model.bars:
        for label in (bar.category, bar.series):
            if label and normalize_label(label) == name_n:
                value = bar.value
                if value is None:
                    continue
                return bar, value
    return None, None


def _unit_check(builder, note, document, figure, model, headers, unit, axis_name):
    """A unit is only reported when a header states a different one."""
    matched = []
    for header in headers:
        numeric_cols, _text = sources.header_columns(header)
        for col in numeric_cols:
            col_label = header.labels[col] if col < len(header.labels) else ""
            if (model.x_axis and normalize_label(header.names[col]) == normalize_label(model.x_axis.name)
                    and normalize_label(model.x_axis.name) != normalize_label(axis_name)):
                continue
            col_unit = header.units[col] if col < len(header.units) else None
            if not col_unit or normalize_unit(col_unit) == normalize_unit(unit):
                continue
            factor = unit_factor(col_unit, unit)
            if factor is None:
                continue
            matched.append((header, col, col_label, col_unit, factor))
    if not matched:
        return

    header, col, col_label, col_unit, factor = matched[0]
    rows = []
    for bar in model.bars:
        if bar.category is None:
            continue
        hits = sources.lookup_rows(header, bar.category)
        if not hits:
            continue
        agg = sources.aggregate(header, col, hits)
        if agg is None:
            continue
        rows.append((bar, agg))

    converted_ok = 0
    mismatched = []
    for bar, agg in rows:
        expected = agg["value"] * factor
        span = (max(t.value for t in model.y_axis.ticks)
                - min(t.value for t in model.y_axis.ticks)) if model.y_axis else 0
        tol = tolerance(span, expected)
        if abs((bar.value or 0.0) - expected) <= tol:
            converted_ok += 1
        else:
            mismatched.append((bar, agg, expected))

    title = "图 %s：纵轴单位与源表单位不一致" % figure.number
    pdf_refs = [_pdf_ref(document, figure.page, model.y_axis.label_rect or figure.rect,
                         "图 %s 纵轴单位" % figure.number)]
    for bar in model.bars:
        pdf_refs.append(_pdf_ref(document, figure.page, bar.rect,
                                 "%s 柱（%.2f）" % (bar.category or bar.series or "组",
                                                   bar.value or 0.0)))

    if mismatched:
        bar, agg, expected = mismatched[0]
        src_ref = [_source_ref(sources.describe_location(header, col, agg["cells"]))]
        builder.add(
            title=title, kind="unit", status="fail",
            summary="图上单位是「%s」，源表列「%s」单位是「%s」；按 %.6g 倍换算后图上应为约 %s，实际画在约 %s。"
                    % (unit, col_label, col_unit, factor, fmt_num(expected), fmt_num(bar.value)),
            pdf=pdf_refs, src=src_ref,
            details={
                "axis_unit": unit, "source_unit": col_unit,
                "factor": factor, "column": col_label,
                "rows": [{"label": b.category or b.series, "chart": round(b.value, 4),
                          "source": agg["value"], "expected": round(expected, 4)}
                         for b, a, e in [(bar, agg, expected)]],
            },
            checks=["纵轴单位：%s" % unit, "源表单位：%s" % col_unit,
                    "是否按单位换算绘制", "换算后与图上读数的差值"],
        )
        note("program", "done", title,
             "图上 %s %s，源表 %s %s" % (fmt_num(bar.value), unit, agg["value"], col_unit),
             None)
    elif converted_ok:
        title = "图 %s：纵轴单位换算一致" % figure.number
        builder.add(
            title=title, kind="unit", status="pass",
            summary="原表单位是「%s」，图上单位是「%s」，数值已按 %.6g 倍正确换算，%d 根柱子核对一致。"
                    % (col_unit, unit, factor, converted_ok),
            pdf=pdf_refs, src=[_source_ref(sources.describe_location(header, col, rows[0][1]["cells"]))],
            details={"axis_unit": unit, "source_unit": col_unit, "factor": factor,
                     "column": col_label},
            checks=["纵轴单位：%s" % unit, "源表单位：%s" % col_unit,
                    "换算系数：%.6g" % factor, "换算后逐柱核对"],
        )
        note("program", "done", title, "单位换算已核对", None)


def _x_unit_check(builder, note, document, figure, axis, headers):
    """Check the numeric x ticks against an explicitly named source column."""
    label = normalize_label(axis.name)
    if not label or not axis.unit or not axis.label_rect:
        return
    candidates = [(header, index) for header in headers
                  for index, name in enumerate(header.names)
                  if normalize_label(name) == label and header.units[index]]
    if len(candidates) != 1:
        return
    header, column = candidates[0]
    source_unit = header.units[column]
    cells = [header.table.cell(row, column)
             for row in range(header.row_index + 1, len(header.table.rows))]
    measured = [(parse_number(cell.value), cell) for cell in cells if cell is not None]
    values = {}
    for value, cell in measured:
        if value is not None:
            values.setdefault(value, cell)
    raw = sorted(values)
    visible = sorted({tick.value for tick in axis.ticks})
    factor = unit_factor(source_unit, axis.unit)
    if len(visible) < 2 or len(raw) != len(visible):
        return
    span = visible[-1] - visible[0]

    def fits(expected):
        return all(abs(found - value) <= tolerance(span, value)
                   for found, value in zip(visible, expected))

    if factor is not None and fits([value * factor for value in raw]):
        status, summary = "pass", "横轴刻度与源表按单位换算后的数值一致。"
    elif fits(raw) and normalize_unit(source_unit) != normalize_unit(axis.unit):
        status, summary = "fail", (
            "图上横轴标为「%s」，刻度直接沿用了源表的「%s」数值，单位不匹配。"
            % (axis.unit, source_unit))
    elif normalize_unit(source_unit) != normalize_unit(axis.unit):
        status, summary = "review", "横轴和源表使用不同单位，现有证据不足以确认换算。"
    else:
        return
    title = "图 %s：横轴单位核对" % figure.number
    evidence = [_pdf_ref(document, figure.page, axis.label_rect, "横轴单位")]
    evidence.extend(_pdf_ref(document, figure.page, tick.rect, "横轴刻度 " + tick.text)
                    for tick in axis.ticks[:12])
    finding_id = builder.add(
        title=title, kind="unit", status=status, summary=summary, pdf=evidence,
        src=[_source_ref(sources.describe_location(header, column, [cell.a1 for cell in values.values()]))],
        details={"axis": "x", "chart_unit": axis.unit, "source_unit": source_unit,
                 "chart_ticks": visible, "source_values": raw},
        checks=["图上横轴标签", "同名源表列", "刻度与单位换算"],
    )
    note("program", "review" if status == "review" else "done", title, summary, finding_id)


def _missing_check(builder, note, document, figure, model, headers, caption):
    """Caption / source columns announce series that the chart does not draw."""
    present = {normalize_label(x) for x in model.bar_labels() if x}
    legend_labels = [e.get("label") for e in model.legend if e.get("label")]
    present |= {normalize_label(x) for x in legend_labels}
    display = []
    for name in list(model.bar_labels()) + legend_labels:
        if name and name not in display:
            display.append(name)

    expected = [t for t in _caption_names(caption)]
    for header in headers:
        _numeric_cols, text_cols = sources.header_columns(header)
        for col in text_cols:
            body = header.table.rows[header.row_index + 1:]
            for row in body:
                if col >= len(row):
                    continue
                value = row[col]
                if isinstance(value, str) and value.strip() and not _is_meta_label(value):
                    expected.append(value.strip())
        for col in _numeric_cols:
            label = header.labels[col] if col < len(header.labels) else ""
            if label and not _is_meta_label(label):
                expected.append(label)
    dedup = []
    for name in expected:
        if normalize_label(name) not in {normalize_label(d) for d in dedup}:
            dedup.append(name)

    missing = [n for n in dedup if normalize_label(n) not in present
               and len(normalize_label(n)) >= 1]
    # A short label must not be a substring of a present one and vice versa
    missing = [n for n in missing
               if not any(normalize_label(n) in p or p in normalize_label(n)
                          for p in present if p)]

    if not missing or not present:
        return
    committed = [n for n in missing if label_mentioned(n, caption)]
    if not committed:
        return

    pdf_refs = [_pdf_ref(document, figure.page, figure.rect, "图 %s 绘图区" % figure.number,
                         figure.caption_line)]
    pdf_refs.append(_pdf_ref(document, figure.page, figure.caption_rect,
                             "图 %s 图注" % figure.number, figure.caption_line))
    src_refs = []
    for header in headers:
        _numeric_cols, text_cols = sources.header_columns(header)
        for name in committed:
            hits = sources.lookup_rows(header, name)
            if not hits:
                continue
            col = text_cols[0] if text_cols else 0
            src_refs.append({
                "sheet": header.table.name,
                "range": a1_range(hits[0], hits[-1], col, col),
                "label": "%s · %s" % (header.table.name, name),
            })

    builder.add(
        title="图 %s：疑似漏画数据系列" % figure.number,
        kind="missing_series", status="review",
        summary="图注或源表提到「%s」，但图中只识别到「%s」。请确认是否漏画，或图注本应只介绍已展示的系列。"
                % ("、".join(committed), "、".join(display) or "无"),
        pdf=pdf_refs, src=src_refs,
        details={"expected": dedup, "drawn": display, "missing": committed},
        checks=["图注承诺的系列", "图例与实际柱子", "源表中的组别列"],
        options=[
            {"id": "missing_true", "label": "确实漏画，需要补画"},
            {"id": "missing_false", "label": "图注本来只介绍已展示的系列"},
        ],
    )
    note("program", "review", "图 %s 疑似漏画系列" % figure.number,
         "、".join(committed), None)


def _caption_names(caption):
    import re
    text = nfkc(caption)
    out = []
    for token in re.findall(r"[A-Z][A-Za-z0-9_\-]{0,20}", text):
        if token.casefold() in {"fig", "figure", "table", "shows", "the", "and",
                                "with", "of", "for", "in", "series", "groups", "group"}:
            continue
        if len(token) <= 1:
            continue
        out.append(token)
    return out


def _claim_check(builder, note, document, figure, model, headers, claim, unit):
    if claim.kind in ("direction", "delta"):
        _direction_check(builder, note, document, figure, model, headers, claim, unit)
    else:
        _claim_value_check(builder, note, document, figure, model, headers, claim, unit)


def _direction_check(builder, note, document, figure, model, headers, claim, unit):
    bar_a, value_a = _bar_value(model, claim.subject)
    bar_b, value_b = _bar_value(model, claim.obj)
    if bar_a is None or bar_b is None:
        builder.add(
            title="正文结论对应不到图中的组别",
            kind="text_chart", status="review",
            summary="正文说「%s」，但图中没有同时找到「%s」和「%s」的柱子。"
                    % (claim.text.strip(), claim.subject, claim.obj),
            pdf=[_pdf_ref(document, claim.page, claim.rect, "正文原句", claim.line),
                 _pdf_ref(document, figure.page, figure.rect, "图 %s" % figure.number,
                          figure.caption_line)],
            details={"claim": claim.to_dict()},
            checks=["正文引用的图号", "图中组别名称"],
        )
        note("program", "review", "正文结论与图 %s 对应关系不明确" % figure.number,
             claim.text.strip(), None)
        return

    chart_direction = "greater" if value_a > value_b else "less"
    if abs(value_a - value_b) <= 0.5:
        status = "review"
        summary = "图上「%s」约 %s，「%s」约 %s，差值在读数误差内，无法判断方向。" % (
            claim.subject, fmt_num(value_a), claim.obj, fmt_num(value_b))
    elif chart_direction == claim.relation:
        status = "pass"
        summary = "正文说「%s 高于 %s」，图上 %s 约 %s、%s 约 %s，方向一致。" % (
            claim.subject, claim.obj, claim.subject, fmt_num(value_a),
            claim.obj, fmt_num(value_b))
    else:
        status = "fail"
        summary = "正文说「%s 高于 %s」，图上却是 %s 约 %s、%s 约 %s。" % (
            claim.subject, claim.obj, claim.obj, fmt_num(value_b),
            claim.subject, fmt_num(value_a))
    if claim.relation == "less":
        summary = summary.replace("高于", "低于")

    src_refs = []
    source_note = None
    if headers:
        source_note, src_refs = _source_direction(headers, claim)
    pdf_refs = [
        _pdf_ref(document, claim.page, claim.rect, "正文原句（第 %d 行）" % claim.line, claim.line),
        _pdf_ref(document, figure.page, bar_a.rect, "%s 柱" % claim.subject),
        _pdf_ref(document, figure.page, bar_b.rect, "%s 柱" % claim.obj),
    ]
    details = {
        "claim": claim.to_dict(),
        "chart": {claim.subject: round(value_a, 4), claim.obj: round(value_b, 4)},
    }
    if source_note:
        details["source"] = source_note
        if source_note.get("relation") and source_note["relation"] != claim.relation:
            summary += " 源表的方向与正文相反。"
            if status == "pass":
                status = "fail"
    checks = ["正文方向：%s 高于 %s" % (claim.subject, claim.obj),
              "图上 %s = %s，%s = %s" % (claim.subject, fmt_num(value_a),
                                        claim.obj, fmt_num(value_b))]
    if source_note:
        checks.append("源表同口径复算方向")
    builder.add(
        title="正文结论与图 %s 的呈现" % figure.number,
        kind="text_chart", status=status, summary=summary,
        pdf=pdf_refs, src=src_refs, details=details, checks=checks,
        options=[{"id": "text_wrong", "label": "正文写错，按图修改"},
                 {"id": "chart_wrong", "label": "图的数值画错"},
                 {"id": "unsure", "label": "暂时无法判断"}],
    )
    note("program", "done", "核对正文「%s」" % claim.subject, summary, None)


def _source_direction(headers, claim):
    for header in headers:
        rows_a = sources.lookup_rows(header, claim.subject)
        rows_b = sources.lookup_rows(header, claim.obj)
        if not rows_a or not rows_b:
            continue
        numeric_cols, _text = sources.header_columns(header)
        for col in numeric_cols:
            agg_a = sources.aggregate(header, col, rows_a)
            agg_b = sources.aggregate(header, col, rows_b)
            if agg_a is None or agg_b is None:
                continue
            relation = "greater" if agg_a["value"] > agg_b["value"] else "less"
            loc = sources.describe_location(header, col, agg_a["cells"] + agg_b["cells"])
            return ({"values": {claim.subject: agg_a["value"], claim.obj: agg_b["value"]},
                     "relation": relation, "column": header.labels[col],
                     "range": loc["range"]}, [_source_ref(loc)])
    return None, []


def _claim_value_check(builder, note, document, figure, model, headers, claim, unit):
    bar, chart_value = _bar_value(model, claim.subject)
    if bar is None:
        return
    expected_unit = unit
    factor = unit_factor(claim.value_unit, expected_unit) if claim.value_unit else 1.0
    expected = claim.value * factor if factor else claim.value
    span = (max(t.value for t in model.y_axis.ticks)
            - min(t.value for t in model.y_axis.ticks)) if model.y_axis else 0
    tol = tolerance(span, expected)
    status = "pass" if abs(chart_value - expected) <= tol else "fail"
    builder.add(
        title="正文数值与图 %s" % figure.number,
        kind="text_chart", status=status,
        summary="正文给出的数值是 %s%s，图上读数是约 %s%s。" % (
            fmt_num(claim.value), claim.value_unit or "", fmt_num(chart_value),
            unit or ""),
        pdf=[_pdf_ref(document, claim.page, claim.rect, "正文原句", claim.line),
             _pdf_ref(document, figure.page, bar.rect, "%s 柱" % claim.subject)],
        details={"claim": claim.to_dict(), "chart": round(chart_value, 4),
                 "tolerance": tol},
        checks=["正文数值", "图上读数", "允许误差"],
    )


def _value_check(builder, note, document, figure, model, headers, unit):
    """Compare each bar against the source table, after unit alignment."""
    for header in headers:
        numeric_cols, _text_cols = sources.header_columns(header)
        if not numeric_cols:
            continue
        col = _best_column(header, numeric_cols, figure.caption, model)
        if col is None:
            continue
        col_unit = header.units[col]
        factor = unit_factor(col_unit, unit) if unit and col_unit else 1.0
        if factor is None:
            continue
        span_now = (max(t.value for t in model.y_axis.ticks)
                    - min(t.value for t in model.y_axis.ticks)) if model.y_axis else 0
        if span_now > 0 and max(abs(b.value or 0.0) for b in model.bars) > 0:
            # when the plotted values differ from the source by exactly the unit
            # factor, that is the unit finding, not a second value finding
            ratios = []
            for bar in model.bars:
                label = bar.category or bar.series
                if not label:
                    continue
                hits = sources.lookup_rows(header, label)
                if not hits:
                    continue
                agg = sources.aggregate(header, col, hits)
                if agg is None or not agg["value"]:
                    continue
                ratios.append((bar.value or 0.0) / agg["value"])
            if len(ratios) >= 2 and max(ratios) - min(ratios) < 0.01 * max(ratios):
                drawn_factor = ratios[0]
                if abs(drawn_factor - factor) > 0.01 * max(1.0, abs(factor)):
                    if abs(drawn_factor - 1.0) < 0.01:
                        # plotted in source units while the axis says otherwise
                        return
        comparisons = []
        for bar in model.bars:
            label = bar.category or bar.series
            if not label:
                continue
            hits = sources.lookup_rows(header, label)
            if not hits:
                continue
            agg = sources.aggregate(header, col, hits)
            if agg is None:
                continue
            expected = agg["value"] * factor
            span = (max(t.value for t in model.y_axis.ticks)
                    - min(t.value for t in model.y_axis.ticks)) if model.y_axis else 0
            tol = tolerance(span, expected)
            delta = abs((bar.value or 0.0) - expected)
            comparisons.append({
                "label": label, "chart": round(bar.value, 4),
                "source": round(agg["value"], 6), "expected": round(expected, 6),
                "delta": round(delta, 6), "tol": round(tol, 6),
                "cells": agg["cells"], "range": agg["range"],
                "bar": bar,
            })
        if not comparisons:
            continue
        worst = max(comparisons, key=lambda c: c["delta"] - c["tol"])
        pdf_refs = [_pdf_ref(document, figure.page, figure.rect,
                             "图 %s 绘图区" % figure.number, figure.caption_line)]
        for item in comparisons:
            pdf_refs.append(_pdf_ref(document, figure.page, item["bar"].rect,
                                     "%s 柱" % item["label"]))
        src_refs = [_source_ref(sources.describe_location(header, col, worst["cells"]))]
        checks = [
            "纵轴刻度：%s" % "、".join(model.tick_labels[:8]),
            "图上单位：%s" % (unit or "未标注"),
            "源表列：%s" % (header.labels[col] or "第 %d 列" % (col + 1)),
            "源表单位：%s" % (col_unit or "未标注"),
            "聚合方式：同组多行取均值",
        ]
        bad = [c for c in comparisons if c["delta"] > c["tol"]]
        if bad:
            detail_rows = [{"label": c["label"], "chart": c["chart"],
                            "source": c["source"], "expected": c["expected"],
                            "delta": c["delta"], "tolerance": c["tol"],
                            "cells": c["cells"]} for c in comparisons]
            builder.add(
                title="图 %s：柱高与源表数值不一致" % figure.number,
                kind="value", status="fail",
                summary="图上「%s」读作约 %s，「%s」在源表中为 %s，按同口径应为约 %s，相差 %s。"
                        % (worst["label"], fmt_num(worst["chart"]),
                           worst["label"], fmt_num(worst["source"]),
                           fmt_num(worst["expected"]), fmt_num(worst["delta"])),
                pdf=pdf_refs, src=src_refs,
                details={"column": header.labels[col], "rows": detail_rows,
                         "unit": unit, "source_unit": col_unit,
                         "tolerance": worst["tol"]},
                checks=checks,
                options=[{"id": "chart_stale", "label": "图用了旧数据"},
                         {"id": "source_wrong", "label": "源表不是绘图用的版本"},
                         {"id": "rounding", "label": "四舍五入或单位差异"}],
            )
            note("program", "done", "图 %s 与源表比对" % figure.number,
                 "「%s」图上 %s，源表 %s" % (worst["label"], fmt_num(worst["chart"]),
                                         fmt_num(worst["source"])), None)
        else:
            builder.add(
                title="图 %s：柱高与源表数值" % figure.number,
                kind="value", status="pass",
                summary="%d 根柱子的读数和源表在允许误差内一致（最大偏差 %s）。"
                        % (len(comparisons), fmt_num(worst["delta"])),
                pdf=pdf_refs, src=src_refs,
                details={"column": header.labels[col],
                         "rows": [{"label": c["label"], "chart": c["chart"],
                                   "source": c["source"], "cells": c["cells"]}
                                  for c in comparisons],
                         "unit": unit, "source_unit": col_unit,
                         "tolerance": worst["tol"]},
                checks=checks,
            )
            note("program", "done", "图 %s 与源表比对" % figure.number,
                 "全部一致", None)
        return


def _best_column(header, numeric_cols, caption, model):
    """Pick the numeric column whose header matches the caption/axis wording."""
    hint_text = " ".join(filter(None, [caption, model.axis_title or "",
                                       model.y_axis.name if model.y_axis else ""]))
    hint_norm = normalize_label(hint_text)
    best = None
    for col in numeric_cols:
        label = header.names[col] if col < len(header.names) else ""
        nl = normalize_label(label)
        if not nl:
            continue
        if nl and nl in hint_norm:
            return col
        for token in _keywords(nl):
            if token and token in hint_norm:
                if best is None:
                    best = col
    if best is not None:
        return best
    if len(numeric_cols) == 1:
        return numeric_cols[0]
    return numeric_cols[-1]


def _keywords(text):
    out = []
    for token in ("accuracy", "准确", "accuracy", "precision", "time", "时间", "耗时",
                  "speed", "throughput", "score", "得分", "percentage", "百分比",
                  "latency", "memory", "内存", "error", "误差"):
        if token in text:
            out.append(token)
    return out


def _no_source(builder, note, document, figure, model):
    builder.add(
        title="图 %s：缺少源表，源数据核验未执行" % figure.number,
        kind="no_source", status="no_source",
        summary="已按图上的刻度独立读出 %d 根柱子，但没有可用的源表，因此图与源表的核对未执行。"
                % len(model.bars),
        pdf=[_pdf_ref(document, figure.page, figure.rect, "图 %s 绘图区" % figure.number,
                      figure.caption_line)],
        src=[],
        details={"readings": [{"label": b.category or b.series,
                               "value": None if b.value is None else round(b.value, 4)}
                              for b in model.bars],
                 "axis_unit": model.y_axis.unit if model.y_axis else None},
        checks=["图上刻度读数", "图注与正文（已完成）", "源表核对（未执行，缺少文件）"],
    )
    note("program", "review", "图 %s 缺少源表" % figure.number,
         "仅完成文档内核验", None)


def figure_label(figure):
    """Human label: 2, 2(c), or 2 - supplement 1."""
    if getattr(figure, "supplement", ""):
        return "%s - supplement %s" % (figure.number, figure.supplement)
    if figure.sub:
        return "%s(%s)" % (figure.number, figure.sub)
    return str(figure.number)


def _structure_findings(builder, note, document, figure, claims, headers):
    """Non-data figures: only report what the geometry actually supports."""
    if not (figure.drawings or figure.has_image):
        return
    if figure.has_image and not figure.drawings:
        # A pure raster figure: no vector geometry, no text layer for its labels.
        summary = ("该图是整幅位图，没有矢量几何与文字层，无法在不使用 OCR 的前提下"
                   "独立读取刻度或柱高。本轮只确认图注与正文，未做数值核对。")
        checks = ["图为位图（无矢量几何）", "未做数值核对", "图注已读取"]
        options = [{"id": "structure_ocr", "label": "接入 OCR 后重查"},
                   {"id": "structure_map", "label": "提供子图 ROI 与源表列"},
                   {"id": "structure_skip", "label": "本轮跳过该图"}]
    elif figure.drawings:
        node_count = len([d for d in figure.drawings
                          if 20 <= (d.rect[2] - d.rect[0]) <= 260
                          and 10 <= (d.rect[3] - d.rect[1]) <= 90])
        summary = ("识别到 %d 个矢量元素（其中 %d 个像方框），但箭头端点与文字对应关系"
                   "需要确认后才可比对；未做数值核对。" % (len(figure.drawings), node_count))
        checks = ["图形元素数量", "是否为数值图表", "未做数值核对"]
        options = [{"id": "structure_skip", "label": "跳过该图"},
                   {"id": "structure_ai", "label": "让 AI 先判断连线"}]
    else:
        return
    builder.add(
        title="图 %s：%s" % (figure_label(figure),
                            "位图图像，未做数值核对" if (figure.has_image and not figure.drawings)
                            else "架构/流程类图形"),
        kind="structure", status="review",
        dedupe_key=figure.id,
        summary=summary,
        pdf=[_pdf_ref(document, figure.page, figure.rect,
                      "图 %s 区域" % figure_label(figure), figure.caption_line)],
        details={"drawings": len(figure.drawings), "has_image": figure.has_image,
                 "caption": figure.caption[:400]},
        checks=checks,
        options=options,
    )
    note("program", "review", "图 %s 不是数值图表" % figure_label(figure),
         figure.caption[:80], None)
# --------------------------------------------------------------------------- #
# composite figures
# --------------------------------------------------------------------------- #

def _composite_findings(builder, note, document, figure, panel_list, headers, claims):
    """A multi-panel figure: describe its structure, never guess its numbers.

    Nothing here is claimed about bar values, because the calibration of each
    sub-chart is not known without a mapping.  The check that matters is that
    we say so explicitly instead of inventing pseudo-series or readings.
    """
    letters = [p.letter for p in panel_list if p.letter]
    pdf_refs = [_pdf_ref(document, figure.page, figure.rect,
                         "图 %s 整体" % figure.number, figure.caption_line)]
    for panel in panel_list:
        pdf_refs.append(_pdf_ref(document, figure.page, panel.rect,
                                 "子图 %s%s" % (figure.number, panel.letter)))
    note("program", "done", "识别图 %s 为复合图" % figure.number,
         "识别到 %d 个子图：%s" % (len(panel_list), "、".join(letters)), None)
    builder.add(
        title="图 %s：复合图，已拆分 %d 个子图" % (figure.number, len(panel_list)),
        kind="composite", status="review",
        summary=("该图由 %d 个子图（%s）组成。子图刻度由矢量字形绘制，"
                 "没有可用的文字层；未提供该图的子图映射，因此不自动给出每根柱的数值。"
                 "请为需要核对的子图提供 ROI 与源表列映射。")
                % (len(panel_list), "、".join(letters)),
        pdf=pdf_refs,
        details={"panels": [{"letter": p.letter,
                             "rect": [round(v, 1) for v in p.rect],
                             "axes": len(p.axes),
                             "major_ticks": ([round(t, 1) for t in p.axis.major_ticks]
                                              if p.axis else [])}
                            for p in panel_list],
                 "needs": "子图 ROI 与源表 sheet/列/行范围"},
        checks=["子图数量与位置", "子图坐标轴", "数值映射（未配置）"],
        options=[{"id": "composite_map", "label": "补充该子图的 ROI 与源表列"},
                 {"id": "composite_skip", "label": "本轮跳过该图"}],
    )

    # Source columns announced in the caption are still worth naming, but a
    # missing bar cannot be asserted when the panels were not read.
    caption_series = _caption_names(figure.caption)
    if caption_series and headers:
        note("program", "review", "图 %s 的图注系列" % figure.number,
             "图注提到：%s；子图未读数，不做漏画判断" % "、".join(caption_series[:6]),
             None)


# --------------------------------------------------------------------------- #
# configured sub-chart ROI
# --------------------------------------------------------------------------- #

def _cell_range_values(header, column, row_start, row_end):
    """Mean over an explicit Excel range (1-based rows, letter column)."""
    from .util import col_letter
    table = header.table
    col = None
    for idx in range(len(header.labels)):
        if col_letter(idx) == str(column).upper():
            col = idx
            break
    if col is None:
        return None
    values, cells = [], []
    for row in range(row_start, row_end + 1):
        cell = table.cell(row - 1, col)
        if cell is None:
            continue
        num = parse_number(cell.value)
        if num is None:
            continue
        values.append(num)
        cells.append(cell.a1)
    if not values:
        return None
    return {"value": sum(values) / len(values), "n": len(values),
            "cells": cells, "range": a1_range(row_start, row_end, col, col)}


def _profile_findings(builder, note, document, figure, page_obj, profile,
                      headers, claims):
    if page_obj is None:
        return
    roi = profiles.to_page_rect(profile, page_obj)
    tick_values = profile.get("axis_tick_values") or []
    note("program", "done", "按配置读取图 %s 子图 %s" % (figure.number, profile.get("caption_sub") or ""),
         "ROI %s，刻度 %s" % ([round(v, 1) for v in roi],
                              "、".join(fmt_num(v) for v in tick_values)), None)

    try:
        read = chartread.read_region_bar(document, page_obj, roi, tick_values,
                                         profile.get("bar_index") or 0)
    except Exception as exc:
        note("program", "failed", "子图读数失败", str(exc), None)
        read = None
    if read is None:
        builder.add(
            title="图 %s：子图读数失败" % figure.number,
            kind="read_quality", status="review",
            summary="按配置的 ROI 未能定位到坐标轴或柱子，请检查 ROI 是否覆盖该子图。",
            pdf=[_pdf_ref(document, figure.page, roi, "配置的 ROI")],
            details={"roi": [round(v, 2) for v in roi]},
            checks=["ROI 范围", "子图坐标轴"],
        )
        return

    bar_unit = profile.get("unit") or "%"
    chart_value = read["value"]
    pixel_value = read.get("pixel_value")
    bar_rect = read["rect"]
    label = profile.get("group_label") or profile.get("group") or "目标柱"

    header = None
    for candidate in headers:
        if profile.get("sheet") and candidate.table.name == profile["sheet"]:
            header = candidate
            break
    if header is None and headers:
        header = headers[0]

    source = None
    if header is not None and profile.get("column") and profile.get("rows"):
        source = _cell_range_values(header, profile["column"],
                                    int(profile["rows"][0]), int(profile["rows"][1]))

    pdf_refs = [
        _pdf_ref(document, figure.page, roi,
                 "图 %s 子图 %s" % (figure.number, profile.get("caption_sub") or "")),
        _pdf_ref(document, figure.page, bar_rect, "%s 柱" % label),
    ]
    src_refs = []
    if header is not None and source is not None:
        src_refs.append({
            "sheet": header.table.name,
            "range": source["range"],
            "label": "%s · %s%d:%s%d" % (header.table.name, profile["column"],
                                           profile["rows"][0], profile["column"],
                                           profile["rows"][1]),
        })

    checks = [
        "子图：%s" % (profile.get("caption_sub") or ""),
        "坐标轴刻度（%s）" % "、".join(fmt_num(v) for v in tick_values),
        "柱顶矢量读数：%s%s" % (fmt_num(chart_value), bar_unit),
    ]
    if pixel_value is not None:
        checks.append("柱顶像素读数：%s%s" % (fmt_num(pixel_value), bar_unit))
    if source is not None:
        checks.append("源表 %s 均值：%s（n=%d）" % (source["range"],
                                                   fmt_num(source["value"]), source["n"]))

    detail = {
        "profile_id": profile.get("id"),
        "bar_rect": [round(v, 4) for v in bar_rect],
        "bar_rect_normalized": [round(bar_rect[0] / page_obj.width, 5),
                                round(bar_rect[1] / page_obj.height, 5),
                                round(bar_rect[2] / page_obj.width, 5),
                                round(bar_rect[3] / page_obj.height, 5)],
        "vector_value": round(chart_value, 4),
        "pixel_value": None if pixel_value is None else round(pixel_value, 4),
        "axis_major_ticks": [round(t, 2) for t in read["major_ticks"]],
        "axis_fit_residual": round(read["residual"], 5),
        "unit": bar_unit,
    }
    if source is not None:
        detail.update({"source_value": round(source["value"], 6),
                       "source_n": source["n"],
                       "source_cells": source["cells"],
                       "source_range": source["range"]})

    if source is None:
        builder.add(
            title="图 %s 子图 %s：已读数，但缺少源表映射" % (figure.number, profile.get("caption_sub") or ""),
            kind="no_source", status="no_source",
            summary="从图中独立读出约 %s%s，但没有可用的源表列/行映射，未做数值核对。"
                    % (fmt_num(chart_value), bar_unit),
            pdf=pdf_refs, src=[], details=detail, checks=checks,
        )
        return

    span = abs(max(tick_values) - min(tick_values))
    tol = tolerance(span, source["value"])
    delta = abs(chart_value - source["value"])
    consistent = delta <= tol
    status = "pass" if consistent else "fail"
    if pixel_value is not None and abs(pixel_value - chart_value) > span * 0.03:
        status = "review"
        checks.append("矢量读数与像素读数差值超过轴跨度 3%")
    summary = ("图上「%s」读作约 %s%s，源表 %s 的 %d 个值均值为 %s，差 %s。"
               % (label, fmt_num(chart_value), bar_unit, source["range"], source["n"],
                  fmt_num(source["value"]), fmt_num(delta)))
    if consistent:
        summary = ("图上「%s」读作约 %s%s，与源表 %s 的均值 %s 在允许误差内一致。"
                   % (label, fmt_num(chart_value), bar_unit, source["range"],
                      fmt_num(source["value"])))

    builder.add(
        title="图 %s 子图 %s：柱高与源表数值" % (figure.number, profile.get("caption_sub") or ""),
        kind="value", status=status, summary=summary,
        pdf=pdf_refs, src=src_refs, details=detail, checks=checks,
        options=[{"id": "chart_stale", "label": "图用了旧数据"},
                 {"id": "source_wrong", "label": "源表不是绘图用的版本"},
                 {"id": "rounding", "label": "四舍五入或单位差异"}],
    )
    note("program", "done", "核对图 %s 子图 %s" % (figure.number, profile.get("caption_sub") or ""),
         "图上 %s / 源表 %s" % (fmt_num(chart_value), fmt_num(source["value"])), None)