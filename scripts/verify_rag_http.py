"""Local HTTP + WebSocket functional smoke. Creates one labelled demo KB."""
import asyncio
import json
from pathlib import Path
import sys
import time
from uuid import uuid4
import requests
import websockets

REPO = Path(__file__).resolve().parents[1]
OUTPUT = REPO / 'outputs' / 'http-smoke'
BASE = 'http://127.0.0.1:8013'


async def main():
    OUTPUT.mkdir(parents=True, exist_ok=True)
    page = requests.get(BASE, timeout=10)
    assert page.status_code == 200 and 'knowledgePanel' in page.text
    assert requests.get(BASE+'/kb.js', timeout=10).status_code == 200
    response = requests.post(BASE+'/api/kb', json={'name':'RAG功能演示（可删除）'}, timeout=10)
    response.raise_for_status(); kb = response.json()['id']
    source = ('# RAG 功能演示说明\n\n仅知识库模式不会调用网页搜索。生成回答仍会把选中的片段发送给云端 DeepSeek。'
              '\n\n同名文档更新时，先完成新索引后再切换；失败时继续使用旧版本。'
              '删除文档后，新查询不再命中它。此文件只是演示资料，不是评测题或参考答案集。')
    response = requests.post(BASE+f'/api/kb/{kb}/documents', files={'file':('RAG演示说明.md', source.encode(), 'text/markdown')}, timeout=15)
    response.raise_for_status(); job_id = response.json()['id']
    for _ in range(180):
        job = requests.get(BASE+'/api/kb/jobs/'+job_id, timeout=10).json()
        if job['status'] in ('ready','failed','interrupted'):
            break
        await asyncio.sleep(.5)
    assert job['status']=='ready', job
    response = requests.post(BASE+f'/api/kb/{kb}/search', json={'query':'文档更新失败怎么办','mode':'hybrid'}, timeout=30)
    response.raise_for_status(); hits = response.json()['hits']; assert hits
    preview = requests.get(BASE+f"/api/kb/{kb}/chunks/{hits[0]['id']}",timeout=10)
    assert preview.status_code==200 and '失败' in preview.text
    events=[]; report=''; links={}
    request = {'research_id':str(uuid4()), 'task':'根据知识库说明，文档更新失败时会怎样？请引用原文，不超过300字。',
               'report_type':'research_report','report_source':'kb_only','tone':'Objective',
               'knowledge_base_ids':[kb], 'source_urls':[], 'document_urls':[], 'query_domains':[]}
    async with websockets.connect(BASE.replace('http','ws')+'/ws', max_size=10*1024*1024) as ws:
        await ws.send('start '+json.dumps(request, ensure_ascii=False))
        async with asyncio.timeout(180):
            async for raw in ws:
                message=json.loads(raw); events.append(message)
                if message.get('type')=='report': report += message['output']
                if message.get('content')=='error': raise RuntimeError(message)
                if message.get('type')=='path':
                    links=message['output']; break
    assert links and f'/api/kb/{kb}/chunks/' in report, report
    assert any(e.get('content')=='report_validation' and e['metadata']['passed'] for e in events)
    result={'success':True,'kb_id':kb,'report_id':request['research_id'], 'links':links,
            'page':200,'kb_js':200,'upload':'ready','search_hits':len(hits),'preview':200,
            'websocket_report_passed':True,'scope':'functional smoke; one labelled demo KB remains for user'}
    (OUTPUT/'report.md').write_text(report,encoding='utf-8')
    (OUTPUT/'events.json').write_text(json.dumps(events,ensure_ascii=False,indent=2),encoding='utf-8')
    (OUTPUT/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False,indent=2),flush=True)


if __name__=='__main__': asyncio.run(main())
