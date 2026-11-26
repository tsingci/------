"""Serve the standalone figure-extraction preview page for any output directory.

Usage (all forms work)::

    python extracted/serve_viewer.py                       # extracted/ demo
    python extracted/serve_viewer.py outputs/新论文演示   # any output dir
    python extracted/serve_viewer.py --dir outputs/新论文演示
    python extracted/serve_viewer.py --port 8770

The HTML page and its pdf.js module are read from the folder that contains
``serve_viewer.py`` (the "viewer" folder), while the actual figures,
``manifest.json`` and source PDF are served from the selected output
directory.  That means a *standalone output directory* (one produced by
``extract_figures.py -o ...``) can be previewed directly, with no need to
copy ``index.html`` / ``serve_viewer.py`` into it.

Extra JSON endpoints used by the page (all read-only, project-root scoped):

``/_viewer_api/candidates?manifest=<rel>&filename=<name>``
    Resolve ``source_pdf``: honour a relative path first, then search the
    project for PDFs with the same basename, and report each candidate's
    name, sha256 (when it equals a requested hash or has a manifest hash),
    size and page count.  Results are sorted so same-name + same-hash wins.
``/_viewer_api/list_outputs``
    Output directories that contain a ``manifest.json`` (quick loader).
``/_viewer_api/pdf_bytes?path=<rel>``
    Raw PDF bytes for the browser to SHA-256 verify before opening (used
    for the auto-load path; the file picker path hashes locally instead).

Static files (manifest, PNGs, PDFs) are still served from the project root,
so paths that already worked keep working.
"""

import argparse
import hashlib
import json
import os
import re
import sys
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse


def find_project_root():
    for parent in Path(__file__).resolve().parents:
        if (parent / "backend").is_dir() and (parent / "frontend").is_dir():
            return parent
    raise RuntimeError("找不到项目根目录（需要同时包含 backend 和 frontend 文件夹）")


PROJECT_ROOT = find_project_root().resolve()
VIEWER_DIR = Path(__file__).resolve().parent
VIEWER_PATH = "/" + VIEWER_DIR.relative_to(PROJECT_ROOT).as_posix() + "/"

# Directories that never contain an original论文 PDF / extracted output.
PRUNE_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".venv", "venv", ".idea", ".vscode", ".runtime",
    "dist", "build", ".next", ".cache", "site-packages",
}


def _relative_project_path(path):
    """Return a project-root-relative posix path, or None if it escapes."""
    try:
        return path.resolve().relative_to(PROJECT_ROOT).as_posix()
    except (ValueError, OSError):
        return None


def _inside(path):
    return _relative_project_path(path) is not None


def _safe_rel(value):
    """Normalise a URL-supplied relative path into a project-root-scoped Path.

    Returns None for absolute paths, empty paths or anything that escapes the
    project root after normalisation (including absolute symlink targets).
    """
    if not value:
        return None
    value = unquote(str(value)).replace("\\", "/")
    if value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        return None
    candidate = (PROJECT_ROOT / value).resolve()
    try:
        candidate.relative_to(PROJECT_ROOT)
    except ValueError:
        return None
    return candidate


def _rel(path):
    return path.resolve().relative_to(PROJECT_ROOT).as_posix()


def _file_sha256(path, chunk=1 << 20):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(chunk), b""):
            digest.update(block)
    return digest.hexdigest()


