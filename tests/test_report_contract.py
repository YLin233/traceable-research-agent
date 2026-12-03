import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from gpt_researcher.utils.report_contract import resolve_contract, validate_report, allowed_url
from gpt_researcher.utils.task_sources import filter_sources
from gpt_researcher.actions.report_generation import generate_report
from gpt_researcher.prompts import PromptFamily

QUERY = '请根据 Python 官方文档，解释协程、Task 和 Future。给出 asyncio.create_task() 并发示例，说明输出顺序，报告控制在 800 字以内。'
URL = 'https://docs.python.org/3/library/asyncio-task.html'
GOOD = '''# 协程与任务
协程是可以挂起的计算，调用异步函数得到协程对象；任务负责调度协程；Future 表示将来的结果。[官方说明](https://docs.python.org/3/library/asyncio-task.html)

```python
import asyncio

async def work(delay, text):
    await asyncio.sleep(delay)
    print(text)

async def main():
    a = asyncio.create_task(work(1, "hello"))
    b = asyncio.create_task(work(2, "world"))
    print("start")
    await a
    await b
    print("end")

asyncio.run(main())
```

默认非立即执行的任务工厂下，创建任务只安排调度；主协程让出执行权后任务才开始。输出依次为 start、hello、world、end，总时长约两秒，具体时间受调度影响。
'''


class ContractTests(unittest.TestCase):
    def test_original_requirements_override_defaults(self):
        c = resolve_contract(QUERY)
        self.assertEqual((c.language, c.max_length, c.allowed_hosts), ('chinese', 800, ('docs.python.org',)))
        prompt = PromptFamily.generate_report_prompt(QUERY, URL, 'web', total_words=1200)
        self.assertNotIn('at least 1200', prompt)
        self.assertNotIn('as long as you can', prompt)
        self.assertIn('language: chinese', prompt)
        self.assertTrue(validate_report(GOOD, c, URL)['passed'])

    def test_explicit_english_and_generic_limits(self):
        c = resolve_contract('请用英文解释协程，最多 250 words')
        self.assertEqual((c.language, c.max_length, c.length_unit), ('english', 250, 'words'))
        self.assertEqual(resolve_contract('Explain scheduling in English, at most 100 words').max_length, 100)
        self.assertEqual(resolve_contract('报告不超过300字').max_length, 300)

    def test_other_topics_and_explicit_domain(self):
        self.assertEqual(resolve_contract('根据 PostgreSQL 官方文档解释事务').allowed_hosts, ('www.postgresql.org',))
        self.assertEqual(resolve_contract('only cite docs.example.org for this answer').allowed_hosts, ('docs.example.org',))
        self.assertEqual(resolve_contract('请根据某个新框架的官方文档解释功能').allowed_hosts, ())
        self.assertEqual(resolve_contract('请根据Python官方文档提供示例').allowed_hosts, ('docs.python.org',))
        self.assertEqual(resolve_contract('仅引用docs.example.org，解释接口').allowed_hosts, ('docs.example.org',))

    def test_context_list_does_not_pollute_url_with_python_repr_quotes(self):
        self.assertTrue(validate_report(GOOD, resolve_contract(QUERY), [URL])['passed'])

    def test_original_language_references_do_not_fail_chinese_prose_check(self):
        contract = resolve_contract('请用中文解释研究结论')
        references = '\n## References\n' + ('Original English source title and author information.\n' * 30)
        self.assertTrue(validate_report('这段正文使用中文解释研究结论。' + references, contract, '')['passed'])
        self.assertIn('language_mismatch', validate_report('This body is entirely English.' + references, contract, '')['errors'])
        # Bibliography still consumes the length budget even though it does not
        # determine the language of the explanatory prose.
        short = resolve_contract('请用中文解释研究结论，不超过100字')
        self.assertIn('length_exceeded', validate_report('正文使用中文。' + references, short, '')['errors'])

    def test_host_identity(self):
        for url in ['https://docs.python.org.evil.test/a', 'https://docs.python.org@evil.test/a',
                    'https://docs.pythonlang.cn/a', 'https://evil.test/?u=https://docs.python.org',
                    'https://docs.python.org:bad/a']:
            self.assertFalse(allowed_url(url, ('docs.python.org',)), url)

    def test_language_length_and_syntax_fail_independently(self):
        c = resolve_contract(QUERY)
        english = 'An English report. ' * 100
        result = validate_report(english, c, URL)
        self.assertIn('language_mismatch', result['errors'])
        self.assertIn('length_exceeded', result['errors'])
        broken = GOOD.replace('    await asyncio.sleep(delay)', 'await asyncio.sleep(delay)')
        self.assertIn('python_syntax_error', validate_report(broken, c, URL)['errors'])
        self.assertIn('unclosed_code_fence', validate_report(GOOD + '\n```python\nx=1', c, URL)['errors'])

    def test_mirror_invented_and_reference_only_citations(self):
        c = resolve_contract(QUERY)
        self.assertIn('non_allowed_citation', validate_report(GOOD.replace('docs.python.org', 'docs.pythonlang.cn'), c, URL)['errors'])
        self.assertIn('citation_not_in_context', validate_report(GOOD.replace('/asyncio-task.html', '/invented.html'), c, URL)['errors'])
        body, rest = GOOD.split('[官方说明]')
        ref_only = body + rest[rest.index('\n'):] + '\n## 参考文献\n[文档](' + URL + ')'
        self.assertIn('missing_body_citation', validate_report(ref_only, c, URL)['errors'])


