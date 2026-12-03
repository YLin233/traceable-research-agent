"""Task source requirements compose with, but do not change, benchmark policy."""
from .report_contract import resolve_contract, allowed_url
from .source_policy import filter_sources as benchmark_filter


async def filter_sources(researcher, sources, *, stage):
    from ..actions.utils import stream_output
    contract = resolve_contract(getattr(researcher, 'query', ''), getattr(researcher.cfg, 'language', 'english'))
    if contract.allowed_hosts:
        kept = []
        for source in sources:
            original = source.get('url') or source.get('href')
            final = source.get('final_url')
            if allowed_url(original, contract.allowed_hosts) and (not final or allowed_url(final, contract.allowed_hosts)):
                kept.append(source)
            else:
                event = {'stage': stage, 'reason': 'outside_task_source_hosts',
                         'allowed_hosts': list(contract.allowed_hosts), 'action': 'exclude'}
                if not hasattr(researcher, 'task_source_events'):
                    researcher.task_source_events = []
                researcher.task_source_events.append(event)
                try:
                    await stream_output('logs', 'task_source_policy', '任务来源要求：已排除非指定官方域名的资料。',
                                        getattr(researcher, 'websocket', None), metadata=event)
                except Exception:
                    # Notification failure must never restore an excluded source.
                    pass
        sources = kept
    return await benchmark_filter(researcher, sources, stage=stage)
