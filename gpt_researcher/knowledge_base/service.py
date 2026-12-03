"""SQLite catalogue + Qdrant vectors. Atomic publication, bounded single writer.

Catalogue current-version pointers are authoritative. Vectors written by failed
jobs cannot become visible without the matching SQLite transaction committing.
"""
import hashlib
import json
import math
import os
import sqlite3
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4, uuid5, NAMESPACE_URL

from .chunking import parse_file, chunks, CHUNKER_VERSION
from .embeddings import BGEEmbedding
from ..context.lexical import tokenize
from ..utils.source_policy import source_rejection_reason

REPO = Path(__file__).resolve().parents[2]
COLLECTION = 'gptr_knowledge_v1'


class KnowledgeBaseService:
    def __init__(self, root=None, embedding=None):
        self.root = Path(root or os.getenv('RAG_DATA_PATH', REPO / 'data/knowledge')).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.files = self.root / 'files'; self.files.mkdir(exist_ok=True)
        self.db_path = self.root / 'catalog.sqlite3'
        self.lock = threading.RLock()
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='kb-ingest')
        self.slots = threading.BoundedSemaphore(8)
        self.embedding = embedding or BGEEmbedding(os.getenv('RAG_MODEL_PATH', REPO / 'models/bge-m3'))
        self._vectors = None
        self._bm25 = {}
        with self.db() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS kb(id TEXT PRIMARY KEY, name TEXT NOT NULL, created REAL);
            CREATE TABLE IF NOT EXISTS docs(id TEXT PRIMARY KEY,kb TEXT,name TEXT,version TEXT,deleted INTEGER DEFAULT 0,
                UNIQUE(kb,name));
            CREATE TABLE IF NOT EXISTS chunks(id TEXT PRIMARY KEY,doc TEXT,kb TEXT,version TEXT,data TEXT);
            CREATE INDEX IF NOT EXISTS chunks_scope ON chunks(kb,doc,version);
            CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,kb TEXT,name TEXT,path TEXT,status TEXT,error TEXT,
                doc TEXT,version TEXT,created REAL,meta TEXT);
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);
            CREATE TABLE IF NOT EXISTS embedding_cache(hash TEXT PRIMARY KEY,vector TEXT);
            ''')
            db.execute("UPDATE jobs SET status='interrupted',error='进程重启，上传同一文件可安全重试' WHERE status IN ('queued','indexing')")

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA journal_mode=WAL')
        try:
            with db:
                yield db
        finally:
            db.close()

    def check_model(self):
        manifest = getattr(self.embedding, 'path', self.root) / 'revision.json'
        signature = (manifest.read_text(encoding='utf-8') if manifest.exists() else
                     f'{type(self.embedding).__name__}:{self.embedding.dimension}')
        signature += '\n' + CHUNKER_VERSION
        with self.db() as db:
            old = db.execute("SELECT value FROM settings WHERE key='embedding_signature'").fetchone()
            if old and old[0] != signature:
                raise ValueError('embedding 或切块版本已变化，请使用新的 RAG_DATA_PATH 重建索引')
            db.execute("INSERT OR IGNORE INTO settings VALUES ('embedding_signature',?)", (signature,))
        return signature

    def close(self):
        self.worker.shutdown(wait=True)
        if self._vectors is not None:
            self._vectors.close()

    @property
    def vectors(self):
        if self._vectors is None:
            from qdrant_client import QdrantClient, models
            self._vectors = QdrantClient(path=str(self.root / 'vectors'))
            if not self._vectors.collection_exists(COLLECTION):
                self._vectors.create_collection(COLLECTION, vectors_config=models.VectorParams(
                    size=self.embedding.dimension, distance=models.Distance.COSINE))
        return self._vectors

    def list_kbs(self):
        with self.db() as db:
            return [dict(r) for r in db.execute('SELECT * FROM kb ORDER BY created')]

    def require_kb(self, kb):
        with self.db() as db:
            if not db.execute('SELECT 1 FROM kb WHERE id=?', (kb,)).fetchone():
                raise KeyError('知识库不存在')

    def create(self, name):
        name = str(name).strip()
        if not name or len(name) > 100:
            raise ValueError('知识库名称应为 1–100 个字符')
        row = {'id': uuid4().hex, 'name': name, 'created': time.time()}
        with self.db() as db:
            db.execute('INSERT INTO kb VALUES (:id,:name,:created)', row)
        return row

    def documents(self, kb):
        self.require_kb(kb)
        with self.db() as db:
            return [dict(r) for r in db.execute('''SELECT d.*,COUNT(c.id) chunk_count FROM docs d
                LEFT JOIN chunks c ON c.doc=d.id AND c.version=d.version
                WHERE d.kb=? AND d.deleted=0 GROUP BY d.id''', (kb,))]

    def jobs(self, kb):
        self.require_kb(kb)
        with self.db() as db:
            return [self._public_job(dict(r)) for r in db.execute('SELECT * FROM jobs WHERE kb=? ORDER BY created DESC LIMIT 30', (kb,))]

    @staticmethod
    def _public_job(row):
        row.pop('path', None); row.pop('meta', None)
        return row

    def job(self, job_id):
        with self.db() as db:
            row = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
        if not row:
            raise KeyError('索引任务不存在')
        return self._public_job(dict(row))

    def upload(self, kb, name, data, *, provenance=None, background=True):
        self.require_kb(kb)
        name = Path(str(name).replace('\\', '/')).name
        suffix = Path(name).suffix.lower()
        if suffix not in ('.txt', '.md', '.pdf') or len(name) > 180:
            raise ValueError('仅支持 TXT、Markdown 和带文本层的 PDF（文件名最长180字符）')
        if not data or len(data) > 20 * 1024 * 1024:
            raise ValueError('文件不能为空，最大 20MB')
        if not self.slots.acquire(blocking=False):
            raise ValueError('索引队列已满，请稍后重试')
        job_id = uuid4().hex
        path = self.files / (job_id + suffix)
        try:
            path.write_bytes(data)
            version = hashlib.sha256(data).hexdigest()
            meta = provenance or {'source_type': 'local_upload', 'provenance_status': 'user_uploaded', 'origin_url': None}
            with self.db() as db:
                db.execute('INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?)',
                           (job_id, kb, name, str(path), 'queued', '', None, version, time.time(), json.dumps(meta)))
            if background:
                self.worker.submit(self._ingest, job_id)
            else:
                self._ingest(job_id)
            return self.job(job_id)
        except Exception:
            self.slots.release()
            raise

    def read_editable(self, kb, doc_id):
        """Read the original file snapshot, never reconstruct it from overlapping chunks."""
        with self.lock, self.db() as db:
            doc = db.execute('SELECT * FROM docs WHERE id=? AND kb=? AND deleted=0', (doc_id, kb)).fetchone()
            if not doc:
                raise KeyError('知识库文档不存在或已删除')
            if Path(doc['name']).suffix.lower() not in ('.txt', '.md'):
                raise ValueError('在线编辑仅支持 TXT 和 Markdown，PDF 请修改原文件后重新上传')
            job = db.execute("SELECT path FROM jobs WHERE kb=? AND version=? AND doc=? AND status='ready' ORDER BY created DESC LIMIT 1",
                             (kb, doc['version'], doc_id)).fetchone()
            if not job:
                raise ValueError('找不到原始快照，请重新上传文件')
            path = Path(job['path'])
            if hashlib.sha256(path.read_bytes()).hexdigest() != doc['version']:
                raise ValueError('原始快照校验失败，请重新上传文件')
            return {'title': doc['name'], 'version': doc['version'], 'text': parse_file(path)[0][1]}

    def apply_edit(self, kb, doc_id, draft):
        with self.lock:
            # Durable idempotency also covers a process exit between indexing and draft commit.
            with self.db() as db:
                for row in db.execute('SELECT * FROM jobs WHERE kb=?', (kb,)):
                    if json.loads(row['meta']).get('edit_id') == draft['id']:
                        return self._public_job(dict(row))
            current = self.read_editable(kb, doc_id)
            if current['version'] != draft['base_version']:
                raise ValueError('文档已更新，请重新读取并生成修改草稿')
            return self.upload(kb, current['title'], draft['after'].encode('utf-8'), background=False,
                provenance={'source_type': 'local_edit', 'provenance_status': 'user_edited',
                            'origin_url': None, 'edit_id': draft['id']})

    def _ingest(self, job_id):
        try:
            with self.lock:
                self.check_model()
                with self.db() as db:
                    job = dict(db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone())
                    if job['status'] == 'cancelled':
                        return
                    db.execute("UPDATE jobs SET status='indexing' WHERE id=?", (job_id,))
                    old = db.execute('SELECT * FROM docs WHERE kb=? AND name=?', (job['kb'], job['name'])).fetchone()
                    duplicate = db.execute('SELECT * FROM docs WHERE kb=? AND version=? AND deleted=0', (job['kb'], job['version'])).fetchone()
                    if not old and duplicate:
                        db.execute("UPDATE jobs SET status='ready',doc=? WHERE id=?", (duplicate['id'], job_id))
                        return
                    if old and old['version'] == job['version'] and not old['deleted']:
                        db.execute("UPDATE jobs SET status='ready',doc=? WHERE id=?", (old['id'], job_id))
                        return
                pages = parse_file(job['path'])
                if sum(len(t) for _, t in pages) > 2_000_000:
                    raise ValueError('解析正文超过200万字符，请拆分文件')
                meta = json.loads(job['meta'])
                reason = source_rejection_reason({'url': meta.get('origin_url') or job['name'],
                                                  'raw_content': '\n'.join(t for _, t in pages)}, [])
                if reason:
                    raise ValueError('来源检查未通过：' + reason)
                rows = chunks(pages, self.embedding.tokenizer)
                signature = self.check_model()
                if not rows or len(rows) > 5000:
                    raise ValueError('文件无有效片段，或单文件超过5000片段，请拆分')
                with self.db() as db:
                    active_count = db.execute('''SELECT COUNT(*) FROM chunks c JOIN docs d ON d.id=c.doc
                        AND d.version=c.version WHERE d.kb=? AND d.deleted=0 AND d.name<>?''', (job['kb'], job['name'])).fetchone()[0]
                if active_count + len(rows) > 5000:
                    raise ValueError('首版单知识库最多5000片段，请拆分知识库')
                doc_id = old['id'] if old else uuid4().hex
                for i, row in enumerate(rows):
                    row.update(id=str(uuid5(NAMESPACE_URL, f"{doc_id}:{job['version']}:{CHUNKER_VERSION}:{i}")), doc=doc_id,
                               kb=job['kb'], version=job['version'], filename=job['name'],
                               embedding_signature=signature, chunker_version=CHUNKER_VERSION, **meta)
                # Reuse vectors for unchanged chunks across document updates.
                cached = {}
                with self.db() as db:
                    for row in rows:
                        item = db.execute('SELECT vector FROM embedding_cache WHERE hash=?', (row['content_hash'],)).fetchone()
                        if item:
                            cached[row['content_hash']] = json.loads(item[0])
                missing = {r['content_hash']:r['text'] for r in rows if r['content_hash'] not in cached}
                if missing:
                    fresh = self.embedding.embed(list(missing.values()))
                    if len(fresh) != len(missing):
                        raise ValueError('Embedding result count mismatch')
                    cached.update(zip(missing, fresh))
                    with self.db() as db:
                        db.executemany('INSERT OR REPLACE INTO embedding_cache VALUES (?,?)',
                                       [(h, json.dumps(cached[h])) for h in missing])
                vectors = [cached[r['content_hash']] for r in rows]
                from qdrant_client import models
                for i in range(0, len(rows), 64):
                    self.vectors.upsert(COLLECTION, points=[models.PointStruct(id=r['id'], vector=v,
                        payload={'kb': r['kb'], 'doc': doc_id, 'version': r['version']})
                        for r, v in zip(rows[i:i+64], vectors[i:i+64])])
                with self.db() as db:
                    db.executemany('INSERT OR REPLACE INTO chunks VALUES (?,?,?,?,?)',
                                   [(r['id'], doc_id, r['kb'], r['version'], json.dumps(r, ensure_ascii=False)) for r in rows])
                    db.execute('INSERT OR REPLACE INTO docs VALUES (?,?,?,?,0)', (doc_id, job['kb'], job['name'], job['version']))
                    db.execute("UPDATE jobs SET status='ready',doc=? WHERE id=?", (doc_id, job_id))
                self._bm25.pop(job['kb'], None)
        except Exception as exc:
            with self.db() as db:
                db.execute("UPDATE jobs SET status='failed',error=? WHERE id=?", (str(exc)[:500], job_id))
        finally:
            self.slots.release()

    def delete(self, kb, doc):
        with self.lock, self.db() as db:
            row = db.execute('SELECT * FROM docs WHERE id=? AND kb=? AND deleted=0', (doc, kb)).fetchone()
            if not row:
                raise KeyError('文档不存在或已删除')
            db.execute('UPDATE docs SET deleted=1 WHERE id=?', (doc,))
            db.execute("UPDATE jobs SET status='cancelled',error='文档已删除，取消排队更新' WHERE kb=? AND name=? AND status='queued'", (kb, row['name']))
            db.commit()  # Invisible to queries even if vector cleanup fails.
            self._bm25.pop(kb, None)
            from qdrant_client import models
            self.vectors.delete(COLLECTION, points_selector=models.FilterSelector(filter=models.Filter(
                must=[models.FieldCondition(key='doc', match=models.MatchValue(value=doc))])))
        return {'deleted': True, 'doc': doc}

    def chunk(self, kb, chunk_id):
        with self.db() as db:
            row = db.execute('SELECT c.data,d.deleted,d.version FROM chunks c JOIN docs d ON c.doc=d.id WHERE c.kb=? AND c.id=?', (kb, chunk_id)).fetchone()
        if not row:
            raise KeyError('片段不存在')
        result = json.loads(row['data'])
        result['document_deleted'] = bool(row['deleted'])
        result['historical_version'] = result['version'] != row['version']
        if result['document_deleted']:
            result['text'] = '该文档已删除，历史引用不再提供正文。'
        return result

    def _active(self, kb):
        with self.db() as db:
            return [json.loads(r[0]) for r in db.execute('''SELECT c.data FROM chunks c JOIN docs d ON
                c.doc=d.id AND c.version=d.version WHERE c.kb=? AND d.deleted=0 ORDER BY c.id''', (kb,))]

    def search(self, kb, query, mode='hybrid', top_k=6, version=None):
        if mode not in ('bm25', 'dense', 'hybrid') or not 1 <= top_k <= 20:
            raise ValueError('检索模式或 top_k 无效')
        if not query.strip() or len(query) > 4000:
            raise ValueError('查询长度应为1–4000字符')
        self.require_kb(kb)
        started = time.perf_counter()
        with self.lock:
            rows = self._active(kb)
            if version:
                rows = [r for r in rows if r['version'] == version]
            if not rows:
                return {'hits': [], 'snapshot': '', 'mode': mode, 'elapsed_ms': 0}
            snapshot = hashlib.sha256(''.join(r['id'] for r in rows).encode()).hexdigest()
            cached = self._bm25.get(kb)
            if not cached or cached[0] != snapshot:
                counts = [Counter(tokenize(r['section']+' '+r['text'])) for r in rows]
                df = Counter(t for c in counts for t in c)
                cached = (snapshot, counts, df, sum(sum(c.values()) for c in counts)/len(counts) or 1)
                self._bm25[kb] = cached
            _, counts, df, avg = cached
            lexical = {}
            if mode != 'dense':
                for row, count in zip(rows, counts):
                    score = sum(math.log(1+(len(rows)-df[t]+.5)/(df[t]+.5))*count[t]*2.5 /
                                (count[t]+1.5*(.25+.75*sum(count.values())/avg))
                                for t in set(tokenize(query)) if count[t])
                    if score > 0:
                        lexical[row['id']] = score
            dense = {}
            if mode != 'bm25':
                self.check_model()
                from qdrant_client import models
                vector = self.embedding.embed([query])[0]
                result = self.vectors.query_points(COLLECTION, query=vector,
                    query_filter=models.Filter(must=[models.HasIdCondition(has_id=[r['id'] for r in rows])]), limit=20)
                dense = {str(p.id): p.score for p in result.points}
            ranks = [sorted(s, key=s.get, reverse=True)[:20] for s in (lexical, dense)]
            fused = Counter()
            for ranking in ranks:
                for rank, cid in enumerate(ranking, 1):
                    fused[cid] += 1/(60+rank)
            by_id = {r['id']: r for r in rows}
            hits = [{**by_id[cid], 'bm25_score': lexical.get(cid), 'dense_score': dense.get(cid), 'rrf_score': score}
                    for cid, score in fused.most_common(top_k)]
        return {'hits': hits, 'snapshot': snapshot, 'mode': mode,
                'elapsed_ms': round((time.perf_counter()-started)*1000, 2)}


_instance = None
_instance_lock = threading.Lock()


def get_service():
    global _instance
    with _instance_lock:
        if _instance is None:
            _instance = KnowledgeBaseService()
        return _instance


def close_service():
    global _instance
    with _instance_lock:
        if _instance is not None:
            _instance.close()
            _instance = None
