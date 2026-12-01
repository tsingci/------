"""Flask application: the HTTP contract of ChartAudit.

Routes
------
GET    /api/health
GET    /api/providers
POST   /api/providers                (X-Admin-Token)
DELETE /api/providers/<id>           (X-Admin-Token)
POST   /api/audits                   multipart: pdf, source?, provider_id?, mode?
GET    /api/audits/<id>
GET    /api/audits/<id>/pdf
GET    /api/audits/<id>/source
POST   /api/audits/<id>/resolve
GET    /*                            frontend/dist with SPA fallback
"""

from __future__ import annotations

import json
import mimetypes
import os
import uuid
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_file

from . import config, db, demo_scope, pipeline, profiles, providers, read_demo, report_bundle, security
from .util import to_jsonable, utc_now

AUDIT_STATUSES = {"queued", "running", "awaiting_review", "completed", "failed"}
RESOLVE_ACTIONS = {"ai", "human"}


def main():
    """python -m backend.app"""
    application = create_app()
    print("ChartAudit backend")
    print("  data dir : %s" % config.DATA_DIR)
    print("  frontend : %s" % config.FRONTEND_DIST)
    print("  listening: http://%s:%d" % (config.HOST, config.PORT), flush=True)
    application.run(host=config.HOST, port=config.PORT, threaded=True,
                    debug=False, use_reloader=False)


def create_app():
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = config.MAX_UPLOAD_BYTES
    app.config["JSON_AS_ASCII"] = False
    config.ensure_dirs()
    db.init_db()
    db.mark_stale_audits()
    pipeline.start_worker()
    _register_routes(app)
    _register_errors(app)
    return app


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _error(message, status=400):
    return jsonify({"error": str(message)}), status


def _require_admin():
    token = request.headers.get("X-Admin-Token")
    if not security.check_admin_token(token):
        return _error("需要有效的 X-Admin-Token", 401)
    return None


def _public_finding(finding, resolutions):
    data = dict(finding)
    resolution = resolutions.get(finding.get("id"))
    if resolution:
        data["resolution"] = {
            "action": resolution.get("action"),
            "choice": resolution.get("choice"),
            "at": resolution.get("created_at"),
        }
    return data


def _audit_payload(audit):
    findings = db.get_findings(audit["id"])
    resolutions = db.get_resolutions(audit["id"])
    events = db.list_events(audit["id"])
    return to_jsonable({
        "id": audit["id"],
        "status": audit["status"],
        "error": audit.get("error"),
        "pdf_name": audit.get("pdf_name"),
        "source_name": audit.get("source_name"),
        "mode": audit.get("mode"),
        "analysis_mode": (audit.get("options") or {}).get("analysis_mode"),
        "analysis_page": (audit.get("options") or {}).get("analysis_page"),
        "analysis_focus": (audit.get("options") or {}).get("analysis_focus"),
        "view_state": (audit.get("options") or {}).get("view_state"),
        "demo": (audit.get("options") or {}).get("demo"),
        "demo_scope": (audit.get("options") or {}).get("demo_scope"),
        "created_at": audit.get("created_at"),
        "updated_at": audit.get("updated_at"),
        "findings": [_public_finding(f, resolutions) for f in findings],
        "events": [{
            "id": e["id"], "actor": e["actor"], "state": e["state"],
            "title": e["title"], "detail": e.get("detail"),
            "finding_id": e.get("finding_id"), "at": e.get("created_at"),
        } for e in events],
    })


def _demo_files():
    """Locate the open-access demo pair without hard-coding absolute paths."""
    paper_env = os.environ.get("CHARTAUDIT_DEMO_PDF")
    source_env = os.environ.get("CHARTAUDIT_DEMO_SOURCE")
    if paper_env:
        paper = Path(paper_env)
        source = Path(source_env) if source_env else None
        return paper, source
    folder = config.REPO_ROOT / "论文"
    paper = folder / "Rudgalvyte-et-al-eLife-103497.pdf"
    source = folder / "elife-103497-fig2-data1.xlsx"
    if not paper.is_file():
        return None, None
    return paper, source


