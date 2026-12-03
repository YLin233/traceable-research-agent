"""Draft/confirm regressions with isolated real stores and deterministic model calls."""
import asyncio
import tempfile
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.server.document_edits import EditService, DraftRequest, router_for, apply_replacements
from backend.server.report_store import ReportStore
from gpt_researcher.knowledge_base.service import KnowledgeBaseService
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_knowledge_base import TestEmbedding


class EditTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.reports = ReportStore(self.root / 'reports.json')
        self.kb = KnowledgeBaseService(self.root / 'kb', TestEmbedding())
        self.service = EditService(self.reports, self.root / 'edits.sqlite3', lambda: self.kb)
        self.target = dict(kind='report', document_id='r', knowledge_base_id=None)
        await self.reports.upsert_report('r', {'answer': '旧结论 [1](https://example.org)', 'chatMessages': []})

    async def asyncTearDown(self):
        self.kb.close()
        self.temp.cleanup()

    async def draft(self, target=None, old='旧结论', new='新结论'):
        tools, drafts = self.service.tools(target or self.target)
        await tools[0].ainvoke({})
        await tools[1].ainvoke({'replacements': [{'old_text': old, 'new_text': new}]})
        return drafts[0]

    async def test_report_confirm_idempotency_restart_and_chat(self):
        draft = await self.draft()
        self.assertIn('旧结论', (await self.reports.get_report('r'))['answer'])
        first, second = await asyncio.gather(self.service.commit(draft['id']), self.service.commit(draft['id']))
        self.assertEqual(first['result'], second['result'])
        await self.reports.save_chat('r', [{'role':'user', 'content':'hi'}])
        report = await self.reports.get_report('r')
        self.assertEqual(report['editRevision'], 1)
        self.assertIn('新结论', report['answer'])
        self.assertIn('/markdown', report['links']['md'])
        # Crash recovery after report publication but before draft status update.
        self.service.put(draft)
        restarted = EditService(self.reports, self.root / 'edits.sqlite3', lambda: self.kb)
        self.assertEqual((await restarted.commit(draft['id']))['result']['revision'], 1)

    async def test_report_conflict_and_stale_browser(self):
        a, b = await self.draft(), await self.draft(new='另一结论')
        stale = await self.reports.get_report('r')
        await self.service.commit(a['id'])
        with self.assertRaises(ValueError): await self.service.commit(b['id'])
        with self.assertRaises(ValueError): await self.reports.upsert_report('r', stale)
        await self.reports.delete_report('r')
        with self.assertRaises(KeyError): await self.service.commit(b['id'])

    async def test_tool_read_required_citations_and_ambiguous_patch(self):
        tools, drafts = self.service.tools(self.target)
        args = {'replacements':[{'old_text':'旧结论','new_text':'新结论'}]}
        with self.assertRaises(ValueError): await tools[1].ainvoke(args)
        await tools[0].ainvoke({})
        with self.assertRaises(ValueError):
            await tools[1].ainvoke({'replacements':[{'old_text':'https://example.org','new_text':'https://evil.invalid'}]})
        self.assertEqual(drafts, [])
        with self.assertRaises(ValueError): apply_replacements('重复重复', [{'old_text':'重复','new_text':'新'}])
        with self.assertRaises(ValueError): apply_replacements('abc', [{'old_text':'ab','new_text':'x'}, {'old_text':'bc','new_text':'y'}])

    async def test_kb_edit_success_failure_conflict_scope(self):
        kb = self.kb.create('test')['id']
        job = self.kb.upload(kb, 'guide.md', '旧结论'.encode(), background=False)
        target = dict(kind='knowledge', document_id=job['doc'], knowledge_base_id=kb)
        a, b = await self.draft(target), await self.draft(target, new='另一结论')
        result = await self.service.commit(a['id'])
        self.assertEqual(result['status'], 'committed')
        self.assertEqual(self.kb.read_editable(kb, job['doc'])['text'], '新结论')
        with self.assertRaises(ValueError): await self.service.commit(b['id'])
        self.service.put(a)
        await self.service.commit(a['id'])
        self.assertEqual(len(self.kb.jobs(kb)), 2)
        failed = await self.draft(target, old='新结论', new='索引失败的新内容')
        with patch.object(self.kb.embedding, 'embed', side_effect=RuntimeError('embedding failed')):
            outcome = await self.service.commit(failed['id'])
        self.assertEqual(outcome['status'], 'failed')
        self.assertEqual(self.kb.read_editable(kb, job['doc'])['text'], '新结论')
        self.assertEqual((await self.service.commit(failed['id']))['status'], 'failed')
        other = self.kb.create('other')['id']
        with self.assertRaises(KeyError): self.kb.read_editable(other, job['doc'])

    async def test_http_confirmation_and_model_tool_dispatch(self):
        async def fake_model(**kwargs):
            self.assertFalse(kwargs['allow_fallback'])
            await kwargs['tools'][0].ainvoke({})
            await kwargs['tools'][1].ainvoke({'replacements':[{'old_text':'旧结论','new_text':'新结论'}]})
            return '草稿已生成', []
        app = FastAPI()
        app.include_router(router_for(self.service))
        with TestClient(app) as client, patch('gpt_researcher.utils.tools.create_chat_completion_with_tools', side_effect=fake_model):
            response = client.post('/api/edits/drafts', json={**self.target, 'instruction':'修改结论'})
            self.assertEqual(response.status_code, 200, response.text)
            draft = response.json()
            path = f"/api/edits/{draft['id']}/commit"
            self.assertEqual(client.post(path, json={}).status_code, 422)
            self.assertEqual(client.post(path, json={'confirmed':False}).status_code, 422)
            self.assertEqual(client.post(path, json={'confirmed':True}).json()['status'], 'committed')
            self.assertEqual(client.post('/api/edits/list', json=self.target).json()[0]['id'], draft['id'])

    async def test_main_app_stale_snapshot_and_current_download(self):
        from test_split_frontend import backend_client
        import importlib
        with patch.dict(os.environ, {'REPORT_STORE_PATH':str(self.root / 'app-reports.json')}), backend_client(True) as client:
            module = importlib.import_module('backend.server.app')
            self.assertEqual(client.post('/api/reports', json={'id':'r','answer':'旧结论'}).status_code, 200)
            tools, drafts = module.edit_service.tools(self.target)
            await tools[0].ainvoke({})
            await tools[1].ainvoke({'replacements':[{'old_text':'旧结论','new_text':'新结论'}]})
            saved = client.post(f"/api/edits/{drafts[0]['id']}/commit", json={'confirmed':True})
            self.assertEqual(saved.status_code, 200, saved.text)
            for method in (client.post, client.put):
                route = '/api/reports' if method == client.post else '/api/reports/r'
                self.assertEqual(method(route, json={'id':'r','answer':'旧结论'}).status_code, 409)
            self.assertEqual(client.get('/api/reports/r/markdown').text, '新结论')
            self.assertEqual(client.get('/edits.js').status_code, 200)


if __name__ == '__main__':
    unittest.main()