class PipelineTests(unittest.IsolatedAsyncioTestCase):
    def config(self):
        return SimpleNamespace(language='english', total_words=1200, report_format='markdown',
                               smart_llm_model='test', smart_llm_provider='test',
                               smart_token_limit=4000, llm_kwargs={})

    async def generate(self, mock, websocket=None, context=URL, query=QUERY):
        with patch('gpt_researcher.actions.report_generation.create_chat_completion', mock):
            return await generate_report(query=query, context=context, agent_role_prompt='researcher',
                                         report_type='research_report', tone=None, report_source='web',
                                         websocket=websocket, cfg=self.config())

    async def test_repair_then_publish_only_valid_report(self):
        mock = AsyncMock(side_effect=['English ' * 900, GOOD])
        ws = SimpleNamespace(send_json=AsyncMock())
        result = await self.generate(mock, ws)
        self.assertEqual(result, GOOD)
        self.assertEqual(mock.await_count, 2)
        messages = [c.args[0] for c in ws.send_json.await_args_list]
        self.assertEqual([m['output'] for m in messages if m['type'] == 'report'], [GOOD])
        self.assertEqual([m['metadata']['passed'] for m in messages if m.get('content') == 'report_validation'], [False, True])
        for call in mock.await_args_list:
            self.assertFalse(call.kwargs['stream'])
            self.assertIsNone(call.kwargs['websocket'])
            self.assertEqual(call.kwargs['max_attempts'], 1)

    async def test_failure_stops_after_two_repairs(self):
        mock = AsyncMock(return_value='Bad draft')
        result = await self.generate(mock)
        self.assertEqual(mock.await_count, 3)
        self.assertIn('报告未通过检查', result)
        self.assertNotIn('Bad draft', result)

    async def test_missing_official_evidence_stops_before_model(self):
        mock = AsyncMock()
        result = await self.generate(mock, context='https://docs.pythonlang.cn/3/library/asyncio-task.html')
        mock.assert_not_awaited()
        self.assertIn('未生成报告', result)

    async def test_unknown_official_topic_is_not_guessed(self):
        mock = AsyncMock()
        result = await self.generate(mock, query='请根据新框架的官方文档回答')
        mock.assert_not_awaited()
        self.assertIn('无法确认', result)

    async def test_provider_failure_not_retried_as_quality_failure(self):
        mock = AsyncMock(side_effect=RuntimeError('unavailable'))
        self.assertIn('模型请求失败', await self.generate(mock))
        self.assertEqual(mock.await_count, 1)

    async def test_source_filter_and_redirect_composes_with_policy_off(self):
        r = SimpleNamespace(query=QUERY, cfg=SimpleNamespace(source_policy='off', source_blocked_url_prefixes=[]), websocket=None)
        good = {'url': URL, 'raw_content': 'official'}
        pages = [good, {'url': URL, 'final_url': 'https://mirror.test/a'},
                 {'url': 'https://docs.pythonlang.cn/a'}, {'url': URL + '.evil', 'final_url': 'https://evil.test'}]
        self.assertEqual(await filter_sources(r, pages, stage='before_context'), [good])
        self.assertEqual(len(r.task_source_events), 3)

    async def test_unconstrained_query_preserves_existing_streaming(self):
        mock = AsyncMock(return_value='Plain report')
        result = await self.generate(mock, query='Explain scheduling')
        self.assertEqual(result, 'Plain report')
        self.assertTrue(mock.await_args.kwargs['stream'])

    async def test_llm_retry_override_actually_bounds_provider_calls(self):
        from gpt_researcher.utils.llm import create_chat_completion
        provider = SimpleNamespace(get_chat_response=AsyncMock(side_effect=RuntimeError('mock failure')))
        with patch('gpt_researcher.utils.llm.get_llm', return_value=provider):
            with self.assertRaises(RuntimeError):
                await create_chat_completion(messages=[], model='test', llm_provider='test', max_attempts=1)
        self.assertEqual(provider.get_chat_response.await_count, 1)

    async def test_notification_failure_does_not_restore_mirror(self):
        r = SimpleNamespace(query=QUERY, cfg=SimpleNamespace(source_policy='off', source_blocked_url_prefixes=[]),
                            websocket=SimpleNamespace(send_json=AsyncMock(side_effect=RuntimeError('closed'))))
        self.assertEqual(await filter_sources(r, [{'url': 'https://docs.pythonlang.cn/a'}], stage='search_results'), [])


if __name__ == '__main__':
    unittest.main()
