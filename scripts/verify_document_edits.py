"""Opt-in live verification using isolated files, real DeepSeek and local BGE."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', required=True, help='Allows real model API usage')
    parser.add_argument('--output', type=Path, default=ROOT / 'outputs' / ('edit-verification-' + uuid4().hex[:8]))
    args = parser.parse_args()
    from dotenv import load_dotenv
    load_dotenv(ROOT / '.env')
    config_path = ROOT / 'config.deepseek.rag.json'
    config = json.loads(config_path.read_text(encoding='utf-8'))
    os.environ['CONFIG_PATH'] = str(config_path)
    for key in ('FAST_LLM', 'SMART_LLM', 'STRATEGIC_LLM'):
        os.environ[key] = config[key]
    os.environ['LLM_KWARGS'] = json.dumps(config['LLM_KWARGS'])
    os.environ.setdefault('RAG_MODEL_PATH', str(ROOT / 'models/bge-m3'))
    os.environ['LANGCHAIN_TRACING_V2'] = 'false'
    os.environ['SOURCE_POLICY_PROFILE'] = 'general'
    from backend.server.document_edits import EditService, DraftRequest
    from backend.server.report_store import ReportStore
    from gpt_researcher.knowledge_base.service import KnowledgeBaseService
    args.output.mkdir(parents=True, exist_ok=True)
    reports = ReportStore(args.output / 'reports.json')
    knowledge = KnowledgeBaseService(args.output / 'knowledge')
    service = EditService(reports, args.output / 'drafts.sqlite3', lambda: knowledge)
    summary = {}
    try:
        report_id = uuid4().hex
        await reports.upsert_report(report_id, {'question': '编辑功能验证',
            'answer': '# 部署说明\n\n重试次数为 3。请保持日志开启。[1](https://example.org/manual)', 'chatMessages': []})
        draft = await service.generate(DraftRequest(kind='report', document_id=report_id,
            instruction='将“重试次数为 3”改为“重试次数为 5”，其余内容及引用完全保留。'))
        assert '次数为 3' in (await reports.get_report(report_id))['answer']
        committed = await service.commit(draft['id'])
        assert '次数为 5' in (await reports.get_report(report_id))['answer']
        assert (await service.commit(draft['id']))['result'] == committed['result']
        summary['report'] = {'draft_id': draft['id'], 'status': committed['status'], 'idempotent': True}
        print('Real report tools and commit passed', flush=True)
        from backend.chat.chat import ChatAgentWithMemory
        from backend.server.report_sessions import complete_report_chat
        reports.editing_service = service
        response, history = await complete_report_chat(reports, report_id,
            [{'id': 'edit-chat', 'role': 'user', 'content': '帮我修改报告，把“重试次数为 5”改成“重试次数为 7”，其他内容和引用保留。请调用编辑工具生成草稿。'}],
            ChatAgentWithMemory)
        target = {'kind':'report', 'document_id':report_id, 'knowledge_base_id':None}
        pending = service.list(target)[0]
        assert pending['status'] == 'pending' and '次数为 7' in pending['after'], response
        assert '次数为 5' in (await reports.get_report(report_id))['answer']
        summary['report_chat'] = {'draft_id':pending['id'], 'status':'pending', 'original_unchanged':True}
        print('Real report chat created an uncommitted draft', flush=True)
        kb = knowledge.create('编辑功能验证')['id']
        job = await asyncio.to_thread(knowledge.upload, kb, 'guide.md', '重试次数为 3。日志保持开启。'.encode(), background=False)
        assert job['status'] == 'ready', job
        draft = await service.generate(DraftRequest(kind='knowledge', document_id=job['doc'], knowledge_base_id=kb,
            instruction='把“重试次数为 3”改成“重试次数为 5”，保留其他文字。'))
        committed = await service.commit(draft['id'])
        assert committed['status'] == 'committed', committed
        assert '次数为 5' in knowledge.read_editable(kb, job['doc'])['text']
        hits = knowledge.search(kb, '重试次数', 'hybrid')['hits']
        assert hits and all('次数为 3' not in hit['text'] for hit in hits)
        summary['knowledge'] = {'draft_id': draft['id'], 'status': committed['status'], 'new_version_retrieved': True}
        print('Real KB tools, BGE indexing and retrieval passed', flush=True)
        (args.output / 'summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
    finally:
        knowledge.close()


if __name__ == '__main__':
    asyncio.run(main())
