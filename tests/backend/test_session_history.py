"""Persistent-session regression tests; model responses are mocked, no API cost."""

import importlib
import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, AsyncMock
from uuid import uuid4

from test_split_frontend import backend_client


class SessionHistoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "reports.json"
        self.env = patch.dict(os.environ, {"REPORT_STORE_PATH": str(self.path)})
        self.env.start()
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(self.env.stop)

    def test_complete_session_survives_backend_restart(self):
        report = {
            "id": "persisted-session", "question": "Battery research", "answer": "## Report\n42 percent.",
            "chatMessages": [{"role": "user", "content": "Why?"}, {"role": "assistant", "content": "Evidence."}],
            "links": {"md": "outputs/test.md"}, "progressEvents": [{"type": "logs", "output": "Searching"}],
            "settings": {"reportType": "detailed_report"},
        }
        trace_id = str(uuid4())
        with backend_client(False) as client:
            response = client.post("/api/reports", json=report, headers={"X-Trace-Id": trace_id})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["X-Trace-Id"], trace_id)
        with backend_client(False) as client:
            restored = client.get("/api/reports/persisted-session").json()["report"]
            for key, value in report.items():
                self.assertEqual(restored[key], value)
            self.assertEqual(len(client.get("/api/reports").json()["reports"]), 1)

    def test_new_reports_without_ids_get_unique_ids(self):
        with backend_client(False) as client:
            first = client.post("/api/reports", json={"answer": "One"}).json()["id"]
            second = client.post("/api/reports", json={"answer": "Two"}).json()["id"]
            self.assertNotEqual(first, second)

    def test_http_chat_persists_and_retry_does_not_call_model_twice(self):
        calls = []

        class Agent:
            def __init__(self, report, **kwargs):
                self.report = report

            async def chat(self, messages, websocket=None):
                calls.append((self.report, messages))
                return "Answer based on saved evidence", []

        with backend_client(False) as client:
            module = importlib.import_module("backend.server.app")
            client.post("/api/reports", json={"id": "chat-session", "answer": "Persisted report evidence"})
            message = {"id": "message-1", "role": "user", "content": "Explain the evidence"}
            with patch.object(module, "ChatAgentWithMemory", Agent):
                first = client.post("/api/reports/chat-session/chat", json=message).json()
                retry = client.post("/api/reports/chat-session/chat", json=message).json()
                follow_up = client.post("/api/reports/chat-session/chat", json={
                    "id": "message-2", "role": "user", "content": "Can you elaborate?",
                }).json()
            self.assertEqual(first["response"]["id"], retry["response"]["id"])
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0][0], "Persisted report evidence")
            self.assertEqual(len(calls[1][1]), 3)
            self.assertEqual(len(follow_up["chatMessages"]), 4)
            # A late initial browser save must not wipe committed conversation.
            client.post("/api/reports", json={"id": "chat-session", "chatMessages": []})
            self.assertEqual(len(client.get("/api/reports/chat-session/chat").json()["chatMessages"]), 4)
        with backend_client(False) as client:
            self.assertEqual(len(client.get("/api/reports/chat-session/chat").json()["chatMessages"]), 4)

    def test_websocket_chat_uses_and_saves_the_same_persistent_session(self):
        class Agent:
            def __init__(self, report, **kwargs):
                if report != "Actual saved report":
                    raise AssertionError("WebSocket did not use the persisted report")

            async def chat(self, messages, websocket=None):
                return "Saved answer", []

        with backend_client(False) as client:
            module = importlib.import_module("server.server_utils")
            client.post("/api/reports", json={"id": "ws-session", "answer": "Actual saved report"})
            with patch.object(module, "ChatAgentWithMemory", Agent):
                with client.websocket_connect("/ws") as socket:
                    socket.send_text("chat " + json.dumps({
                        "research_id": "ws-session", "message_id": "ws-message",
                        "message": "What is in the report?", "report": "Stale browser report",
                    }))
                    response = socket.receive_json()
            self.assertEqual(response["content"], "Saved answer")
            self.assertEqual(response["research_id"], "ws-session")
            self.assertEqual(len(client.get("/api/reports/ws-session/chat").json()["chatMessages"]), 2)

    def test_corrupt_store_is_not_silently_overwritten(self):
        original = b'{"broken JSON"'
        self.path.write_bytes(original)
        with backend_client(False) as client:
            response = client.post("/api/reports", json={"id": "new", "answer": "Do not overwrite"})
            self.assertEqual(response.status_code, 500)
            self.assertEqual(self.path.read_bytes(), original)

    def test_report_generation_is_persisted_before_notifying_the_browser(self):
        class Logs:
            def __init__(self, *args):
                self.log_file = "outputs/offline-log.json"

            async def send_json(self, data):
                pass

        with backend_client(False) as client:
            app = importlib.import_module("backend.server.app")
            commands = importlib.import_module("server.server_utils")
            with (
                patch.object(commands, "CustomLogsHandler", Logs),
                patch.object(app.manager, "start_streaming", AsyncMock(return_value="Generated report body")),
                patch.object(commands, "generate_report_files", AsyncMock(return_value={"md": "outputs/report.md"})),
            ):
                with client.websocket_connect("/ws") as socket:
                    socket.send_text("start " + json.dumps({
                        "task": "Offline task", "report_type": "research_report",
                        "research_id": "generated-session", "tone": "Objective",
                    }))
                    response = socket.receive_json()
                    self.assertEqual(response["type"], "path")
                    self.assertEqual(response["research_id"], "generated-session")
                    saved = client.get("/api/reports/generated-session").json()["report"]
                    self.assertEqual(saved["answer"], "Generated report body")
                    self.assertEqual(saved["links"]["md"], "outputs/report.md")

    def test_concurrent_turns_for_one_report_are_serialized(self):
        from backend.server.report_store import ReportStore
        from backend.server.report_sessions import complete_report_chat
        seen = []

        class Agent:
            def __init__(self, **kwargs):
                pass

            async def chat(self, messages, websocket=None):
                seen.append(len(messages))
                await asyncio.sleep(0.01)
                return "Serialized answer", []

        async def run():
            store = ReportStore(self.path)
            await store.upsert_report("concurrent", {"id": "concurrent", "answer": "Report", "chatMessages": []})
            await asyncio.gather(*[
                complete_report_chat(store, "concurrent", [{"id": str(i), "role": "user", "content": f"Question {i}"}], Agent)
                for i in range(2)
            ])
            self.assertEqual(seen, [1, 3])
            self.assertEqual(len((await store.get_report("concurrent"))["chatMessages"]), 4)

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
