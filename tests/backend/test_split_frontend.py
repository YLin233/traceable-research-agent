"""Offline HTTP/WebSocket integration checks for split and combined deployment.

Run with Python's standard library (no pytest needed):
python -m unittest discover -s tests/backend -p test_split_frontend.py -v
"""

from contextlib import contextmanager
from functools import partial
from html.parser import HTMLParser
import importlib
import importlib.util
import json
import os
from pathlib import Path
from http.server import ThreadingHTTPServer
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urljoin
from urllib.request import urlopen

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]


class Assets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        key = {"script": "src", "link": "href", "img": "src"}.get(tag)
        if key and values.get(key):
            self.urls.append(values[key])


@contextmanager
def backend_client(serve_frontend):
    with patch.dict(os.environ, {
        "SERVE_FRONTEND": str(serve_frontend).lower(),
        "CORS_ALLOW_ORIGINS": "http://127.0.0.1:3000,http://localhost:3000",
        "LANGCHAIN_TRACING_V2": "false",
        "LANGSMITH_TRACING": "false",
    }):
        module = importlib.import_module("backend.server.app")
        module = importlib.reload(module)
        with TestClient(module.app) as client:
            yield client


class SplitBackendTests(unittest.TestCase):
    def test_api_only_serves_api_docs_and_outputs_without_ui(self):
        with backend_client(False) as client:
            self.assertEqual(client.get("/").json()["frontend"], "separate")
            for url in ("/site/index.html", "/static/favicon.ico", "/scripts.js", "/config.js"):
                self.assertEqual(client.get(url).status_code, 404)
            self.assertEqual(client.get("/docs").status_code, 200)
            # Output files remain a backend responsibility in API-only mode.
            with tempfile.NamedTemporaryFile(dir=ROOT / "outputs", suffix=".txt", delete=False) as handle:
                handle.write(b"offline output test")
                output = Path(handle.name)
            try:
                response = client.get(f"/outputs/{output.name}")
                self.assertEqual(response.content, b"offline output test")
            finally:
                output.unlink()

    def test_cors_accepts_the_frontend_origin(self):
        with backend_client(False) as client:
            response = client.options("/api/reports", headers={
                "Origin": "http://127.0.0.1:3000",
                "Access-Control-Request-Method": "GET",
            })
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["access-control-allow-origin"], "http://127.0.0.1:3000")

    def test_separate_frontend_can_open_backend_websocket_without_a_model_call(self):
        with backend_client(False) as client:
            with client.websocket_connect("/ws", headers={"origin": "http://127.0.0.1:3000"}) as socket:
                socket.send_text("ping")
                self.assertEqual(socket.receive_text(), "pong")

    def test_combined_mode_still_serves_all_page_assets(self):
        with backend_client(True) as client:
            response = client.get("/")
            self.assertEqual(response.status_code, 200)
            parser = Assets()
            parser.feed(response.text)
            self.assertGreater(len(parser.urls), 4)
            for url in parser.urls:
                self.assertEqual(client.get(urljoin("/", url)).status_code, 200, url)


class StandaloneFrontendTests(unittest.TestCase):
    def test_frontend_serves_only_public_assets_and_supplies_backend_configuration(self):
        spec = importlib.util.spec_from_file_location("standalone_frontend", ROOT / "frontend/serve.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        handler = partial(module.FrontendHandler, backend_url="http://127.0.0.1:8000")
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}/"
            try:
                with urlopen(base) as response:
                    parser = Assets()
                    parser.feed(response.read().decode())
                for url in parser.urls:
                    with urlopen(urljoin(base, url)) as response:
                        self.assertEqual(response.status, 200)
                with urlopen(base + "config.js") as response:
                    body = response.read().decode()
                    config = json.loads(body.removeprefix("window.GPTR_CONFIG = ").strip().removesuffix(";"))
                    self.assertEqual(config, {"apiBaseUrl": "http://127.0.0.1:8000"})
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                for url in (".env", "serve.py", "nextjs/package.json", "static/../serve.py"):
                    with self.assertRaises(HTTPError) as error:
                        urlopen(base + url)
                    self.assertEqual(error.exception.code, 404)
            finally:
                server.shutdown()
                thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