def _create_scoped_demo(case):
    """Copy one packaged demo pair into a normal audit, scope recorded in options."""
    try:
        assets = demo_scope.case_assets(case)
    except demo_scope.DemoAssetsError as exc:
        return _error(str(exc), 503)
    audit_id = uuid.uuid4().hex
    workdir = config.audit_dir(audit_id)
    (workdir / "paper.pdf").write_bytes(assets["pdf"].read_bytes())
    (workdir / "source.bin").write_bytes(assets["source"].read_bytes())
    db.create_audit(audit_id, assets["pdf_name"], assets["source_name"], "manual",
                    None, {"uploaded_at": utc_now(), "demo": case,
                           "demo_scope": {"page": demo_scope.SCOPE_PAGE,
                                          "figure": demo_scope.SCOPE_NUMBER}})
    db.add_event(audit_id, "human", "done", "载入内置演示材料",
                 "PDF：%s；源表：%s" % (assets["pdf_name"], assets["source_name"]))
    # The pipeline records the scope event once it knows how many figures were
    # narrowed, so this path must not queue a duplicate.
    pipeline.enqueue(audit_id)
    return jsonify({"id": audit_id, "status": "queued", "case": case,
                    "scoped": True}), 202


def _demo_mismatch_source(data):
    from io import BytesIO
    from openpyxl import load_workbook

    with BytesIO(data) as original, BytesIO() as changed:
        workbook = load_workbook(original)
        try:
            sheet = workbook["Figure 2a"]
            for row in range(4, 110):
                cell = sheet.cell(row, 16)
                if isinstance(cell.value, (int, float)):
                    cell.value = cell.value * 0.8
            workbook.save(changed)
            return changed.getvalue()
        finally:
            workbook.close()


def _safe_name(filename, fallback):
    if not filename:
        return fallback
    base = os.path.basename(str(filename)).replace("\\", "/").split("/")[-1]
    base = "".join(ch for ch in base if ch.isprintable() and ch not in '<>:"|?*')
    base = base.strip(". ")
    return base[:160] or fallback


# --------------------------------------------------------------------------- #
# routes
# --------------------------------------------------------------------------- #

