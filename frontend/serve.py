"""Serve the standalone legacy frontend without loading the research backend."""
import argparse
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
from urllib.parse import urlsplit


FRONTEND_ROOT = Path(__file__).resolve().parent
PUBLIC_FILES = {"index.html", "config.js", "scripts.js", "kb.js", "edits.js", "styles.css"}


def api_url(value: str) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment):
        raise argparse.ArgumentTypeError("Use an http(s) API URL without credentials, query or fragment")
    return value.rstrip("/")


class FrontendHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, backend_url: str, **kwargs):
        self.backend_url = backend_url
        super().__init__(*args, directory=str(FRONTEND_ROOT), **kwargs)

    def send_head(self):
        request_path = urlsplit(self.path).path
        if request_path == "/config.js":
            body = ("window.GPTR_CONFIG = " + json.dumps({"apiBaseUrl": self.backend_url}) + ";\n").encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return BytesIO(body)

        target = Path(self.translate_path(self.path)).resolve()
        if request_path == "/":
            target = FRONTEND_ROOT / "index.html"
        allowed = target in {FRONTEND_ROOT / name for name in PUBLIC_FILES}
        allowed = allowed or any(target.is_relative_to(FRONTEND_ROOT / name) for name in ("static", "vendor"))
        if not allowed or not target.is_file():
            self.send_error(404)
            return None
        return super().send_head()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3000)
    parser.add_argument("--api-url", type=api_url, default="http://127.0.0.1:8000")
    args = parser.parse_args()
    handler = partial(FrontendHandler, backend_url=args.api_url)
    with ThreadingHTTPServer((args.host, args.port), handler) as server:
        print(f"Frontend: http://{args.host}:{args.port}", flush=True)
        print(f"Backend API: {args.api_url}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
