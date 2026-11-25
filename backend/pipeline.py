"""Background audit pipeline.

A single worker thread consumes a queue, so every audit runs exactly once and
its status transitions are persisted before and after each step.  Events are
written as they happen; the HTTP layer only reads them.
"""

from __future__ import annotations

import hashlib
import queue
import threading
import traceback

import pymupdf

from . import (ai, checks, config, db, pdfdoc, profiles, providers, sources)

_queue: "queue.Queue[str]" = queue.Queue()
_worker = None
_lock = threading.Lock()
_running = set()


def start_worker():
    global _worker
    with _lock:
        if _worker is not None and _worker.is_alive():
            return
        _worker = threading.Thread(target=_loop, name="chartaudit-worker", daemon=True)
        _worker.start()


def enqueue(audit_id):
    _queue.put(audit_id)


def _loop():
    while True:
        audit_id = _queue.get()
        try:
            _running.add(audit_id)
            process(audit_id)
        except Exception:  # pragma: no cover - never kill the worker
            traceback.print_exc()
        finally:
            _running.discard(audit_id)
            _queue.task_done()


def _set_status(audit_id, status, error=None):
    db.update_audit(audit_id, status=status, error=error)


def process(audit_id):
    audit = db.get_audit(audit_id)
    if audit is None:
        return
    workdir = config.audit_dir(audit_id)
    pdf_path = workdir / "paper.pdf"
    source_path = workdir / "source.bin"

    _set_status(audit_id, "running")
    db.add_event(audit_id, "program", "running", "开始处理",
                 "文件：%s" % (audit.get("pdf_name") or "paper.pdf"))

    try:
        def record_ocr(state, title, detail):
            db.add_event(audit_id, "ocr", state, title, detail)

        document = pdfdoc.load_document(pdf_path, on_ocr=record_ocr)
        db.add_event(audit_id, "program", "done", "解析 PDF",
                     "共 %d 页，找到 %d 张图" % (document.page_count, len(document.figures)))

        tables = []
        source_name = audit.get("source_name")
        if source_name and source_path.exists():
            try:
                tables = sources.load_source(source_path.read_bytes(), source_name)
                db.add_event(audit_id, "program", "done", "解析源表",
                             "工作表：%s" % "、".join(t.name for t in tables))
            except sources.SourceError as exc:
                db.add_event(audit_id, "program", "failed", "源表无法读取", str(exc))
                tables = []
        else:
            db.add_event(audit_id, "program", "done", "未提供源表",
                         "仅执行文档内核验")

        provider_id = audit.get("provider_id")
        mode = audit.get("mode") or "manual"
        provider = providers.get_config(provider_id) if provider_id else None

        sha = hashlib.sha256(pdf_path.read_bytes()).hexdigest()
        mapping = []
        try:
            mapping = profiles.load((audit.get("options") or {}).get("mapping"))
        except profiles.ProfileError as exc:
            db.add_event(audit_id, "program", "review", "子图映射被忽略", str(exc))
            mapping = profiles.load()
        used = []
        for candidate in mapping:
            for figure in document.figures:
                if profiles.match([candidate], sha, figure) is not None:
                    used.append(candidate["id"])
                    break
        if used:
            db.add_event(audit_id, "program", "done", "使用子图映射",
                         "、".join(used))

        findings, events, meta = checks.run_audit(
            document, tables, provider=provider, mode=mode,
            mapping=mapping, pdf_sha256=sha)

        for event in events:
            db.add_event(audit_id, event["actor"], event["state"], event["title"],
                         event.get("detail"), event.get("finding_id"))

        # AI fallback: only for ambiguous items, only when a key is configured.
        if mode == "auto" and provider:
            findings = _ai_review(audit_id, findings, meta, provider, document)
        elif mode == "auto" and not provider:
            db.add_event(audit_id, "program", "review", "未启用 AI 兜底",
                         "没有可用的供应商配置，歧义项保留待人工复核")

        db.save_findings(audit_id, findings)
        awaiting = any(f.get("status") == "review" for f in findings)
        status = "awaiting_review" if awaiting else "completed"
        if awaiting:
            db.add_event(audit_id, "program", "review", "等待人工复核",
                         "%d 项待复核" % sum(1 for f in findings if f.get("status") == "review"))
        db.add_event(audit_id, "program", "done", "本轮核验完成",
                     "共 %d 项结果" % len(findings))
        _set_status(audit_id, status)
    except Exception as exc:
        message = _safe_error(exc)
        db.add_event(audit_id, "program", "failed", "处理失败", message)
        _set_status(audit_id, "failed", message)


def _safe_error(exc):
    text = str(exc) or exc.__class__.__name__
    if len(text) > 500:
        text = text[:500] + "…"
    return text


# --------------------------------------------------------------------------- #
# AI assistance
# --------------------------------------------------------------------------- #

_AI_KINDS = {"read_quality", "text_chart", "missing_series", "structure", "composite"}

_SYSTEM = (
    "你是 ChartAudit 的图表复核助手。只根据提供的原图和文字回答，"
    "不要猜测看不到的内容。用 JSON 回复，字段为 "
    '{"choice": "<候选 id 或空字符串>", "reason": "<不超过 120 字的依据>", '
    '"evidence": "<你在图上看到的位置或标签>"}。'
)