def _register_routes(app):
    @app.get("/api/reading-demo")
    def reading_demo():
        """Locked single-sample chart reading demo (s0338). No path params."""
        from .read_demo import DemoUnavailable
        try:
            return jsonify(read_demo.build_payload())
        except DemoUnavailable as exc:
            return _error(str(exc), 503)
        except Exception as exc:  # defensive: fail closed, never guess a value
            app.logger.exception("reading demo failed")
            return _error("单图读数演示暂不可用：%s" % type(exc).__name__, 503)

    @app.get("/api/reading-demo/image")
    def reading_demo_image():
        """The actual locked dataset image (no arbitrary file access)."""
        from .read_demo import DemoUnavailable, _paths
        try:
            fig, _ = _paths()
            return send_file(str(fig), mimetype="image/png", as_attachment=False)
        except DemoUnavailable as exc:
            return _error(str(exc), 503)

    @app.post("/api/chart-upload/analyze")
    def chart_upload_analyze():
        """Generic single-chart MVP: image + xlsx -> per-bar records (no path args)."""
        from .chart_upload import ChartUploadError, analyze
        image = request.files.get("image")
        source = request.files.get("source")
        if image is None or not image.filename:
            return _error("请上传柱状图（PNG/JPEG）")
        if not image.filename.lower().endswith((".png", ".jpg", ".jpeg")):
            return _error("image 仅支持 PNG/JPEG")
        if source and not source.filename.lower().endswith((".xlsx", ".xlsm")):
            return _error("source 仅支持 XLSX")
        try:
            return jsonify(analyze(image.read(), source.read() if source else None))
        except ChartUploadError as exc:
            return _error(str(exc), 422)
        except Exception as exc:
            app.logger.exception("chart upload analyze failed")
            return _error("读图/读表失败：%s" % type(exc).__name__, 422)

    @app.post("/api/chart-upload/batch")
    def chart_upload_batch():
        """JSON list of {label, image_dataurl, source_dataurl, expected?} -> batch metrics."""
        import base64
        from .chart_upload import analyze_batch
        payload = request.get_json(silent=True)
        if not isinstance(payload, list):
            return _error("需要 JSON 数组")
        pairs = []
        for item in payload:
            if not isinstance(item, dict):
                return _error("批次项必须是对象")
            def decode(field, kind):
                v = item.get(field) or ""
                if v.startswith("data:"):
                    v = v.split(",", 1)[-1]
                try:
                    return base64.b64decode(v)
                except Exception:
                    raise ValueError("%s 不是合法的 base64" % field)
            try:
                pairs.append((decode("image_dataurl", "image"),
                              decode("source_dataurl", "source"),
                              item.get("label") or "", item.get("expected")))
            except ValueError as exc:
                return _error(str(exc), 400)
        return jsonify(analyze_batch(pairs))

    @app.post("/api/chart-upload/csv")
    def chart_upload_csv():
        """Convert the analyze JSON body to CSV for download (no re-read)."""
        from .chart_upload import to_csv
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or "bars" not in payload:
            return _error("需要分析结果 JSON")
        csv = to_csv(payload)
        return Response(csv, mimetype="text/csv; charset=utf-8",
                              headers={"Content-Disposition":
                                       'attachment; filename="chart_bars.csv"'})

    @app.get("/api/health")
    def health():
        return jsonify({
            "status": "ok",
            "version": "0.1.0",
            "data_dir": str(config.DATA_DIR),
            "admin_token_source": security.admin_token_source(),
            "frontend_dist": str(config.FRONTEND_DIST),
            "frontend_available": (config.FRONTEND_DIST / "index.html").exists(),
            "time": utc_now(),
        })

    @app.get("/api/providers")
    def list_providers():
        return jsonify(providers.list_public())

    @app.post("/api/providers")
    def create_provider():
        denied = _require_admin()
        if denied:
            return denied
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return _error("需要 JSON 请求体")
        try:
            provider = providers.add_provider(payload)
        except providers.ProviderError as exc:
            return _error(str(exc), 400)
        return jsonify({"provider": provider}), 201

    @app.delete("/api/providers/<provider_id>")
    def remove_provider(provider_id):
        denied = _require_admin()
        if denied:
            return denied
        try:
            removed = providers.delete_provider(provider_id)
        except providers.ProviderError as exc:
            return _error(str(exc), 400)
        if not removed:
            return _error("供应商不存在", 404)
        return jsonify({"ok": True, "id": provider_id})

    @app.post("/api/audits")
    def create_audit():
        upload = request.files.get("pdf")
        if upload is None or not upload.filename:
            return _error("缺少 pdf 文件字段")
        head = upload.stream.read(5)
        upload.stream.seek(0)
        if head != b"%PDF-":
            return _error("上传的文件不是 PDF")
        source = request.files.get("source")
        mode = (request.form.get("mode") or "manual").strip().lower()
        if mode not in ("manual", "auto"):
            return _error("mode 只能是 manual 或 auto")
        analysis_mode = request.form.get("analysis_mode") or None
        analysis_page = request.form.get("analysis_page") or None
        analysis_focus = (request.form.get("analysis_focus") or "").strip()
        if analysis_mode not in (None, "ai_only"):
            return _error("不支持该核验模式")
        if analysis_focus and (analysis_mode != "ai_only" or len(analysis_focus) > 100):
            return _error("核验目标最多可填 100 个字符")
        if analysis_page:
            if analysis_mode != "ai_only" or not analysis_page.isascii() or not analysis_page.isdecimal() or len(analysis_page) > 3:
                return _error("请填写有效的 PDF 页码")
            analysis_page = int(analysis_page)
            if not 1 <= analysis_page <= config.MAX_PDF_PAGES:
                return _error("请填写有效的 PDF 页码")
        provider_id = (request.form.get("provider_id") or "").strip() or None
        if provider_id and providers.get_config(provider_id) is None:
            return _error("provider_id 不存在", 400)

        raw_mapping = request.form.get("mapping")
        mapping = []
        if raw_mapping:
            try:
                parsed = json.loads(raw_mapping)
            except json.JSONDecodeError:
                return _error("mapping 不是合法的 JSON")
            if isinstance(parsed, dict):
                parsed = [parsed]
            if not isinstance(parsed, list):
                return _error("mapping 必须是数组")
            try:
                mapping = [profiles._sanitise(item) for item in parsed]
            except profiles.ProfileError as exc:
                return _error("mapping 不合法: %s" % exc)

        audit_id = uuid.uuid4().hex
        workdir = config.audit_dir(audit_id)
        pdf_name = _safe_name(upload.filename, "paper.pdf")
        upload.save(str(workdir / "paper.pdf"))

        source_name = None
        if source is not None and source.filename:
            source_name = _safe_name(source.filename, "source.csv")
            lower = source_name.lower()
            if not lower.endswith((".csv", ".xlsx", ".xlsm", ".tsv", ".txt")):
                return _error("源表只支持 CSV 或 XLSX")
            source.save(str(workdir / "source.bin"))

        db.create_audit(audit_id, pdf_name, source_name, mode, provider_id,
                        {"uploaded_at": utc_now(), "mapping": mapping or None,
                         "analysis_mode": analysis_mode, "analysis_page": analysis_page,
                         "analysis_focus": analysis_focus or None})
        db.add_event(audit_id, "human", "done", "上传材料",
                     "PDF：%s%s" % (pdf_name, "；源表：%s" % source_name if source_name else "；未提供源表"))
        pipeline.enqueue(audit_id)
        return jsonify({"id": audit_id, "status": "queued"}), 202

    @app.post("/api/demo")
    def demo():
        """Queue a bundled demo. Scoped cases use the packaged showcase assets."""
        demo_case = request.args.get("case", "original")
        if demo_case in demo_scope.SCOPED_CASES:
            return _create_scoped_demo(demo_case)

        paper, source = _demo_files()
        if paper is None or not paper.is_file():
            return _error("本机未准备好演示论文，请手动上传 PDF 与源表", 503)
        if demo_case not in {"original", "source-mismatch"}:
            return _error("未知演示类型")
        source_data = source.read_bytes() if source and source.is_file() else None
        source_name = source.name if source_data is not None else None
        if demo_case == "source-mismatch":
            if source_name != "elife-103497-fig2-data1.xlsx" or not source_data:
                return _error("差异演示需要原始图 2 Excel 源表", 503)
            source_data = _demo_mismatch_source(source_data)
            source_name = "elife-103497-fig2-demo-edited.xlsx"
        audit_id = uuid.uuid4().hex
        workdir = config.audit_dir(audit_id)
        (workdir / "paper.pdf").write_bytes(paper.read_bytes())
        if source_data is not None:
            (workdir / "source.bin").write_bytes(source_data)
        db.create_audit(audit_id, paper.name, source_name, "manual", None,
                        {"uploaded_at": utc_now(), "demo": demo_case})
        db.add_event(audit_id, "human", "done", "载入内置演示材料",
                     "PDF：%s%s" % (paper.name,
                                   "；源表：%s" % source_name if source_name else ""))
        if demo_case == "source-mismatch":
            db.add_event(audit_id, "program", "done", "已生成差异演示用副本",
                         "仅缩放源表 Figure 2a 的 P4:P109，原 PDF 和出版方 Excel 均未修改。")
        pipeline.enqueue(audit_id)
        return jsonify({"id": audit_id, "status": "queued"}), 202

    @app.get("/api/demo/<case>/<kind>")
    def get_demo_file(case, kind):
        """Download one packaged demo asset (xlsx, plus the incomplete PDF)."""
        allowed = {"complete": {"xlsx"}, "incomplete": {"xlsx", "pdf"}}
        if case not in allowed or kind not in allowed[case]:
            return _error("演示文件不存在", 404)
        path = demo_scope.download_path(case, kind)
        if path is None or not path.is_file():
            return _error("本机未准备好演示文件", 503)
        mimetype = ("application/pdf" if kind == "pdf"
                    else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        return send_file(str(path), mimetype=mimetype, as_attachment=True,
                         download_name=path.name)

    @app.get("/api/audits/<audit_id>")
    def get_audit(audit_id):
        audit = db.get_audit(audit_id)
        if audit is None:
            return _error("任务不存在", 404)
        return jsonify(_audit_payload(audit))

    @app.get("/api/audits/<audit_id>/bundle")
    def export_bundle(audit_id):
        audit = db.get_audit(audit_id)
        if audit is None:
            return _error("任务不存在", 404)
        try:
            response = jsonify(report_bundle.export(audit))
        except (ValueError, FileNotFoundError) as exc:
            return _error("报告或附件无法导出" if isinstance(exc, FileNotFoundError) else str(exc), 409)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/api/audits/import")
    def import_bundle():
        request.max_content_length = report_bundle.MAX_BUNDLE_BYTES
        upload = request.files.get("bundle")
        if upload is None:
            return _error("请选择要导入的 JSON 文件")
        try:
            raw = upload.stream.read(report_bundle.MAX_BUNDLE_BYTES + 1)
            if len(raw) > report_bundle.MAX_BUNDLE_BYTES:
                return _error("报告文件过大", 413)
            result = report_bundle.restore(json.loads(raw), _safe_name)
        except (ValueError, TypeError, RuntimeError, RecursionError):
            return _error("报告格式无效，或附件及证据未通过校验")
        return jsonify(result), 201

    @app.get("/api/audits/<audit_id>/pdf")
    def get_pdf(audit_id):
        audit = db.get_audit(audit_id)
        if audit is None:
            return _error("任务不存在", 404)
        path = config.audit_dir(audit_id) / "paper.pdf"
        if not path.exists():
            return _error("原始 PDF 不存在", 404)
        return send_file(str(path), mimetype="application/pdf",
                         as_attachment=False,
                         download_name=audit.get("pdf_name") or "paper.pdf")

    @app.get("/api/audits/<audit_id>/source")
    def get_source(audit_id):
        audit = db.get_audit(audit_id)
        if audit is None:
            return _error("任务不存在", 404)
        path = config.audit_dir(audit_id) / "source.bin"
        name = audit.get("source_name")
        if not name or not path.exists():
            return jsonify({"sheets": []})
        try:
            tables = sources_load(path, name)
        except Exception as exc:
            return _error("源表无法读取: %s" % exc, 500)
        return jsonify(to_jsonable({"sheets": tables}))

    @app.post("/api/audits/<audit_id>/resolve")
    def resolve(audit_id):
        audit = db.get_audit(audit_id)
        if audit is None:
            return _error("任务不存在", 404)
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return _error("需要 JSON 请求体")
        finding_id = str(payload.get("finding_id") or "").strip()
        action = str(payload.get("action") or "").strip().lower()
        choice = payload.get("choice")
        if not finding_id:
            return _error("缺少 finding_id")
        if action not in RESOLVE_ACTIONS:
            return _error("action 只能是 ai 或 human")
        finding = db.get_finding(audit_id, finding_id)
        if finding is None:
            return _error("核验项不存在", 404)
        options = finding.get("options") or []
        if choice is not None:
            choice = str(choice).strip()
            if options and choice not in {o.get("id") for o in options}:
                return _error("choice 不在候选范围内")

        if action == "ai":
            result = _resolve_with_ai(audit, finding, None)
            # Model suggestions alone do not confirm an unresolved mapping.
            updated = db.get_finding(audit_id, finding_id) or finding
            return jsonify({
                "finding": _public_finding(updated, db.get_resolutions(audit_id)),
                "status": audit["status"],
                "ai": {"ok": bool(result.get("ok")), "error": result.get("error")},
            })
        suggestion = finding.get("ai_suggestion")
        if suggestion and choice and choice == suggestion.get("choice"):
            db.update_finding(audit_id, finding_id, {
                "chosen": choice,
                "ai_suggestion": {**suggestion, "adopted": True},
            })
        db.add_event(audit_id, "human", "done", "人工确认",
                     _choice_label(options, choice) or "已确认", finding_id)

        db.set_resolution(audit_id, finding_id, action, choice,
                          _choice_label(options, choice))
        status = _recompute_status(audit_id)
        updated = db.get_finding(audit_id, finding_id) or finding
        return jsonify({
            "finding": _public_finding(updated, db.get_resolutions(audit_id)),
            "status": status,
        })

    _register_spa(app)


def sources_load(path, name):
    from . import sources
    return [{"name": t.name, "rows": t.rows}
            for t in sources.load_source(path.read_bytes(), name)]


def _choice_label(options, choice):
    if not choice:
        return None
    for option in options:
        if option.get("id") == choice:
            return option.get("label")
    return choice


def _recompute_status(audit_id):
    audit = db.get_audit(audit_id)
    if audit is None:
        return "failed"
    if audit["status"] in ("failed", "queued", "running"):
        return audit["status"]
    findings = db.get_findings(audit_id)
    resolutions = db.get_resolutions(audit_id)
    pending = [f for f in findings
               if f.get("status") == "review" and f.get("id") not in resolutions]
    status = "awaiting_review" if pending else "completed"
    if status != audit["status"]:
        db.update_audit(audit_id, status=status)
    return status


def _resolve_with_ai(audit, finding, choice):
    provider = providers.get_config(audit.get("provider_id") or None)
    if provider is None:
        db.add_event(audit["id"], "ai", "failed", "AI 复核未执行",
                     "没有可用的供应商配置", finding["id"])
        return {"ok": False, "error": "没有可用的供应商配置"}
    api_key = providers.get_api_key(provider["id"])
    if not api_key:
        db.add_event(audit["id"], "ai", "failed", "AI 复核未执行",
                     "供应商 %s 未配置 API Key" % provider.get("name"), finding["id"])
        return {"ok": False,
                "error": "供应商 %s 未配置可用的 API Key" % provider.get("name")}
    document = None
    figure = None
    try:
        from . import pdfdoc
        document = pdfdoc.load_document(config.audit_dir(audit["id"]) / "paper.pdf")
        ref_text = " ".join(r.get("label", "") for r in finding.get("pdf") or [])
        for fig in document.figures:
            if ("图 %s" % fig.number) in ref_text:
                figure = fig
                break
    except Exception:
        document = None

    result = pipeline.suggest_with_ai(audit["id"], finding, provider, api_key,
                                      document, figure)
    if not result.get("ok"):
        return {"ok": False, "error": result.get("error")}
    parsed = result.get("parsed") or {}
    raw_choice = str(parsed.get("choice") or "").strip()
    ai_choice = pipeline.safe_ai_choice(finding, raw_choice)
    if raw_choice and ai_choice is None:
        db.add_event(audit["id"], "ai", "review", "AI 建议包含推测值，已拒绝",
                     "缺失数据只能核对候选，不能用推测值补齐", finding["id"])
        return {"ok": False,
                "error": "AI 建议了缺失数据的新数值，已拒绝；请人工确认或补齐源表"}
    suggestion = {
        "provider_id": provider["id"],
        "model": provider.get("model"),
        "choice": ai_choice or None,
        "reason": parsed.get("reason") or "",
        "evidence": parsed.get("evidence") or "",
        "adopted": False,
    }
    options = finding.setdefault("options", [])
    if ai_choice and ai_choice not in {o.get("id") for o in options}:
        options.append({"id": ai_choice, "label": ai_choice})
    suggestion["adopted"] = bool(choice and choice == ai_choice)
    patch = {"options": options, "ai_suggestion": suggestion}
    if choice:
        patch["chosen"] = choice
    db.update_finding(audit["id"], finding["id"], patch)
    return {"ok": True,
            "detail": "%s（依据：%s）" % (suggestion["choice"] or "无候选",
                                      suggestion["reason"] or "未提供")}


# --------------------------------------------------------------------------- #
# static frontend
# --------------------------------------------------------------------------- #

def _register_spa(app):
    dist = config.FRONTEND_DIST

    @app.get("/")
    def index():
        return _serve_index(dist)

    @app.get("/<path:asset>")
    def assets(asset):
        if asset.startswith("api/"):
            return _error("接口不存在", 404)
        candidate = (dist / asset).resolve()
        try:
            candidate.relative_to(dist.resolve())
        except (ValueError, OSError):
            return _error("路径不合法", 404)
        if candidate.is_file():
            mime, _enc = mimetypes.guess_type(str(candidate))
            if candidate.suffix in {".js", ".mjs"}:
                # Windows often associates .mjs with text/plain. Module workers require JS MIME.
                mime = "text/javascript"
            elif candidate.suffix == ".wasm":
                mime = "application/wasm"
            return send_file(str(candidate), mimetype=mime or "application/octet-stream")
        return _serve_index(dist)


def _serve_index(dist):
    index_path = dist / "index.html"
    if index_path.is_file():
        return send_file(str(index_path), mimetype="text/html")
    return (
        "<!doctype html><meta charset='utf-8'><title>ChartAudit API</title>"
        "<body style='font-family:system-ui;padding:2rem;line-height:1.6'>"
        "<h1>ChartAudit 后端已启动</h1>"
        "<p>前端构建产物不在 %s，接口仍在 <code>/api/...</code> 正常提供。</p>"
        "<p>健康检查：<a href='/api/health'>/api/health</a></p></body>"
    ) % dist, 200, {"Content-Type": "text/html; charset=utf-8"}


# --------------------------------------------------------------------------- #
# error handlers
# --------------------------------------------------------------------------- #

def _register_errors(app):
    @app.errorhandler(404)
    def not_found(err):
        if request.path.startswith("/api/"):
            return _error("接口不存在", 404)
        return _serve_index(config.FRONTEND_DIST)

    @app.errorhandler(405)
    def method_not_allowed(err):
        return _error("方法不允许", 405)

    @app.errorhandler(413)
    def too_large(err):
        return _error("上传文件超过大小限制", 413)

    @app.errorhandler(Exception)
    def unhandled(err):
        code = getattr(err, "code", 500)
        if isinstance(code, int) and 400 <= code < 500:
            return _error(getattr(err, "description", str(err)), code)
        app.logger.exception("unhandled error")
        return _error("服务器内部错误", 500)


if __name__ == "__main__":
    main()
