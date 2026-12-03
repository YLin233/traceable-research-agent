import asyncio
import json
import hashlib
import time
from pathlib import Path
from typing import Any, Dict, List


class ReportVersionConflict(ValueError):
    pass


class ReportStore:
    def __init__(self, path: Path):
        self._path = path
        self._lock = asyncio.Lock()
        self._session_locks: Dict[str, asyncio.Lock] = {}

    def session_lock(self, report_id: str) -> asyncio.Lock:
        return self._session_locks.setdefault(report_id, asyncio.Lock())

    async def _ensure_parent_dir(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)

    async def _read_all_unlocked(self) -> Dict[str, Dict[str, Any]]:
        if not self._path.exists():
            return {}
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data  # type: ignore[return-value]
        except (OSError, ValueError) as exc:
            raise ValueError("Report store could not be read; existing data was not overwritten") from exc
        raise ValueError("Report store must contain a JSON object")

    async def _write_all_unlocked(self, data: Dict[str, Dict[str, Any]]) -> None:
        await self._ensure_parent_dir()
        tmp_path = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp_path.replace(self._path)

    async def list_reports(self, report_ids: List[str] | None = None) -> List[Dict[str, Any]]:
        async with self._lock:
            data = await self._read_all_unlocked()
            if report_ids is None:
                return list(data.values())
            return [data[report_id] for report_id in report_ids if report_id in data]

    async def get_report(self, report_id: str) -> Dict[str, Any] | None:
        async with self._lock:
            data = await self._read_all_unlocked()
            return data.get(report_id)

    async def upsert_report(self, report_id: str, report: Dict[str, Any]) -> None:
        async with self._lock:
            data = await self._read_all_unlocked()
            current = data.get(report_id, {})
            if current.get('editRevision', 0) != report.get('editRevision', 0):
                raise ReportVersionConflict('报告已修改，请重新打开最新报告后重试')
            data[report_id] = report
            await self._write_all_unlocked(data)

    async def apply_edit(self, report_id, draft):
        async with self._lock:
            data = await self._read_all_unlocked()
            report = data.get(report_id)
            if report is None:
                raise KeyError('报告已删除')
            commits = report.get('editCommits', {})
            if draft['id'] in commits:
                return commits[draft['id']]
            version = hashlib.sha256((report.get('answer') or '').encode()).hexdigest()
            if version != draft['base_version']:
                raise ValueError('报告已更新，请重新生成修改草稿')
            result = {'version': hashlib.sha256(draft['after'].encode()).hexdigest(),
                      'revision': report.get('editRevision', 0) + 1}
            from urllib.parse import quote
            report.update(answer=draft['after'], links={'md': f'api/reports/{quote(report_id, safe="")}/markdown'}, editRevision=result['revision'],
                          timestamp=int(time.time() * 1000), editCommits={**commits, draft['id']: result})
            data[report_id] = report
            await self._write_all_unlocked(data)
            return result

    async def save_chat(self, report_id, history):
        async with self._lock:
            data = await self._read_all_unlocked()
            if report_id not in data:
                raise KeyError('报告已删除')
            data[report_id].update(chatMessages=history, timestamp=int(time.time() * 1000))
            await self._write_all_unlocked(data)

    async def delete_report(self, report_id: str) -> bool:
        async with self._lock:
            data = await self._read_all_unlocked()
            existed = report_id in data
            if existed:
                del data[report_id]
                await self._write_all_unlocked(data)
            return existed