def _figure_png(document, figure, path):
    pdf = pymupdf.open(document.path)
    try:
        page = pdf.load_page(figure.page - 1)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(2.0, 2.0),
                              clip=pymupdf.Rect(*figure.rect), alpha=False)
        pix.save(str(path))
    finally:
        pdf.close()


def _ai_review(audit_id, findings, meta, provider, document):
    api_key = providers.get_api_key(provider["id"])
    if not api_key:
        db.add_event(audit_id, "ai", "review", "AI 兜底未执行",
                     "该供应商没有配置 API Key")
        return findings

    figures = {c["figure"].id: c["figure"] for c in meta.get("charts", [])}
    for finding in findings:
        if finding.get("status") != "review" or finding.get("kind") not in _AI_KINDS:
            continue
        fig_id = _figure_of(finding)
        figure = figures.get(fig_id)
        result = suggest_with_ai(audit_id, finding, provider, api_key,
                                 document, figure)
        if result.get("ok"):
            _adopt_suggestion(finding, result, provider)
    return findings


def _figure_of(finding):
    details = finding.get("details") or {}
    for key in ("figure_id", "figure"):
        if details.get(key):
            return details[key]
    for ref in finding.get("pdf") or []:
        label = ref.get("label") or ""
        if label.startswith("图 "):
            try:
                return "fig-%s-p%d" % (label.split()[1], ref.get("page"))
            except (IndexError, TypeError):
                continue
    return None


def _adopt_suggestion(finding, result, provider):
    proposal = result.get("parsed") or {}
    choice = str(proposal.get("choice") or "").strip()
    reason = str(proposal.get("reason") or "").strip()
    evidence = str(proposal.get("evidence") or "").strip()
    options = finding.setdefault("options", [])
    known = {o.get("id") for o in options}
    if choice and choice not in known:
        options.append({"id": choice, "label": choice})
    finding["ai_suggestion"] = {
        "provider_id": provider["id"],
        "model": provider.get("model"),
        "choice": choice or None,
        "reason": reason,
        "evidence": evidence,
        "adopted": False,
    }
    if not options:
        options.append({"id": "accept", "label": "采纳 AI 建议"})
        options.append({"id": "reject", "label": "不采纳"})


def suggest_with_ai(audit_id, finding, provider, api_key, document, figure):
    """Ask the model for one candidate. Returns {ok, parsed, error}."""
    db.add_event(audit_id, "ai", "running", "AI 正在查看证据",
                 "供应商模型：%s" % provider.get("model"), finding.get("id"))
    contents = [_context_text(finding)]
    image_bytes = None
    if figure is not None and document is not None:
        try:
            workdir = config.audit_dir(audit_id)
            png_path = workdir / ("%s.png" % figure.id)
            if not png_path.exists():
                _figure_png(document, figure, png_path)
            image_bytes = png_path.read_bytes()
        except Exception as exc:
            db.add_event(audit_id, "ai", "review", "无法截取图形区域",
                         _safe_error(exc), finding.get("id"))
    elif document is not None:
        refs = finding.get("pdf") or []
        for ref in refs:
            rect = ref.get("rect")
            if not isinstance(rect, (tuple, list)) or len(rect) != 4:
                continue
            try:
                with pymupdf.open(document.path) as pdf:
                    page = pdf[int(ref["page"]) - 1]
                    clip = pymupdf.Rect(rect[0] * page.rect.width, rect[1] * page.rect.height,
                                        rect[2] * page.rect.width, rect[3] * page.rect.height) & page.rect
                    if clip.width < 5 or clip.height < 5:
                        continue
                    image_bytes = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), clip=clip,
                                                  alpha=False).tobytes("png")
                    break
            except (KeyError, ValueError, IndexError, TypeError, RuntimeError):
                continue
    messages = [{"role": "system", "content": _SYSTEM}]
    user_content = [{"type": "text", "text": contents[0]}]
    if image_bytes:
        user_content.append(ai.image_part(image_bytes))
    messages.append({"role": "user", "content": user_content})

    response = ai.chat(provider, api_key, messages, max_tokens=2400)
    if not response.get("ok"):
        db.add_event(audit_id, "ai", "failed", "AI 复核失败",
                     response.get("error") or "未知错误", finding.get("id"))
        return {"ok": False, "error": response.get("error")}
    parsed = ai.extract_json(response.get("content") or "")
    if parsed is None:
        db.add_event(audit_id, "ai", "review", "AI 返回内容无法解析",
                     (response.get("content") or "")[:200], finding.get("id"))
        return {"ok": False, "error": "AI 返回内容无法解析"}
    db.add_event(audit_id, "ai", "review", "AI 提出候选",
                 "%s（依据：%s）" % (parsed.get("choice") or "无候选",
                                   parsed.get("reason") or "未提供"),
                 finding.get("id"))
    return {"ok": True, "parsed": parsed}


def _context_text(finding):
    lines = [
        "核验项：%s" % finding.get("title"),
        "当前结论：%s" % finding.get("summary"),
    ]
    checks_ = finding.get("checks") or []
    if checks_:
        lines.append("已核对内容：%s" % "；".join(checks_))
    options = finding.get("options") or []
    if options:
        lines.append("候选：%s" % "；".join(
            "%s=%s" % (o.get("id"), o.get("label")) for o in options))
    lines.append("请从候选里选一个，或给出更合适的判断，并说明图中的依据。")
    return "\n".join(lines)