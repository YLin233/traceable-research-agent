"""Offline regressions for chat tool continuation, budgets and full-report context."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from langchain_core.messages import AIMessage, ToolMessage
from gpt_researcher.llm_provider.generic.base import GenericLLMProvider
from gpt_researcher.utils.tools import create_chat_completion_with_tools
from backend.chat.chat import ChatAgentWithMemory


def call(query, id):
    return AIMessage(content="Searching", tool_calls=[{
        "name": "search_tool", "args": {"query": query}, "id": id,
    }])


class Model:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def bind_tools(self, tools):
        return SimpleNamespace(ainvoke=lambda messages: self.invoke(messages, "bound"))

    async def ainvoke(self, messages):
        return await self.invoke(messages, "plain")

    async def invoke(self, messages, stage):
        self.requests.append((stage, list(messages)))
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class Search:
    name = "search_tool"

    def __init__(self, delay=0):
        self.queries = []
        self.delay = delay

    async def ainvoke(self, args):
        self.queries.append(args["query"])
        if self.delay:
            await asyncio.sleep(self.delay)
        return "Evidence for " + args["query"]


class ToolLoopTests(unittest.IsolatedAsyncioTestCase):
    async def complete(self, model, search=None, **kwargs):
        search = search or Search()
        with patch.object(GenericLLMProvider, "from_provider", return_value=SimpleNamespace(llm=model)) as factory:
            result = await create_chat_completion_with_tools(
                [{"role": "user", "content": "Research this subject"}], [search],
                model="deepseek-flash", llm_provider="deepseek", **kwargs,
            )
        return result, search, factory

    async def test_continues_tool_calls_from_the_second_model_response(self):
        model = Model([call("first", "1"), call("second", "2"), AIMessage(content="Final evidence-based answer")])
        (answer, metadata), search, _ = await self.complete(model)
        self.assertEqual(answer, "Final evidence-based answer")
        self.assertEqual(search.queries, ["first", "second"])
        self.assertEqual(len(metadata), 2)
        self.assertEqual(len([m for m in model.requests[-1][1] if isinstance(m, ToolMessage)]), 2)

    async def test_round_budget_forces_a_final_answer_without_tools(self):
        model = Model([call("first", "1"), call("second", "2"), AIMessage(content="Answer from available evidence")])
        (_, metadata), search, _ = await self.complete(model, max_tool_rounds=1)
        self.assertEqual(search.queries, ["first"])
        self.assertEqual(len(metadata), 1)
        self.assertEqual([stage for stage, _ in model.requests], ["bound", "bound", "plain"])
        results = [m for m in model.requests[-1][1] if isinstance(m, ToolMessage)]
        self.assertEqual(len(results), 2)
        self.assertIn("budget", results[-1].content)

    async def test_total_tool_budget_covers_parallel_requests(self):
        response = AIMessage(content="", tool_calls=[
            {"name": "search_tool", "args": {"query": "one"}, "id": "1"},
            {"name": "search_tool", "args": {"query": "two"}, "id": "2"},
        ])
        model = Model([response, AIMessage(content="Final answer")])
        _, search, _ = await self.complete(model, max_tool_calls=1)
        self.assertEqual(search.queries, ["one"])
        self.assertEqual(model.requests[-1][0], "plain")

    async def test_short_progress_message_is_not_used_as_the_final_answer(self):
        model = Model([call("paper", "1"), AIMessage(content="我获取到一些信息。再深入检索一下具体数据集与消融数据。"),
                       AIMessage(content="以下是基于已有资料的分析，缺失的数据已明确标注。")])
        (answer, _), search, _ = await self.complete(model)
        self.assertIn("以下是", answer)
        self.assertEqual(search.queries, ["paper"])
        self.assertEqual(model.requests[-1][0], "plain")

    async def test_tool_timeout_is_returned_as_evidence_and_the_loop_can_finish(self):
        model = Model([call("slow", "1"), AIMessage(content="The requested data could not be verified.")])
        (answer, _), _, _ = await self.complete(model, Search(delay=0.08), tool_timeout=0.005)
        self.assertIn("could not be verified", answer)
        result = next(m for m in model.requests[-1][1] if isinstance(m, ToolMessage))
        self.assertIn("timed out", result.content)

    async def test_model_timeout_does_not_trigger_generic_retry_fallback(self):
        model = Model([])

        async def slow(messages, stage):
            await asyncio.sleep(0.08)
            return AIMessage(content="Too late")

        model.invoke = slow
        fallback = AsyncMock()
        with patch("gpt_researcher.utils.tools.create_chat_completion", fallback):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                await self.complete(model, model_timeout=0.005)
        fallback.assert_not_awaited()

    async def test_token_budget_and_temperature_reach_the_provider(self):
        model = Model([AIMessage(content="Direct answer")])
        _, _, factory = await self.complete(model, max_tokens=12000, temperature=0.2)
        self.assertEqual(factory.call_args.kwargs["max_tokens"], 12000)
        self.assertEqual(factory.call_args.kwargs["temperature"], 0.2)

    async def test_generic_fallback_does_not_publish_unused_tool_sources(self):
        model = Model([call("paper", "1"), RuntimeError("Provider failed")])
        with patch("gpt_researcher.utils.tools.create_chat_completion", AsyncMock(return_value="Plain fallback")):
            (answer, metadata), _, _ = await self.complete(model)
        self.assertEqual(answer, "Plain fallback")
        self.assertEqual(metadata, [])

    async def test_full_report_request_does_not_receive_only_keyword_chunks(self):
        agent = ChatAgentWithMemory.__new__(ChatAgentWithMemory)
        agent.report = "目录\n" + "正文资料。" * 10000 + "报告末尾的独有证据 END-SENTINEL"
        agent.retriever = None
        agent.config = SimpleNamespace(context_filter="keyword")
        context = await agent._retrieve_context("我要完整版报告")
        self.assertEqual(context, agent.report)
        self.assertIn("END-SENTINEL", context)

    async def test_short_option_reply_inherits_the_full_report_request(self):
        agent = ChatAgentWithMemory.__new__(ChatAgentWithMemory)
        agent.report = "Report " * 10000 + "END-SENTINEL"
        agent.retriever = None
        agent.config = SimpleNamespace(context_filter="keyword")
        agent.process_chat_completion = AsyncMock(return_value=("Complete answer", []))
        await agent.chat([
            {"role": "user", "content": "我要完整的报告，重新整理后直接给我完整报告"},
            {"role": "assistant", "content": "A or B?"},
            {"role": "user", "content": "B"},
        ])
        prompt = agent.process_chat_completion.await_args.args[0][0]["content"]
        self.assertIn("END-SENTINEL", prompt)
        self.assertEqual(agent._context_mode, "full-report-request")


if __name__ == "__main__":
    unittest.main()