def _pdf_page_count(path):
    """Page count without importing PyMuPDF (the viewer must run anywhere)."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    counts = [int(m) for m in re.findall(rb"/Type\s*/Pages\b[^>]*?/Count\s+(\d+)", data, re.S)]
    if not counts:
        counts = [len(re.findall(rb"/Type\s*/Page\b(?!s)", data))]
    return max(counts) if counts else None


def _walk_pdfs():
    """Yield PDFs under the project root, shallow paths first (deterministic)."""
    found = []
    for dirpath, dirnames, filenames in os.walk(PROJECT_ROOT, followlinks=False):
        here = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in PRUNE_DIRS and not (here / d).is_symlink()
        )
        for name in sorted(filenames):
            if name.lower().endswith(".pdf"):
                path = here / name
                try:
                    path.resolve().relative_to(PROJECT_ROOT)
                except ValueError:
                    continue  # symlink escaping the project root
                found.append(path)
    found.sort(key=lambda p: (len(p.parts), _rel(p).lower()))
    return found


def _manifest_hashes(manifest_path):
    """Return (source_pdf, sha256) read defensively from any manifest shape."""
    if not manifest_path or not manifest_path.is_file():
        return None, None
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    source = data.get("source_pdf") or data.get("source_pdf_path") or ""
    sha = (data.get("source_pdf_sha256") or data.get("pdf_sha256")
           or data.get("source_sha256") or "")
    if not source and isinstance(data.get("source"), dict):
        source = data["source"].get("path") or data["source"].get("name") or ""
        sha = sha or data["source"].get("sha256") or ""
    return str(source or ""), str(sha or "").lower()


def resolve_candidates(params):
    """Resolve PDF candidates for a manifest, honouring a relative source_pdf.

    ``source_pdf`` may be a bare name (all existing manifests), a relative
    path such as ``../论文/新论文.pdf`` (relative to the manifest's folder),
    or a project-root-relative path.  When a bare name is given, the whole
    project is searched for same-basename PDFs; a SHA-256 recorded in the
    manifest (or supplied by the client) disambiguates copies.
    """
    manifest_rel = (params.get("manifest") or [""])[0]
    manifest_path = _safe_rel(manifest_rel)
    source, manifest_sha = _manifest_hashes(manifest_path)
    requested_sha = (params.get("sha") or [""])[0].strip().lower()
    expected_sha = requested_sha or manifest_sha
    filename = (params.get("filename") or [""])[0] or source
    if not filename:
        return {"source_pdf": "", "expected_sha256": expected_sha, "candidates": [],
                "manifest": _rel(manifest_path) if manifest_path else None}
    if not filename.lower().endswith(".pdf"):
        filename += ".pdf"

    filename = filename.replace("\\", "/")
    basename = Path(filename).name
    wanted = basename.casefold()
    base_dir = (manifest_path.parent if manifest_path else PROJECT_ROOT).resolve()

    # Ordered, de-duplicated candidate list.  Relative-path interpretation of
    # source_pdf always comes first, then same-basename files, shallowest first.
    ordered = []

    def add(path, origin):
        if not path or not path.is_file():
            return
        try:
            rel = _rel(path)
        except ValueError:
            return
        if rel not in [existing[1] for existing in ordered]:
            ordered.append((path, rel, origin))

    # 1. source_pdf as a path relative to the manifest directory.
    add(_safe_rel(_relative_project_path(base_dir / filename)), "manifest-relative")
    # 2. source_pdf as a project-root-relative path (when it has folders).
    if "/" in filename:
        add(_safe_rel(filename), "project-root-relative")
    # 3. PDF shipped inside the output directory itself.
    add(_safe_rel(_relative_project_path(base_dir / basename)), "output-dir")
    # 4. Well-known paper folders, plus every same-name PDF in the project.
    for prefix in ("论文", "论文/待测试论文", "papers", "pdf"):
        add(_safe_rel(prefix + "/" + basename), "paper-folder")
    for path in _walk_pdfs():
        if path.name.casefold() == wanted:
            add(path, "search")

    candidates = []
    for path, rel, origin in ordered:
        same_name = path.name.casefold() == wanted
        info = {
            "rel": rel,
            "name": path.name,
            "origin": origin,
            "size": path.stat().st_size,
            "same_name": same_name,
            "sha256": None,
            "page_count": None,
            "sha_matches": None,
        }
        # Hashing every same-name PDF is cheap for these outputs and lets the
        # page prefer the copy the manifest was generated from.
        try:
            sha = _file_sha256(path)
            info["sha256"] = sha
            info["sha_matches"] = (sha == expected_sha) if expected_sha else None
            info["page_count"] = _pdf_page_count(path)
        except OSError:
            pass
        candidates.append(info)

    if expected_sha:
        candidates.sort(key=lambda c: (not c["sha_matches"], not c["same_name"],
                                       len(Path(c["rel"]).parts), c["rel"].lower()))
    else:
        candidates.sort(key=lambda c: (not c["same_name"],
                                       len(Path(c["rel"]).parts), c["rel"].lower()))
    return {
        "source_pdf": source or filename,
        "expected_sha256": expected_sha,
        "manifest": _rel(manifest_path) if manifest_path else None,
        "candidates": candidates,
    }


def _inside(path):
    try:
        path.resolve().relative_to(PROJECT_ROOT)
        return True
    except (ValueError, OSError):
        return False


def list_outputs():
    results = []
    for dirpath, dirnames, filenames in os.walk(PROJECT_ROOT, followlinks=False):
        here = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in PRUNE_DIRS and not (here / d).is_symlink()
        )
        if "manifest.json" not in filenames:
            continue
        manifest = here / "manifest.json"
        source, sha = _manifest_hashes(manifest)
        results.append({
            "dir": _rel(here),
            "manifest": _rel(manifest),
            "source_pdf": source,
            "source_pdf_sha256": sha,
        })
        # an output dir rarely contains nested output dirs; keep walking for
        # completeness but skip the heavy frontend/node_modules branch
    results.sort(key=lambda item: (len(Path(item["dir"]).parts), item["dir"].lower()))
    return {"outputs": results}


class ViewerHandler(SimpleHTTPRequestHandler):
    extensions_map = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".mjs": "text/javascript",
        ".json": "application/json; charset=utf-8",
        ".pdf": "application/pdf",
    }

    def __init__(self, *args, output_dir=None, **kwargs):
        self.output_dir = Path(output_dir).resolve() if output_dir else VIEWER_DIR
        super().__init__(*args, directory=str(PROJECT_ROOT), **kwargs)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/_viewer_api/candidates":
            return self._json(resolve_candidates(parse_qs(parsed.query)))
        if parsed.path == "/_viewer_api/list_outputs":
            return self._json(list_outputs())
        if parsed.path == "/_viewer_api/config":
            return self._json({
                "viewer_dir": _rel(VIEWER_DIR),
                "default_dir": _rel(self.output_dir),
                "project_root": str(PROJECT_ROOT),
            })
        # PDF bytes for client-side SHA verification of an auto-loaded PDF;
        # the file-picker path hashes its own ArrayBuffer locally instead.
        if parsed.path == "/_viewer_api/pdf_bytes":
            target = _safe_rel((parse_qs(parsed.query).get("path") or [""])[0])
            if not target or not target.is_file() or target.suffix.lower() != ".pdf":
                return self._json({"error": "PDF 不存在或路径无效"}, 404)
            try:
                data = target.read_bytes()
            except OSError as exc:
                return self._json({"error": str(exc)}, 500)
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return
        # The viewer HTML (and pdf.js module URLs) live in the viewer folder,
        # even when previewing another output directory.
        if parsed.path in ("/", "/index.html", VIEWER_PATH, VIEWER_PATH + "index.html"):
            self.path = VIEWER_PATH + "index.html" + (("?" + parsed.query) if parsed.query else "")
        return super().do_GET()

    def _json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        # No caching: manifests and PDFs may be regenerated between runs.
        # Avoid a duplicate header for the endpoints that set it themselves.
        if not any(line.lower().startswith(b"cache-control:")
                   for line in self._headers_buffer):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, fmt, *args):
        # Keep API errors visible, but don't spam the console for every PNG.
        if "404" in (fmt % args) or "500" in (fmt % args):
            super().log_message(fmt, *args)


def resolve_output_dir(value):
    if value is None:
        return VIEWER_DIR
    raw = Path(value).expanduser()
    candidate = raw if raw.is_absolute() else (Path.cwd() / raw)
    candidate = candidate.resolve()
    if not candidate.is_dir():
        raise SystemExit("输出目录不存在：%s" % candidate)
    try:
        candidate.relative_to(PROJECT_ROOT)
    except ValueError:
        raise SystemExit("输出目录必须位于项目根目录下：%s\n项目根目录：%s"
                         % (candidate, PROJECT_ROOT))
    return candidate


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="serve_viewer.py",
        description="在本地启动图表核对网页（任意输出目录的 JSON 清单 + 原 PDF）。")
    parser.add_argument("dir", nargs="?", metavar="输出目录",
                        help="要预览的输出目录（含 manifest.json），默认脚本所在的 extracted/")
    parser.add_argument("--dir", dest="dir_opt", metavar="输出目录",
                        help="同位置参数；预览其它论文的输出目录，如 outputs/新论文演示")
    parser.add_argument("--port", type=int, default=8766, metavar="N",
                        help="监听端口，默认 %(default)s")
    args = parser.parse_args(argv)

    output_dir = resolve_output_dir(args.dir_opt or args.dir)
    rel_dir = _rel(output_dir)
    manifest_ok = (output_dir / "manifest.json").is_file()
    url = "http://127.0.0.1:%d/?dir=%s" % (args.port, quote(rel_dir, safe="/"))

    handler = partial(ViewerHandler, output_dir=str(output_dir))
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler) as server:
        print("输出目录：%s%s" % (output_dir, "" if manifest_ok else "（注意：未找到 manifest.json）"))
        print("打开 %s" % url)
        print("也可直接打开 http://127.0.0.1:%d%s （默认 extracted/ 演示）"
              % (args.port, VIEWER_PATH))
        print("按 Ctrl+C 停止本地预览服务。")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\n预览服务已停止。")


if __name__ == "__main__":
    main()
