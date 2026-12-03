"""Single-user KB endpoints. No client-controlled filesystem paths."""
import asyncio
import html
from fastapi import APIRouter, HTTPException, UploadFile, File
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from gpt_researcher.knowledge_base.service import get_service

router = APIRouter(prefix='/api/kb', tags=['knowledge-base'])


class Create(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class Search(BaseModel):
    query: str = Field(min_length=1, max_length=4000)
    mode: str = 'hybrid'
    top_k: int = Field(default=6, ge=1, le=20)
    version: str | None = None


class ImportURL(BaseModel):
    url: str = Field(max_length=2048)


async def call(fn, *args, **kwargs):
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(503, '知识库操作失败：' + str(exc)[:300]) from exc


@router.get('')
async def list_kbs():
    return await call(get_service().list_kbs)


@router.post('')
async def create_kb(data: Create):
    return await call(get_service().create, data.name)


@router.get('/jobs/{job_id}')
async def get_job(job_id: str):
    return await call(get_service().job, job_id)


@router.get('/{kb}/documents')
async def documents(kb: str):
    service = get_service()
    return {'documents': await call(service.documents, kb), 'jobs': await call(service.jobs, kb)}


@router.post('/{kb}/documents', status_code=202)
async def upload(kb: str, file: UploadFile = File(...)):
    data = await file.read(20*1024*1024+1)
    return await call(get_service().upload, kb, file.filename, data)


@router.post('/{kb}/import-url', status_code=202)
async def import_url(kb: str, data: ImportURL):
    from gpt_researcher.knowledge_base.import_url import import_official
    return await call(import_official, get_service(), kb, data.url)


@router.delete('/{kb}/documents/{doc}')
async def delete(kb: str, doc: str):
    return await call(get_service().delete, kb, doc)


@router.post('/{kb}/search')
async def search(kb: str, data: Search):
    return await call(get_service().search, kb, data.query, data.mode, data.top_k, data.version)


@router.get('/{kb}/chunks/{chunk_id}', response_class=HTMLResponse)
async def chunk(kb: str, chunk_id: str):
    row = await call(get_service().chunk, kb, chunk_id)
    title = html.escape(row.get('source_title') or row['filename'])
    text = html.escape(row['text'])
    location = html.escape(f"页码：{row['page'] or '—'}；章节：{row['section'] or '—'}；版本：{row['version'][:12]}")
    state = '文档已删除' if row['document_deleted'] else ('历史版本' if row['historical_version'] else '当前版本')
    return HTMLResponse(f'<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>{title}</title>'
                        '<style>body{max-width:920px;margin:40px auto;padding:20px;font:16px/1.7 system-ui}pre{white-space:pre-wrap;overflow-wrap:anywhere}</style>'
                        f'<h1>{title}</h1><p>{location} · {state}</p><pre>{text}</pre></html>',
                        headers={'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'"})
