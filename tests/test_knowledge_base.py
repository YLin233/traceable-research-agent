"""Engineering regressions with disposable fixtures, not a RAG question set."""
import asyncio
import hashlib
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from gpt_researcher.knowledge_base.service import KnowledgeBaseService
from gpt_researcher.knowledge_base.research import collect_evidence, write_kb_report, check_draft, config_values
from gpt_researcher.utils.report_contract import resolve_contract


class TestTokenizer:
    def __call__(self, text, **kwargs):
        return {'input_ids': list(range(len(text))), 'offset_mapping': [(i, i+1) for i in range(len(text))]}


class TestEmbedding:
    dimension = 4
    tokenizer = TestTokenizer()
    def __init__(self): self.calls = 0
    def embed(self, texts):
        self.calls += 1
        vectors = []
        for text in texts:
            raw = [v+1 for v in hashlib.sha256(text.encode()).digest()[:4]]
            length = math.sqrt(sum(v*v for v in raw))
            vectors.append([v/length for v in raw])
        return vectors


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.embedding = TestEmbedding()
        self.s = KnowledgeBaseService(self.root, self.embedding)
        self.kb = self.s.create('临时功能测试')['id']
    def tearDown(self):
        self.s.close(); self.temp.cleanup()
    def upload(self, text, name='manual.md'):
        result = self.s.upload(self.kb, name, text.encode(), background=False)
        self.assertEqual(result['status'], 'ready', result)
        return result

    def test_upload_deduplicate_search_restart(self):
        first = self.upload('# 部署\n\n唯一参数 ALPHA_RETRY 的值为 7。')
        calls = self.embedding.calls
        again = self.upload('# 部署\n\n唯一参数 ALPHA_RETRY 的值为 7。', 'renamed.md')
        self.assertEqual(first['doc'], again['doc'])
        self.assertEqual(self.embedding.calls, calls)
        for mode in ('bm25', 'dense', 'hybrid'):
            result = self.s.search(self.kb, 'ALPHA_RETRY', mode)
            self.assertEqual(len(result['hits']), 1)
        self.s.close()
        self.s = KnowledgeBaseService(self.root, self.embedding)
        self.assertEqual(len(self.s.search(self.kb, 'ALPHA_RETRY')['hits']), 1)

    def test_update_failure_preserves_old_and_delete_invalidates(self):
        original = self.upload('OLD_UNIQUE 文档内容。')
        old = self.s.search(self.kb, 'OLD_UNIQUE', 'bm25')['hits'][0]
        with patch.object(self.embedding, 'embed', side_effect=RuntimeError('simulated indexing failure')):
            failed = self.s.upload(self.kb, 'manual.md', b'NEW_BROKEN', background=False)
        self.assertEqual(failed['status'], 'failed')
        self.assertEqual(len(self.s.search(self.kb, 'OLD_UNIQUE', 'bm25')['hits']), 1)
        self.upload('NEW_UNIQUE 更新内容。')
        self.assertEqual(self.s.search(self.kb, 'OLD_UNIQUE', 'bm25')['hits'], [])
        self.assertTrue(self.s.chunk(self.kb, old['id'])['historical_version'])
        self.s.delete(self.kb, original['doc'])
        for mode in ('bm25', 'dense', 'hybrid'):
            self.assertEqual(self.s.search(self.kb, 'NEW_UNIQUE', mode)['hits'], [])
        self.assertTrue(self.s.chunk(self.kb, old['id'])['document_deleted'])

    def test_kb_isolation_even_with_identical_names(self):
        self.upload('FIRST_ONLY 专属内容')
        other = self.s.create('另一知识库')['id']
        self.s.upload(other, 'manual.md', 'SECOND_ONLY 专属内容'.encode(), background=False)
        for mode in ('bm25', 'dense', 'hybrid'):
            hits = self.s.search(self.kb, 'SECOND_ONLY', mode)['hits']
            self.assertTrue(all(h['kb'] == self.kb for h in hits))
        self.assertEqual(self.s.search(self.kb, 'SECOND_ONLY', 'bm25')['hits'], [])

    def test_pdf_page_provenance(self):
        import pymupdf
        pdf = pymupdf.open()
        pdf.new_page().insert_text((72, 72), 'PAGE_ONE unique evidence')
        pdf.new_page().insert_text((72, 72), 'PAGE_TWO other evidence')
        data = pdf.tobytes(); pdf.close()
        job = self.s.upload(self.kb, 'pages.pdf', data, background=False)
        self.assertEqual(job['status'], 'ready', job)
        self.assertEqual(self.s.search(self.kb, 'PAGE_TWO', 'bm25')['hits'][0]['page'], 2)

    def test_empty_or_invalid_pdf_and_format_visible_failure(self):
        with self.assertRaises(ValueError): self.s.upload(self.kb, 'bad.exe', b'data')
        bad = self.s.upload(self.kb, 'bad.pdf', b'not a pdf', background=False)
        self.assertEqual(bad['status'], 'failed')
        self.assertEqual(self.s.documents(self.kb), [])

    def test_source_rejection_stops_before_embedding(self):
        with patch('gpt_researcher.knowledge_base.service.source_rejection_reason', return_value='test_block'):
            job = self.s.upload(self.kb, 'blocked.txt', b'candidate', background=False)
        self.assertEqual(job['status'], 'failed')
        self.assertEqual(self.embedding.calls, 0)

    def test_path_is_generated_not_taken_from_filename(self):
        self.upload('有效内容', '../../manual.md')
        self.assertEqual(self.s.documents(self.kb)[0]['name'], 'manual.md')
        self.assertFalse((self.root.parent/'manual.md').exists())

    def test_short_document_does_not_repeat_tail_at_paragraph_boundary(self):
        text = '# Title\n\n' + 'First paragraph. '*8 + '\n\n' + 'Final paragraph. '*4
        self.upload(text)
        rows = self.s._active(self.kb)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['text'], text)

    def test_delete_cancels_queued_update(self):
        original = self.upload('OLD pending update fixture')
        with self.s.lock:
            pending = self.s.upload(self.kb, 'manual.md', b'NEW pending update fixture')
            self.s.delete(self.kb, original['doc'])
        self.s.worker.submit(lambda: None).result(timeout=30)
        self.assertEqual(self.s.job(pending['id'])['status'], 'cancelled')
        self.assertEqual(self.s.search(self.kb, 'NEW', 'hybrid')['hits'], [])

    def test_api_upload_job_search_and_preview(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from backend.server.knowledge_base import router
        app = FastAPI(); app.include_router(router)
        with patch('backend.server.knowledge_base.get_service', return_value=self.s), TestClient(app) as client:
            response = client.post(f'/api/kb/{self.kb}/documents', files={'file': ('api.md', b'API_UNIQUE evidence', 'text/markdown')})
            self.assertEqual(response.status_code, 202)
            # Synchronize the actual single-worker queue without sleep loops.
            self.s.worker.submit(lambda: None).result(timeout=30)
            job = client.get('/api/kb/jobs/'+response.json()['id']).json()
            self.assertEqual(job['status'], 'ready')
            hits = client.post(f'/api/kb/{self.kb}/search', json={'query':'API_UNIQUE','mode':'bm25'}).json()['hits']
            preview = client.get(f"/api/kb/{self.kb}/chunks/{hits[0]['id']}")
            self.assertEqual(preview.status_code, 200)
            self.assertIn('API_UNIQUE', preview.text)
            self.assertEqual(client.post('/api/kb/missing/search', json={'query':'x'}).status_code, 404)


class ResearchTests(unittest.IsolatedAsyncioTestCase):
    def make_owner(self):
        return SimpleNamespace(knowledge_base_ids=['kb'], knowledge_mode='kb_only', query='请解释配置选项',
            cfg=SimpleNamespace(language='english', source_policy='off', source_blocked_url_prefixes=[],
                smart_llm_model='test', smart_llm_provider='test', smart_token_limit=2000, llm_kwargs={}),
            websocket=SimpleNamespace(send_json=AsyncMock()), query_domains=[],
            add_research_sources=lambda s:None, add_costs=lambda c:None)

    def service(self, provenance='user_uploaded'):
        hits = [{'id':'chunk1', 'kb':'kb', 'doc':'doc', 'version':'v1','text':'配置选项控制失败重试次数。',
                 'filename':'manual.md', 'section':'配置','page':None, 'provenance_status':provenance,
                 'origin_url':None, 'final_url':None}]
        return SimpleNamespace(embedding=TestEmbedding(), search=lambda *a: {'hits':hits, 'snapshot':'frozen', 'mode':'hybrid','elapsed_ms':1})

    async def test_kb_only_never_calls_web_and_publishes_rendered_citation(self):
        r = self.make_owner()
        with patch('gpt_researcher.knowledge_base.research.get_service', return_value=self.service()), \
             patch('gpt_researcher.retrievers.tavily.tavily_search.TavilySearch.search', side_effect=AssertionError('Unexpected web call')):
            await collect_evidence(r)
        with patch('gpt_researcher.knowledge_base.research.create_chat_completion', AsyncMock(return_value='配置选项用于控制失败后的重试次数。[K1]')):
            report = await write_kb_report(r)
        self.assertIn('/api/kb/kb/chunks/chunk1', report)

    async def test_unverified_upload_cannot_claim_official_identity(self):
        r = self.make_owner(); r.query = '请根据 Python 官方文档解释配置'
        with patch('gpt_researcher.knowledge_base.research.get_service', return_value=self.service()):
            await collect_evidence(r)
        self.assertEqual(r.kb_evidence, {})

    async def test_fake_citation_retries_are_bounded_and_not_streamed(self):
        r = self.make_owner()
        with patch('gpt_researcher.knowledge_base.research.get_service', return_value=self.service()):
            await collect_evidence(r)
        model = AsyncMock(return_value='虚构引用。[K99]')
        with patch('gpt_researcher.knowledge_base.research.create_chat_completion', model):
            result = await write_kb_report(r)
        self.assertEqual(model.await_count, 3)
        self.assertIn('未通过检查', result)
        published = [c.args[0]['output'] for c in r.websocket.send_json.await_args_list if c.args[0].get('type') == 'report']
        self.assertEqual(published, [result])

    async def test_empty_context_no_llm_call(self):
        r = self.make_owner(); r.kb_evidence = {}
        with patch('gpt_researcher.knowledge_base.research.create_chat_completion', AsyncMock()) as model:
            await write_kb_report(r)
            model.assert_not_awaited()

    async def test_actual_agent_kb_entry_bypasses_web_planner(self):
        from gpt_researcher import GPTResearcher
        config = Path(__file__).resolve().parents[1] / 'config.deepseek.rag.json'
        agent = GPTResearcher(query='请解释配置选项', report_type='research_report', report_source='kb_only',
                              knowledge_base_ids=['kb'], config_path=str(config), verbose=False)
        with patch('gpt_researcher.knowledge_base.research.get_service', return_value=self.service()), \
             patch.object(agent.research_conductor, 'conduct_research', AsyncMock(side_effect=AssertionError('web planner used'))):
            context = await agent.conduct_research()
        self.assertIn('配置选项', context)

    async def test_web_fallback_stops_at_two_failed_searches(self):
        r = self.make_owner(); r.knowledge_mode = 'kb_web'
        search = unittest.mock.Mock(side_effect=RuntimeError('simulated search outage'))
        with patch('gpt_researcher.knowledge_base.research.get_service', return_value=self.service()), \
             patch('gpt_researcher.retrievers.tavily.tavily_search.TavilySearch.search', search):
            await collect_evidence(r)
        self.assertEqual(search.call_count, 2)
        self.assertEqual(list(r.kb_evidence), ['K1'])

    async def test_verified_official_snapshot_is_usable(self):
        r = self.make_owner(); r.query = '请根据 Python 官方文档解释配置'
        service = self.service('verified_fetch')
        result = service.search()
        result['hits'][0].update(origin_url='https://docs.python.org/3/library/asyncio.html',
                                 final_url='https://docs.python.org/3/library/asyncio.html')
        service.search = lambda *args:result
        with patch('gpt_researcher.knowledge_base.research.get_service', return_value=service):
            await collect_evidence(r)
        self.assertEqual(list(r.kb_evidence), ['K1'])

    def test_citation_url_injection_rejected(self):
        _, result = check_draft('说明[K1](https://evil.test)', {'K1':{}}, resolve_contract('请解释配置'))
        self.assertIn('model_generated_link', result['errors'])

    def test_config_value_rendered_from_selected_evidence(self):
        evidence = {
            'K1': {'text': 'export SERVICE_BASE="https://staging.example/api"',
                   'title': 'Staging notes', 'citation_url': '/api/kb/staging'},
            'K2': {'text': "SERVICE_BASE='http://localhost:8001/'\r\nAPI_ROOT=http://localhost:8001/v2",
                   'title': 'Local notes', 'citation_url': '/api/kb/local'},
        }
        draft = 'Use the local settings. The API uses the versioned path. [K2]'
        output, result = check_draft(draft, evidence, resolve_contract('Explain local settings'),
                                     ids=['K2:1','K2:2'], values=config_values(evidence))
        self.assertTrue(result['passed'], result)
        self.assertIn('`SERVICE_BASE=http://localhost:8001/` [K2 · Local notes](/api/kb/local)', output)
        self.assertIn('`API_ROOT=http://localhost:8001/v2`', output)
        self.assertNotIn('staging', output)
        self.assertNotIn('{{config:', output)

    def test_config_values_do_not_authorize_model_links(self):
        evidence = {'K1': {'text': 'SERVICE_BASE=https://service.example/v2\nSee https://other.example/',
                           'title': 'Manual', 'citation_url': '/api/kb/source'}}
        for draft in [
            'See https://service.example/v2 [K1]',
            'See [link](https://service.example/v2) [K1]',
            'See `https://service.example/v20` [K1]',
            'See [K1]\n```ini\nBASE=https://other.example/\n```',
            'See [K1]\n{{config:K1:2}}', 'See [K1]\n{{config:K99:1}}',
            'See [link]({{config:K1:1}}) [K1]',
        ]:
            with self.subTest(draft=draft):
                output, result = check_draft(draft, evidence, resolve_contract('Explain settings'))
                self.assertIsNone(output)
                self.assertFalse(result['passed'])

    async def test_structured_selection_repair_never_publishes_invalid_drafts(self):
        owner = self.make_owner()
        owner.kb_evidence = {'K1': {'text': 'HOST=http://localhost:7000','title':'Local','citation_url':'/local'}}
        owner.context = owner.kb_evidence['K1']['text']
        replies = [dict(status='config', body='', config_ids=['option_99']),
                   dict(status='config', body='http://localhost:7000', config_ids=['option_1']),
                   dict(status='config', body='', config_ids=['option_1'])]
        model = AsyncMock(side_effect=list(map(json.dumps,replies)))
        with patch('gpt_researcher.knowledge_base.research.create_chat_completion',model):
            report = await write_kb_report(owner)
        self.assertIn('`HOST=http://localhost:7000` [K1 · Local](/local)', report)
        self.assertIn('url_in_body',model.await_args.kwargs['messages'][-1]['content'])
        self.assertIn('Allowed IDs: option_1',model.await_args.kwargs['messages'][-1]['content'])
        self.assertNotIn('http://localhost:7000',model.await_args_list[0].kwargs['messages'][1]['content'])
        published = [c.args[0]['output'] for c in owner.websocket.send_json.await_args_list if c.args[0]['type']=='report']
        self.assertEqual(published,[report])

    async def test_refusal_control_data_never_published(self):
        for text,replies in [('HOST=http://localhost:7000', ['not JSON',
                '{"status":"insufficient","body":"INSUFFICIENT_EVIDENCE","config_ids":[]}',
                '{"status":"insufficient","body":"","config_ids":[]}']),
                ('No configuration values.', ['资料不足。\nINSUFFICIENT_EVIDENCE'])]:
            owner=self.make_owner()
            owner.kb_evidence={'K1': {'text':text,'title':'Local','citation_url':'/local'}}
            owner.context=text
            model=AsyncMock(side_effect=replies)
            with patch('gpt_researcher.knowledge_base.research.create_chat_completion',model):
                report=await write_kb_report(owner)
            self.assertEqual(model.await_count,len(replies))
            self.assertIn('资料不足',report)
            self.assertNotIn('INSUFFICIENT_EVIDENCE',report)

    async def test_multi_value_request_needs_selections_even_with_a_cited_explanation(self):
        owner = self.make_owner()
        owner.query = 'LOCAL_BASE 和 API_ROUTE 分别怎么填？路径有什么不同？'
        owner.context = 'LOCAL_BASE=http://localhost:8000/\nAPI_ROUTE=http://localhost:8000/v2'
        owner.kb_evidence = {'K1': {'text':owner.context,'title':'Development environment configuration reference',
                                    'citation_url':'/docs'}}
        body = '前者使用根路径，后者带版本前缀。[K1]'
        model = AsyncMock(side_effect=[json.dumps(dict(status=status, body=body, config_ids=ids))
                                       for status,ids in [('answer',[]),('config',['option_1']),
                                                          ('config',['option_1','option_2'])]])
        with patch('gpt_researcher.knowledge_base.research.create_chat_completion',model):
            report = await write_kb_report(owner)
        self.assertEqual(model.await_count,3)
        self.assertIn('missing_requested_config_selection',model.await_args.kwargs['messages'][-1]['content'])
        self.assertIn('`LOCAL_BASE=http://localhost:8000/`',report)
        self.assertIn('`API_ROUTE=http://localhost:8000/v2`',report)
        self.assertIn('版本前缀',report)


if __name__ == '__main__': unittest.main()
