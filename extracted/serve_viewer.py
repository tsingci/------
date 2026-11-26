"""Serve the local extraction preview page and its PDF.js module."""

import argparse
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def find_project_root():
    for parent in Path(__file__).resolve().parents:
        if (parent / "backend").is_dir() and (parent / "frontend").is_dir():
            return parent
    raise RuntimeError("找不到项目根目录（需要同时包含 backend 和 frontend 文件夹）")


PROJECT_ROOT = find_project_root()
VIEWER_PATH = "/" + str(Path(__file__).resolve().parent.relative_to(PROJECT_ROOT)).replace("\\", "/") + "/"


class ViewerHandler(SimpleHTTPRequestHandler):
    extensions_map = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".mjs": "text/javascript",
    }


def main():
    parser = argparse.ArgumentParser(
        prog="serve_viewer.py",
        description="在本地启动图表核对网页（JSON 清单 + 原 PDF）。")
    parser.add_argument("--port", type=int, default=8766, metavar="N",
                        help="监听端口，默认 %(default)s")
    args = parser.parse_args()

    handler = partial(ViewerHandler, directory=str(PROJECT_ROOT))
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler) as server:
        print("打开 http://127.0.0.1:%d%s" % (args.port, VIEWER_PATH))
        print("按 Ctrl+C 停止本地预览服务。")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\n预览服务已停止。")


if __name__ == "__main__":
    main()
