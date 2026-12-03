"""One functional smoke run with real BGE/Qdrant and optionally DeepSeek.

This is not a benchmark or an evaluation question set. Data stays in its own
run directory and does not populate the user's production knowledge catalogue.
"""
import argparse
import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))


async def main(generate):
    from dotenv import load_dotenv
    load_dotenv(REPO / '.env')
    os.environ['LANGCHAIN_TRACING_V2'] = 'false'
    os.environ['LANGSMITH_TRACING'] = 'false'
    import torch
    torch.set_num_threads(4)
    from gpt_researcher import GPTResearcher
    from gpt_researcher.knowledge_base.service import KnowledgeBaseService
    root = REPO / 'outputs' / 'rag-verification' / datetime.now().strftime('live-%Y%m%d-%H%M%S')
    root.mkdir(parents=True)
    source = ('# 知识库使用说明\n\n知识库研究模式只检索选中的知识库，不访问 Tavily 或网页抓取。'
              '生成回答时，相关片段仍会发给云端 DeepSeek，因此这不是完全离线模式。\n\n'
              '## 文件管理\n\n支持 TXT、Markdown 和带文本层的 PDF。重复上传相同内容不会重复建立向量索引。'
              '同名文档更新时，先完成新版本索引，再切换当前版本；失败时仍使用旧版本。'
              '删除文档后，新的查询不能再召回该文档。\n\n'
              '## 引用\n\n报告用证据编号引用原文，后端将编号变成可点击链接，并显示文件页码或章节。')
    (root/'功能样本文档.md').write_text(source, encoding='utf-8')
    events = []
    class Recorder:
        async def send_json(self, event):
            events.append(event)
            (root/'events.json').write_text(json.dumps(events, ensure_ascii=False, indent=2), encoding='utf-8')
    service = KnowledgeBaseService(root / 'database')
    result = {'scope':'functional smoke, not a quality benchmark', 'device':'cuda' if torch.cuda.is_available() else 'cpu'}
    try:
        kb = service.create('临时功能验证')['id']
        started = time.perf_counter()
        job = await asyncio.to_thread(service.upload, kb, '功能样本文档.md', source.encode(), background=False)
        result['index_ms'] = round((time.perf_counter()-started)*1000, 2)
        result['job'] = job
        if job['status'] != 'ready':
            raise RuntimeError(job)
        query = '请根据知识库说明：知识库研究是否完全离线？文档更新失败后会怎样？请附上原文引用，不超过600字。'
        for mode in ('bm25','dense','hybrid'):
            found = await asyncio.to_thread(service.search, kb, query, mode)
            assert found['hits']
            result[mode] = {'hits':len(found['hits']), 'elapsed_ms':found['elapsed_ms']}
        if generate:
            agent = GPTResearcher(query=query, report_type='research_report', report_source='kb_only',
                                  knowledge_base_ids=[kb], config_path=str(REPO/'config.deepseek.rag.json'),
                                  websocket=Recorder(), verbose=False)
            with patch('gpt_researcher.knowledge_base.research.get_service', return_value=service), \
                 patch('gpt_researcher.retrievers.tavily.tavily_search.TavilySearch.search', side_effect=AssertionError('kb_only invoked web')):
                await agent.conduct_research()
                report = await agent.write_report()
            (root/'report.md').write_text(report, encoding='utf-8')
            result['report_passed'] = any(e.get('content')=='report_validation' and e.get('metadata',{}).get('passed') for e in events)
            assert result['report_passed'], report
            result['web_search_calls'] = 0
            result['cost_estimate'] = agent.get_costs()
        result['model_revision'] = json.loads((service.embedding.path/'revision.json').read_text())
        result['success'] = True
    except Exception as exc:
        result['success'] = False
        result['error'] = str(exc)
        raise
    finally:
        service.close()
        (root/'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps({'directory': str(root), **result}, ensure_ascii=False, indent=2), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--generate', action='store_true', help='Calls configured DeepSeek; incurs API usage.')
    args = parser.parse_args()
    asyncio.run(main(args.generate))
