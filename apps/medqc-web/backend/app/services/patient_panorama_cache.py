"""患者诊疗全景两级缓存与单飞并发防重。

- 一级：进程内线程安全 LRU（默认 256 份）；
- 二级：本地原子写入 JSON 文件（文件名仅为 SHA-256 哈希，不含任何患者标识，上限 500 份按 mtime 淘汰）；
- 并发防重：按 cache_key 维护异步 single-flight 锁，避免同一病例并发点击重复调用大模型。
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from copy import deepcopy
import hashlib
import json
import logging
import os
from pathlib import Path
import threading
import time
from typing import Any, Awaitable, Callable, Mapping

logger = logging.getLogger(__name__)

_DEFAULT_CACHE_DIR = Path(__file__).resolve().parents[2] / "data" / "panorama-cache"
_VALID_KEY_CHARS = frozenset("0123456789abcdef")


def _resolve_default_cache_dir() -> Path:
    override = os.getenv("MEDQC_PANORAMA_CACHE_DIR", "").strip()
    return Path(override) if override else _DEFAULT_CACHE_DIR


def build_panorama_cache_key(
    *,
    schema_version: str,
    institute_id: str,
    patient_id: str,
    visit_id: str,
    content_hash: str,
) -> str:
    """构造无 PHI 的 SHA-256 缓存键。"""
    raw = "|".join(
        (
            str(schema_version or "").strip(),
            str(institute_id or "").strip(),
            str(patient_id or "").strip(),
            str(visit_id or "").strip(),
            str(content_hash or "").strip(),
        )
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _is_safe_cache_key(cache_key: str) -> bool:
    return (
        isinstance(cache_key, str)
        and len(cache_key) == 64
        and all(ch in _VALID_KEY_CHARS for ch in cache_key)
    )


class PatientPanoramaCache:
    """进程内 LRU + 本地文件持久化缓存（零 DB 迁移）。"""

    def __init__(
        self,
        *,
        cache_dir: Path | str | None = None,
        max_memory_items: int = 256,
        max_disk_items: int = 500,
    ) -> None:
        self._cache_dir = Path(cache_dir) if cache_dir is not None else _resolve_default_cache_dir()
        self._max_memory_items = max(1, int(max_memory_items))
        self._max_disk_items = max(0, int(max_disk_items))
        self._lock = threading.RLock()
        self._memory: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._inflight_lock = threading.Lock()
        self._inflight_tasks: dict[str, asyncio.Task[dict[str, Any]]] = {}

    def _file_path(self, cache_key: str) -> Path:
        if not _is_safe_cache_key(cache_key):
            raise ValueError("invalid panorama cache key")
        return self._cache_dir / f"{cache_key}.json"

    def get(self, cache_key: str) -> dict[str, Any] | None:
        if not _is_safe_cache_key(cache_key):
            return None
        with self._lock:
            cached = self._memory.get(cache_key)
            if cached is not None:
                self._memory.move_to_end(cache_key)
                return deepcopy(cached)

        if self._max_disk_items <= 0:
            return None
        path = self._file_path(cache_key)
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            logger.warning("读取诊疗全景文件缓存失败，已忽略: key=%s", cache_key[:12])
            return None
        if not isinstance(payload, dict):
            return None
        with self._lock:
            self._put_memory_locked(cache_key, payload)
        return deepcopy(payload)

    def set(self, cache_key: str, value: Mapping[str, Any]) -> None:
        if not _is_safe_cache_key(cache_key):
            raise ValueError("invalid panorama cache key")
        payload = deepcopy(dict(value))
        with self._lock:
            self._put_memory_locked(cache_key, payload)
            if self._max_disk_items > 0:
                self._write_disk_locked(cache_key, payload)

    def delete(self, cache_key: str) -> None:
        if not _is_safe_cache_key(cache_key):
            return
        with self._lock:
            self._memory.pop(cache_key, None)
            if self._max_disk_items > 0:
                path = self._file_path(cache_key)
                try:
                    if path.exists():
                        path.unlink()
                except OSError:
                    pass

    def clear(self) -> None:
        with self._lock:
            self._memory.clear()
            if self._max_disk_items > 0 and self._cache_dir.is_dir():
                for item in self._cache_dir.glob("*.json"):
                    try:
                        item.unlink()
                    except OSError:
                        pass

    def _put_memory_locked(self, cache_key: str, payload: dict[str, Any]) -> None:
        self._memory[cache_key] = deepcopy(payload)
        self._memory.move_to_end(cache_key)
        while len(self._memory) > self._max_memory_items:
            self._memory.popitem(last=False)

    def _write_disk_locked(self, cache_key: str, payload: dict[str, Any]) -> None:
        try:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            target = self._file_path(cache_key)
            tmp = target.with_name(f"{cache_key}.{os.getpid()}.{time.time_ns()}.tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            os.replace(tmp, target)
            self._evict_disk_locked()
        except Exception as exc:
            logger.warning("写入诊疗全景文件缓存失败: key=%s error=%s", cache_key[:12], type(exc).__name__)

    def _evict_disk_locked(self) -> None:
        files = list(self._cache_dir.glob("*.json"))
        if len(files) <= self._max_disk_items:
            return
        files.sort(key=lambda item: item.stat().st_mtime)
        overflow = len(files) - self._max_disk_items
        for old_file in files[:overflow]:
            try:
                old_file.unlink()
            except OSError:
                pass

    async def get_or_compute(
        self,
        cache_key: str,
        producer: Callable[[], Awaitable[dict[str, Any]]],
        *,
        force_refresh: bool = False,
        should_cache: Callable[[dict[str, Any]], bool] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """读取缓存或通过 single-flight 并发锁执行一次 producer。

        返回 (payload, cache_hit)。
        """
        if not force_refresh:
            existing = self.get(cache_key)
            if existing is not None:
                return existing, True

        loop = asyncio.get_running_loop()
        flight_key = f"{cache_key}:{'force' if force_refresh else 'std'}:{id(loop)}"

        owner = False
        with self._inflight_lock:
            task = self._inflight_tasks.get(flight_key)
            if task is None or task.done():
                async def _runner() -> dict[str, Any]:
                    result = await producer()
                    if should_cache is None or should_cache(result):
                        self.set(cache_key, result)
                    return result

                task = asyncio.create_task(_runner())
                self._inflight_tasks[flight_key] = task
                owner = True

        try:
            result = await asyncio.shield(task)
            return deepcopy(result), False
        finally:
            if owner:
                with self._inflight_lock:
                    if self._inflight_tasks.get(flight_key) is task:
                        self._inflight_tasks.pop(flight_key, None)


_DEFAULT_PANORAMA_CACHE = PatientPanoramaCache()


def get_patient_panorama_cache() -> PatientPanoramaCache:
    return _DEFAULT_PANORAMA_CACHE
