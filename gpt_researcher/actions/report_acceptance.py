"""Buffer, check and repair a report before publishing it to the UI."""
import hashlib
import json
import logging

from .utils import stream_output
from ..utils.report_contract import allowed_url, urls, validate_report


async def accepted_report(*, complete, contract, context, content, role, cfg,
                          websocket, cost_callback=None, extra=None):
    async def event(kind, message, metadata):
        # A disconnected UI must not change the acceptance decision.
        try:
            await stream_output('logs', kind, message, websocket, metadata=metadata)
        except Exception:
            logging.getLogger(__name__).warning('Report acceptance notification unavailable')

    async def publish(text):
        if websocket:
            await websocket.send_json({'type': 'report', 'output': text})
        return text

    await event('report_requirements', '已提取本次报告要求；草稿检查通过后显示正文。', contract.as_dict())
    if contract.official_requested and not contract.allowed_hosts:
        result = {'passed': False, 'errors': ['official_hosts_unresolved'], 'attempt': 0}
        await event('report_validation_failed', '尚未配置该主题的官方域名。', result)
        return await publish('未生成报告：无法确认这个主题的官方域名。请在问题中明确“仅引用 docs.example.org”等实际域名后重试。')
    if contract.allowed_hosts and not any(allowed_url(u, contract.allowed_hosts) for u in urls(context)):
        result = {'passed': False, 'errors': ['no_official_evidence'], 'attempt': 0}
        await event('report_validation_failed', '没有取得符合域名要求的来源，未调用写作模型。', result)
        return await publish('未生成报告：没有取得符合指定官方域名要求的资料。请检查检索或抓取日志后重试。')

    messages = [
        {'role': 'system', 'content': role + '\n\nTASK OUTPUT REQUIREMENTS (override default preferences):\n' + contract.instructions()},
        {'role': 'user', 'content': content + '\n\nTASK OUTPUT REQUIREMENTS:\n' + contract.instructions()},
    ]
    result = {}
    for attempt in range(1, 4):
        try:
            options = dict(extra or {})
            options.update(model=cfg.smart_llm_model, messages=messages, temperature=.2,
                           llm_provider=cfg.smart_llm_provider, stream=False, websocket=None,
                           max_tokens=cfg.smart_token_limit, llm_kwargs=cfg.llm_kwargs,
                           cost_callback=cost_callback, max_attempts=1)
            report = await complete(**options)
        except Exception:
            # Provider failure is not a quality-repair opportunity. Do not repeat
            # a failed paid request through a hidden ten-attempt fallback.
            await event('report_validation_failed', '写作模型请求失败，请检查服务状态。',
                        {'passed': False, 'attempt': attempt, 'errors': ['provider_error']})
            return await publish('未生成报告：写作模型请求失败。请检查模型服务后重试。')
        result = validate_report(report, contract, context)
        result.update(attempt=attempt, draft_sha256=hashlib.sha256(report.encode('utf-8')).hexdigest())
        await event('report_validation', f"报告检查：第 {attempt} 次，" + ('通过。' if result['passed'] else '未通过，' + ', '.join(result['errors'])), result)
        if result['passed']:
            return await publish(report)
        if attempt < 3:
            # Keep only the latest draft, not an ever-growing conversation.
            messages = messages[:2] + [
                {'role': 'assistant', 'content': report},
                {'role': 'user', 'content': 'Revise the entire report to fix these validation failures:\n' +
                 json.dumps(result, ensure_ascii=False) + '\n' + contract.instructions() +
                 '\nReturn only the revised Markdown report. Do not merely claim compliance.'},
            ]
    await event('report_validation_failed', '两次修订后仍不满足要求，未发布草稿。', result)
    return await publish('报告未通过检查，已停止自动修订。未发布不合格草稿。\n\n未通过项目：' + ', '.join(result['errors']))
