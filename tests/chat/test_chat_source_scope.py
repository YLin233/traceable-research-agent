"""Follow-up inherits server-stored scope and cannot invent a web fallback."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend.chat.chat import ChatAgentWithMemory
from backend.server.report_store import ReportStore
from backend.server.report_sessions import complete_report_chat


class ChatSourceTests(unittest.IsolatedAsyncioTestCase):
    def agent(self, mode='kb_only', ids=None):
        agent = ChatAgentWithMemory.__new__(ChatAgentWithMemory)
        agent.report = '旧报告中的重试次数为 3。'
        agent.report_source = mode
        agent.knowledge_base_ids = ['bound-kb'] if ids is None else ids
        agent.report_question = '星舟服务部署说明'
        agent.config = SimpleNamespace(smart_llm_model='fake', smart_llm_provider='fake',
            llm_kwargs={}, smart_token_limit=2000, temperature=0)
        return agent

    async def test_latest_kb_answer_is_published_without_web_tool(self):
        researcher = SimpleNamespace(cfg=SimpleNamespace(language='English'),
            conduct_research=AsyncMock(), write_report=AsyncMock(return_value='重试 5 次。[K1](source)'),
            kb_snapshot='new-version', kb_evidence={'K1':{'title':'guide.md','citation_url':'/api/kb/bound-kb/chunks/1'}})
        async def completion(**kwargs):
            self.assertEqual([t.name for t in kwargs['tools']], ['answer_knowledge_question'])
            self.assertFalse(kwargs['allow_fallback'])
            await kwargs['tools'][0].ainvoke({})
            return '无依据的模型改写', []
        with patch('gpt_researcher.GPTResearcher', return_value=researcher) as factory, patch(
                'backend.chat.chat.create_chat_completion_with_tools', side_effect=completion):
            answer, metadata = await self.agent().chat([{'role':'user','content':'最大重试次数是多少？'}])
        self.assertEqual(answer, '重试 5 次。[K1](source)')
        self.assertEqual(factory.call_args.kwargs['report_source'], 'kb_only')
        self.assertEqual(factory.call_args.kwargs['knowledge_base_ids'], ['bound-kb'])
        self.assertIn('星舟', factory.call_args.kwargs['query'])
        self.assertEqual(metadata[0]['snapshot'], 'new-version')

    async def test_no_tool_response_still_requires_kb_and_failure_is_closed(self):
        researcher = SimpleNamespace(cfg=SimpleNamespace(), conduct_research=AsyncMock(side_effect=KeyError('deleted')))
        with patch('gpt_researcher.GPTResearcher', return_value=researcher), patch(
                'backend.chat.chat.create_chat_completion_with_tools', new=AsyncMock(return_value=('编造回答', []))):
            answer, _ = await self.agent().chat([{'role':'user','content':'端口是什么？'}])
        self.assertIn('知识库追问暂时失败', answer)
        researcher.conduct_research.assert_awaited_once()

    async def test_missing_binding_and_direct_search_guard(self):
        with patch('backend.chat.chat.create_chat_completion_with_tools', new=AsyncMock()) as completion:
            answer, _ = await self.agent(ids=[]).chat([{'role':'user','content':'端口？'}])
        self.assertIn('缺少有效的知识库绑定', answer)
        completion.assert_not_awaited()
        self.assertEqual(self.agent().quick_search('secret question')['results'], [])

    async def test_kb_web_keeps_bound_mode(self):
        researcher = SimpleNamespace(cfg=SimpleNamespace(), conduct_research=AsyncMock(),
            write_report=AsyncMock(return_value='当前知识库与网页证据'), kb_evidence={})
        with patch('gpt_researcher.GPTResearcher', return_value=researcher) as factory, patch(
                'backend.chat.chat.create_chat_completion_with_tools', new=AsyncMock(return_value=('', []))):
            await self.agent('kb_web').chat([{'role':'user','content':'最新信息是什么？'}])
        self.assertEqual(factory.call_args.kwargs['report_source'], 'kb_web')

    async def test_http_and_ws_shared_session_bind_stored_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ReportStore(Path(tmp) / 'reports.json')
            await store.upsert_report('r', {'answer':'旧报告', 'question':'星舟', 'settings':{
                'reportSource':'kb_only','knowledgeBaseIds':['saved-kb']}})
            agent = SimpleNamespace(chat=AsyncMock(return_value=('根据知识库回答', [])))
            await complete_report_chat(store, 'r', [{'role':'user','content':'问题'}], lambda **kwargs: agent)
            self.assertEqual(agent.report_source, 'kb_only')
            self.assertEqual(agent.knowledge_base_ids, ['saved-kb'])
            self.assertEqual(agent.report_question, '星舟')
            restored = ReportStore(Path(tmp) / 'reports.json')
            await complete_report_chat(restored, 'r', [{'role':'user','content':'继续'}], lambda **kwargs: agent)
            self.assertEqual(agent.knowledge_base_ids, ['saved-kb'])

    async def test_legacy_kb_report_cannot_default_to_web(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ReportStore(Path(tmp) / 'reports.json')
            await store.upsert_report('r', {'answer':'引用 /api/kb/old/chunks/1', 'settings':{'reportType':'research_report'}})
            agent = SimpleNamespace(chat=AsyncMock(return_value=('缺少绑定', [])))
            await complete_report_chat(store, 'r', [{'role':'user','content':'问题'}], lambda **kwargs: agent)
            self.assertEqual(agent.report_source, 'kb_only')
            self.assertEqual(agent.knowledge_base_ids, [])


if __name__ == '__main__':
    unittest.main()
