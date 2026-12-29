"""运行病历质控严格五条件规则级结果复用缓存。

缓存复用必须同时满足全部 5 项硬条件：
1. 同住院：``(source_id, institute_id, patient_id, visit_id)`` 完全一致；
2. 同规则及执行逻辑版本：``(rule_id, rule_version, engine_version)`` 完全一致；
3. 同规则依赖证据指纹 ``evidence_digest``：仅基于该规则依赖的来源、文书版本、
   撤销/有效状态及来源覆盖完整度生成，不含无关文书；任一依赖文书新增、修改、撤销或
   来源覆盖变化必击穿；
4. 同模型与 Prompt 版本指纹 ``model_prompt_digest``；
5. 同确定性时限与适用性签名 ``maturity_signature``：每次运行必须先基于当前
   ``running_as_of`` 执行确定性到期/适用计算生成签名；一旦未到期跨过到期时刻或出现新
   事件，签名变化强制重评，绝不因正文未变而跳过已到期规则。

状态硬红线：
- 仅允许缓存确定性有效终态（``compliant`` / ``non_compliant`` / ``not_applicable``，
  且对应七态为 ``S01`` / ``S02`` / ``S03``，排除 ``evaluation_window_not_mature``）；
- ``data_gap`` (S04)、``uncertain``/``evaluation_unknown`` (S05)、
  ``evaluation_window_not_mature`` (S06)、``technical_error`` (S07) 一律不跨时点复用。
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Mapping, Protocol

from sqlalchemy import (
    Column,
    Engine,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
    delete,
    select,
)

from .luxian_0609.customer_renderer import ensure_seven_state_fields

CACHEABLE_RUNNING_RAW_STATES: frozenset[str] = frozenset(
    {"compliant", "non_compliant", "not_applicable"}
)
CACHEABLE_RUNNING_SEVEN_STATE_CODES: frozenset[str] = frozenset({"S01", "S02", "S03"})
NON_CACHEABLE_REASON_CODES: frozenset[str] = frozenset(
    {
        "evaluation_window_not_mature",
        "evaluation_window_not_started",
        "policy_definition_pending",
    }
)


def _canonical_json(payload: Any) -> str:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _sha256_hex(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class RunningQcCacheKey:
    """严格绑定全部 5 项条件的规则级缓存键。"""

    # 条件 1：同住院
    source_id: str
    institute_id: str
    patient_id: str
    visit_id: str
    # 条件 2：同规则及执行逻辑版本
    rule_id: str
    rule_version: str
    engine_version: str
    # 条件 3：该规则自身依赖证据、文书版本、撤销状态与来源覆盖完整性指纹
    evidence_digest: str
    # 条件 4：模型与 Prompt 版本指纹
    model_prompt_digest: str
    # 条件 5：基于当前 running_as_of 实时计算的确定性时限与适用性签名
    maturity_signature: str

    def __post_init__(self) -> None:
        required = (
            ("source_id", self.source_id),
            ("institute_id", self.institute_id),
            ("patient_id", self.patient_id),
            ("visit_id", self.visit_id),
            ("rule_id", self.rule_id),
            ("rule_version", self.rule_version),
            ("engine_version", self.engine_version),
            ("evidence_digest", self.evidence_digest),
            ("model_prompt_digest", self.model_prompt_digest),
            ("maturity_signature", self.maturity_signature),
        )
        for field_name, value in required:
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"running cache key missing required field: {field_name}")

    @property
    def digest(self) -> str:
        return _sha256_hex(
            {
                "c1_case": [
                    self.source_id,
                    self.institute_id,
                    self.patient_id,
                    self.visit_id,
                ],
                "c2_rule": [
                    self.rule_id,
                    self.rule_version,
                    self.engine_version,
                ],
                "c3_evidence_digest": self.evidence_digest,
                "c4_model_prompt_digest": self.model_prompt_digest,
                "c5_maturity_signature": self.maturity_signature,
            }
        )

    def as_dict(self) -> dict[str, str]:
        return {
            "cache_key": self.digest,
            "source_id": self.source_id,
            "institute_id": self.institute_id,
            "patient_id": self.patient_id,
            "visit_id": self.visit_id,
            "rule_id": self.rule_id,
            "rule_version": self.rule_version,
            "engine_version": self.engine_version,
            "evidence_digest": self.evidence_digest,
            "model_prompt_digest": self.model_prompt_digest,
            "maturity_signature": self.maturity_signature,
        }


def is_cacheable_running_result(result: Mapping[str, Any] | None) -> bool:
    """判定单条运行质控结果是否允许跨时点复用缓存。

    仅允许确定性有效终态 S01/S02/S03（compliant / non_compliant / not_applicable）；
    任何 S04(data_gap) / S05(uncertain) / S06(evaluation_window_not_mature) / S07(technical_error)
    一律禁止缓存。
    """

    if not isinstance(result, Mapping):
        return False
    raw_status = str(
        result.get("status") or result.get("result_status") or ""
    ).strip().lower()
    if raw_status not in CACHEABLE_RUNNING_RAW_STATES:
        return False
    reason_code = str(result.get("reason_code") or "").strip().lower()
    if reason_code in NON_CACHEABLE_REASON_CODES:
        return False
    seven = ensure_seven_state_fields(result)
    code = str(seven.get("business_status_code") or "").strip().upper()
    return code in CACHEABLE_RUNNING_SEVEN_STATE_CODES


def compute_evidence_digest(
    *,
    rule_id: str,
    dependent_source_keys: tuple[str, ...],
    materials_by_source: Mapping[str, Any],
    coverage_by_source: Mapping[str, Mapping[str, Any]],
) -> str:
    """仅基于本规则依赖来源计算证据、版本、撤销状态与覆盖完整度指纹（排除无关文书）。"""

    per_source: list[dict[str, Any]] = []
    for source_key in sorted(set(dependent_source_keys)):
        if source_key == "evaluation_context.horizon":
            # 评价时点由条件 5（maturity_signature）承担，避免仅时间前移却无到期变化时失效。
            continue
        raw_items = materials_by_source.get(source_key) or ()
        normalized_items = []
        for item in raw_items:
            if isinstance(item, Mapping):
                normalized_items.append(
                    {
                        "key": str(item.get("key") or item.get("document_id") or item.get("order_id") or ""),
                        "version": str(item.get("version") or ""),
                        "state": str(item.get("state") or item.get("document_status") or "active"),
                        "at": str(item.get("at") or ""),
                        "seen": str(item.get("seen") or ""),
                        "modified_at": str(item.get("modified_at") or item.get("last_modified_datetime") or ""),
                        "data_hash": (
                            str(item["data_hash"])
                            if item.get("data_hash")
                            else _sha256_hex(item.get("data", item))
                        ),
                    }
                )
        normalized_items.sort(
            key=lambda entry: (
                entry["key"],
                entry["version"],
                entry["state"],
                entry["data_hash"],
            )
        )
        cov = coverage_by_source.get(source_key) or {}
        per_source.append(
            {
                "source_key": source_key,
                "complete": bool(cov.get("complete", False)),
                "status": str(cov.get("status") or ("complete" if cov.get("complete") else "partial")),
                "items": normalized_items,
            }
        )
    return _sha256_hex({"rule_id": rule_id, "sources": per_source})


def compute_model_prompt_digest(
    *,
    rule_id: str,
    decision_authority: str,
    model_name: str,
    prompt_version: str,
    contract_version: str,
    rule_version: str,
) -> str:
    """计算条件 4：模型与 Prompt 版本指纹。"""

    uses_llm = decision_authority != "program_only"
    return _sha256_hex(
        {
            "rule_id": rule_id,
            "decision_authority": decision_authority,
            "model_name": str(model_name or "").strip() if uses_llm else "program_only",
            "prompt_version": str(prompt_version or "").strip(),
            "contract_version": str(contract_version or "").strip(),
            "rule_version": str(rule_version or "").strip(),
        }
    )


def build_maturity_signature(payload: Mapping[str, Any]) -> str:
    """将确定性时限与适用性计算结果编码为条件 5 的稳定 SHA-256 签名。"""

    return _sha256_hex(dict(payload))


@dataclass
class RunningQcCacheStats:
    """规则级复用缓存运行统计（供单测及千例性能基准评估使用）。"""

    lookups: int = 0
    hits: int = 0
    misses: int = 0
    stores: int = 0
    skipped_non_cacheable: int = 0
    skipped_llm_calls: int = 0
    estimated_saved_tokens: int = 0

    @property
    def hit_rate(self) -> float:
        return round(self.hits / self.lookups, 6) if self.lookups > 0 else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "lookups": self.lookups,
            "hits": self.hits,
            "misses": self.misses,
            "hit_rate": self.hit_rate,
            "stores": self.stores,
            "skipped_non_cacheable": self.skipped_non_cacheable,
            "skipped_llm_calls": self.skipped_llm_calls,
            "estimated_saved_tokens": self.estimated_saved_tokens,
        }


@dataclass(frozen=True)
class CachedRunningRuleEntry:
    cache_key: str
    rule_id: str
    result: dict[str, Any]
    llm_call_count: int = 0
    total_tokens: int = 0
    stored_at: str = ""


class RunningQcCacheStore(Protocol):
    """运行质控规则级缓存存储协议。"""

    def get(self, key: RunningQcCacheKey) -> CachedRunningRuleEntry | None: ...

    def put(
        self,
        key: RunningQcCacheKey,
        result: Mapping[str, Any],
        *,
        llm_call_count: int = 0,
        total_tokens: int = 0,
    ) -> bool: ...

    def stats(self) -> RunningQcCacheStats: ...

    def clear(self) -> None: ...


class InMemoryRunningQcCache:
    """线程安全的进程内五条件规则级结果复用缓存。"""

    def __init__(self, *, max_entries: int | None = None) -> None:
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._entries: dict[str, CachedRunningRuleEntry] = {}
        self._stats = RunningQcCacheStats()

    def get(self, key: RunningQcCacheKey) -> CachedRunningRuleEntry | None:
        digest = key.digest
        with self._lock:
            self._stats.lookups += 1
            entry = self._entries.get(digest)
            if entry is None or not is_cacheable_running_result(entry.result):
                self._stats.misses += 1
                return None
            self._stats.hits += 1
            self._stats.skipped_llm_calls += max(0, entry.llm_call_count)
            self._stats.estimated_saved_tokens += max(0, entry.total_tokens)
            return CachedRunningRuleEntry(
                cache_key=entry.cache_key,
                rule_id=entry.rule_id,
                result=deepcopy(entry.result),
                llm_call_count=entry.llm_call_count,
                total_tokens=entry.total_tokens,
                stored_at=entry.stored_at,
            )

    def put(
        self,
        key: RunningQcCacheKey,
        result: Mapping[str, Any],
        *,
        llm_call_count: int = 0,
        total_tokens: int = 0,
    ) -> bool:
        if not is_cacheable_running_result(result):
            with self._lock:
                self._stats.skipped_non_cacheable += 1
            return False
        digest = key.digest
        entry = CachedRunningRuleEntry(
            cache_key=digest,
            rule_id=key.rule_id,
            result=deepcopy(dict(result)),
            llm_call_count=max(0, int(llm_call_count)),
            total_tokens=max(0, int(total_tokens)),
            stored_at=datetime.now(timezone.utc).isoformat(),
        )
        with self._lock:
            if (
                self._max_entries is not None
                and self._max_entries > 0
                and digest not in self._entries
                and len(self._entries) >= self._max_entries
            ):
                oldest_key = next(iter(self._entries))
                del self._entries[oldest_key]
            self._entries[digest] = entry
            self._stats.stores += 1
        return True

    def stats(self) -> RunningQcCacheStats:
        with self._lock:
            return RunningQcCacheStats(
                lookups=self._stats.lookups,
                hits=self._stats.hits,
                misses=self._stats.misses,
                stores=self._stats.stores,
                skipped_non_cacheable=self._stats.skipped_non_cacheable,
                skipped_llm_calls=self._stats.skipped_llm_calls,
                estimated_saved_tokens=self._stats.estimated_saved_tokens,
            )

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._stats = RunningQcCacheStats()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


class SQLiteRunningQcCache:
    """轻量 SQLite 持久化五条件规则级结果复用缓存。"""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS running_qc_result_cache (
                cache_key TEXT PRIMARY KEY,
                source_id TEXT NOT NULL,
                institute_id TEXT NOT NULL,
                patient_id TEXT NOT NULL,
                visit_id TEXT NOT NULL,
                rule_id TEXT NOT NULL,
                rule_version TEXT NOT NULL,
                engine_version TEXT NOT NULL,
                evidence_digest TEXT NOT NULL,
                model_prompt_digest TEXT NOT NULL,
                maturity_signature TEXT NOT NULL,
                result_json TEXT NOT NULL,
                llm_call_count INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                stored_at TEXT NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_running_qc_cache_case_rule
            ON running_qc_result_cache (source_id, institute_id, patient_id, visit_id, rule_id)
            """
        )
        self._conn.commit()
        self._stats = RunningQcCacheStats()

    def get(self, key: RunningQcCacheKey) -> CachedRunningRuleEntry | None:
        digest = key.digest
        with self._lock:
            self._stats.lookups += 1
            row = self._conn.execute(
                """
                SELECT cache_key, rule_id, result_json, llm_call_count, total_tokens, stored_at
                FROM running_qc_result_cache
                WHERE cache_key = ?
                """,
                (digest,),
            ).fetchone()
            if row is None:
                self._stats.misses += 1
                return None
            try:
                result = json.loads(row[2])
            except (TypeError, ValueError):
                self._stats.misses += 1
                return None
            if not is_cacheable_running_result(result):
                self._stats.misses += 1
                return None
            llm_calls = max(0, int(row[3] or 0))
            tokens = max(0, int(row[4] or 0))
            self._stats.hits += 1
            self._stats.skipped_llm_calls += llm_calls
            self._stats.estimated_saved_tokens += tokens
            return CachedRunningRuleEntry(
                cache_key=str(row[0]),
                rule_id=str(row[1]),
                result=result,
                llm_call_count=llm_calls,
                total_tokens=tokens,
                stored_at=str(row[5] or ""),
            )

    def put(
        self,
        key: RunningQcCacheKey,
        result: Mapping[str, Any],
        *,
        llm_call_count: int = 0,
        total_tokens: int = 0,
    ) -> bool:
        if not is_cacheable_running_result(result):
            with self._lock:
                self._stats.skipped_non_cacheable += 1
            return False
        digest = key.digest
        payload_json = _canonical_json(dict(result))
        stored_at = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO running_qc_result_cache (
                    cache_key, source_id, institute_id, patient_id, visit_id,
                    rule_id, rule_version, engine_version,
                    evidence_digest, model_prompt_digest, maturity_signature,
                    result_json, llm_call_count, total_tokens, stored_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    digest,
                    key.source_id,
                    key.institute_id,
                    key.patient_id,
                    key.visit_id,
                    key.rule_id,
                    key.rule_version,
                    key.engine_version,
                    key.evidence_digest,
                    key.model_prompt_digest,
                    key.maturity_signature,
                    payload_json,
                    max(0, int(llm_call_count)),
                    max(0, int(total_tokens)),
                    stored_at,
                ),
            )
            self._conn.commit()
            self._stats.stores += 1
        return True

    def stats(self) -> RunningQcCacheStats:
        with self._lock:
            return RunningQcCacheStats(
                lookups=self._stats.lookups,
                hits=self._stats.hits,
                misses=self._stats.misses,
                stores=self._stats.stores,
                skipped_non_cacheable=self._stats.skipped_non_cacheable,
                skipped_llm_calls=self._stats.skipped_llm_calls,
                estimated_saved_tokens=self._stats.estimated_saved_tokens,
            )

    def clear(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM running_qc_result_cache")
            self._conn.commit()
            self._stats = RunningQcCacheStats()

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class SQLAlchemyRunningQcCache:
    """兼容 SQLite 与 PostgreSQL 的 SQLAlchemy Core 规则级缓存存储。"""

    def __init__(
        self,
        engine_or_url: Engine | str,
        *,
        schema: str | None = None,
        table_name: str = "running_qc_result_cache",
    ) -> None:
        self._owns_engine = isinstance(engine_or_url, str)
        self._engine = (
            create_engine(engine_or_url, future=True)
            if isinstance(engine_or_url, str)
            else engine_or_url
        )
        effective_schema = (
            schema
            if schema and self._engine.dialect.name != "sqlite"
            else None
        )
        self._metadata = MetaData(schema=effective_schema)
        self._table = Table(
            table_name,
            self._metadata,
            Column("cache_key", String(64), primary_key=True),
            Column("source_id", String(128), nullable=False),
            Column("institute_id", String(128), nullable=False),
            Column("patient_id", String(128), nullable=False),
            Column("visit_id", String(128), nullable=False),
            Column("rule_id", String(64), nullable=False),
            Column("rule_version", String(64), nullable=False),
            Column("engine_version", String(64), nullable=False),
            Column("evidence_digest", String(64), nullable=False),
            Column("model_prompt_digest", String(64), nullable=False),
            Column("maturity_signature", String(64), nullable=False),
            Column("result_json", Text, nullable=False),
            Column("llm_call_count", String(16), nullable=False, default="0"),
            Column("total_tokens", String(16), nullable=False, default="0"),
            Column("stored_at", String(64), nullable=False),
        )
        self._metadata.create_all(self._engine, checkfirst=True)
        self._lock = threading.Lock()
        self._stats = RunningQcCacheStats()

    def get(self, key: RunningQcCacheKey) -> CachedRunningRuleEntry | None:
        digest = key.digest
        with self._lock:
            self._stats.lookups += 1
        with self._engine.connect() as conn:
            row = conn.execute(
                select(
                    self._table.c.cache_key,
                    self._table.c.rule_id,
                    self._table.c.result_json,
                    self._table.c.llm_call_count,
                    self._table.c.total_tokens,
                    self._table.c.stored_at,
                ).where(self._table.c.cache_key == digest)
            ).first()
        if row is None:
            with self._lock:
                self._stats.misses += 1
            return None
        try:
            result = json.loads(row[2])
        except (TypeError, ValueError):
            with self._lock:
                self._stats.misses += 1
            return None
        if not is_cacheable_running_result(result):
            with self._lock:
                self._stats.misses += 1
            return None
        llm_calls = max(0, int(row[3] or 0))
        tokens = max(0, int(row[4] or 0))
        with self._lock:
            self._stats.hits += 1
            self._stats.skipped_llm_calls += llm_calls
            self._stats.estimated_saved_tokens += tokens
        return CachedRunningRuleEntry(
            cache_key=str(row[0]),
            rule_id=str(row[1]),
            result=result,
            llm_call_count=llm_calls,
            total_tokens=tokens,
            stored_at=str(row[5] or ""),
        )

    def put(
        self,
        key: RunningQcCacheKey,
        result: Mapping[str, Any],
        *,
        llm_call_count: int = 0,
        total_tokens: int = 0,
    ) -> bool:
        if not is_cacheable_running_result(result):
            with self._lock:
                self._stats.skipped_non_cacheable += 1
            return False
        digest = key.digest
        values = {
            "cache_key": digest,
            "source_id": key.source_id,
            "institute_id": key.institute_id,
            "patient_id": key.patient_id,
            "visit_id": key.visit_id,
            "rule_id": key.rule_id,
            "rule_version": key.rule_version,
            "engine_version": key.engine_version,
            "evidence_digest": key.evidence_digest,
            "model_prompt_digest": key.model_prompt_digest,
            "maturity_signature": key.maturity_signature,
            "result_json": _canonical_json(dict(result)),
            "llm_call_count": str(max(0, int(llm_call_count))),
            "total_tokens": str(max(0, int(total_tokens))),
            "stored_at": datetime.now(timezone.utc).isoformat(),
        }
        with self._engine.begin() as conn:
            conn.execute(delete(self._table).where(self._table.c.cache_key == digest))
            conn.execute(self._table.insert().values(**values))
        with self._lock:
            self._stats.stores += 1
        return True

    def stats(self) -> RunningQcCacheStats:
        with self._lock:
            return RunningQcCacheStats(
                lookups=self._stats.lookups,
                hits=self._stats.hits,
                misses=self._stats.misses,
                stores=self._stats.stores,
                skipped_non_cacheable=self._stats.skipped_non_cacheable,
                skipped_llm_calls=self._stats.skipped_llm_calls,
                estimated_saved_tokens=self._stats.estimated_saved_tokens,
            )

    def clear(self) -> None:
        with self._engine.begin() as conn:
            conn.execute(delete(self._table))
        with self._lock:
            self._stats = RunningQcCacheStats()

    def close(self) -> None:
        if self._owns_engine:
            self._engine.dispose()


__all__ = [
    "CACHEABLE_RUNNING_RAW_STATES",
    "CACHEABLE_RUNNING_SEVEN_STATE_CODES",
    "NON_CACHEABLE_REASON_CODES",
    "CachedRunningRuleEntry",
    "InMemoryRunningQcCache",
    "RunningQcCacheKey",
    "RunningQcCacheStats",
    "RunningQcCacheStore",
    "SQLAlchemyRunningQcCache",
    "SQLiteRunningQcCache",
    "build_maturity_signature",
    "compute_evidence_digest",
    "compute_model_prompt_digest",
    "is_cacheable_running_result",
]
