"""Persistent report conversations shared by HTTP and WebSocket transports."""

import json
import logging
import time
from uuid import uuid4

logger = logging.getLogger(__name__)


def trace_event(event, research_id, trace_id=None, **fields):
    logger.info("session_trace %s", json.dumps({
        "event": event, "research_id": research_id,
        "trace_id": trace_id or uuid4().hex, **fields,
    }, ensure_ascii=False))


async def complete_report_chat(store, research_id, incoming, agent_factory, *, trace_id=None, report_override=None):
    """Serialize turns per report; a repeated message ID returns its saved reply."""
    trace_id = trace_id or str(uuid4())
    async with store.session_lock(research_id):
        report = await store.get_report(research_id)
        if report is None:
            raise KeyError("报告不存在，请重新选择报告")
        messages = [dict(m) for m in incoming if isinstance(m, dict)
                    and m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str)]
        if not messages or not any(m.get("role") == "user" and m["content"].strip() for m in messages):
            raise ValueError("请输入非空消息")
        history = report.get("chatMessages") or []
        message_id = messages[-1].get("id")
        if message_id:
            for saved in history:
                if saved.get("role") == "assistant" and saved.get("replyTo") == message_id:
                    trace_event("chat.reused", research_id, trace_id, chat_count=len(history))
                    return saved, history
        report_text = report_override or report.get("answer") or ""
        trace_event("chat.model.start", research_id, trace_id,
                    report_chars=len(report_text), history_count=len(history))
        agent = agent_factory(report=report_text, config_path="default", headers=None)
        agent.research_id = research_id
        agent.trace_id = trace_id
        settings = report.get('settings') or {}
        source = settings.get('reportSource') or settings.get('report_source')
        agent.report_source = source or 'web'
        agent.knowledge_base_ids = settings.get('knowledgeBaseIds') or settings.get('knowledge_base_ids') or []
        agent.report_question = report.get('question') or ''
        agent.query_domains = settings.get('queryDomains') or settings.get('query_domains') or []
        # Earlier exports may retain KB citation URLs but omit settings. Fail closed.
        if not source and (agent.knowledge_base_ids or '/api/kb/' in report_text):
            agent.report_source = 'kb_only'
        if hasattr(store, 'editing_service'):
            agent.edit_tools, agent.edit_drafts = store.editing_service.tools({
                'kind': 'report', 'document_id': research_id, 'knowledge_base_id': None})
        response_content, metadata = await agent.chat([*history, *messages], None)
        if not response_content:
            raise ValueError("模型未返回有效回复，请重试")
        response = {
            "id": uuid4().hex, "role": "assistant", "content": response_content,
            "timestamp": int(time.time() * 1000), "replyTo": message_id,
            "metadata": {"tool_calls": metadata} if metadata else None,
        }
        updated_history = [*history, *messages, response]
        await store.save_chat(research_id, updated_history)
        trace_event("chat.persist", research_id, trace_id, chat_count=len(updated_history))
        return response, updated_history
