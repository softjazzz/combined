"""轻量级会话内临床事实复用遥测（ContextVar 隔离，零额外存储/平台依赖）。

严格区分：
- ``logical_requests``：逻辑核验请求次数；
- ``actual_llm_calls``：实际发出的模型调用次数（不混入供应商前缀缓存）；
- ``shared_fact_generated``：有效共享临床事实生成次数；
- ``shared_fact_consumed``：有效共享临床事实消费次数（含首次生成消费与后续复用消费）；
- ``shared_fact_reuse_hits``：命中同快照共享事实缓存/在途去重、真正免调模型的复用命中次数。

未激活上下文时所有记录方法均为零开销空操作。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ClinicalFactReuseSession:
    shared_fact_generated: int = 0
    shared_fact_consumed: int = 0
    shared_fact_reuse_hits: int = 0
    logical_requests: int = 0
    actual_llm_calls: int = 0
    by_domain: dict[str, dict[str, int]] = field(default_factory=dict)
    _implicit_consumer_keys: set[tuple[str, Any, str]] = field(
        default_factory=set, repr=False
    )

    def _domain_bucket(self, domain: str) -> dict[str, int]:
        key = str(domain or "unknown")
        bucket = self.by_domain.get(key)
        if bucket is None:
            bucket = {
                "generated": 0,
                "consumed": 0,
                "reuse_hits": 0,
                "logical_requests": 0,
                "actual_llm_calls": 0,
            }
            self.by_domain[key] = bucket
        return bucket

    def record_logical_request(self, domain: str, count: int = 1) -> None:
        if count <= 0:
            return
        self.logical_requests += count
        self._domain_bucket(domain)["logical_requests"] += count

    def record_actual_llm_calls(self, domain: str, count: int = 1) -> None:
        if count <= 0:
            return
        self.actual_llm_calls += count
        self._domain_bucket(domain)["actual_llm_calls"] += count

    def record_generated(self, domain: str, count: int = 1) -> None:
        if count <= 0:
            return
        self.shared_fact_generated += count
        self._domain_bucket(domain)["generated"] += count

    def record_consumed(self, domain: str, count: int = 1) -> None:
        if count <= 0:
            return
        self.shared_fact_consumed += count
        self._domain_bucket(domain)["consumed"] += count

    def record_reuse_hit(self, domain: str, count: int = 1) -> None:
        if count <= 0:
            return
        self.shared_fact_reuse_hits += count
        self._domain_bucket(domain)["reuse_hits"] += count

    def record_implicit_reuse_once(
        self, domain: str, fact_key: Any, consumer_id: str
    ) -> bool:
        """为无法显式传参的只读消费端（如 04-05-03）按 (domain, fact_key, consumer_id) 去重记一次复用命中。"""
        marker = (str(domain or "unknown"), fact_key, str(consumer_id or ""))
        if marker in self._implicit_consumer_keys:
            return False
        self._implicit_consumer_keys.add(marker)
        self.record_logical_request(domain)
        self.record_consumed(domain)
        self.record_reuse_hit(domain)
        return True

    def snapshot(self) -> dict[str, Any]:
        return {
            "shared_fact_generated": self.shared_fact_generated,
            "shared_fact_consumed": self.shared_fact_consumed,
            "shared_fact_reuse_hits": self.shared_fact_reuse_hits,
            "logical_requests": self.logical_requests,
            "actual_llm_calls": self.actual_llm_calls,
            "by_domain": {
                domain: dict(counts) for domain, counts in self.by_domain.items()
            },
        }


_CURRENT_SESSION: ContextVar[ClinicalFactReuseSession | None] = ContextVar(
    "luxian_0609_clinical_fact_reuse_telemetry",
    default=None,
)


def current_clinical_fact_reuse_telemetry() -> ClinicalFactReuseSession | None:
    return _CURRENT_SESSION.get()


@contextmanager
def clinical_fact_reuse_telemetry(
    session: ClinicalFactReuseSession | None = None,
) -> Iterator[ClinicalFactReuseSession]:
    active = session if session is not None else ClinicalFactReuseSession()
    token = _CURRENT_SESSION.set(active)
    try:
        yield active
    finally:
        _CURRENT_SESSION.reset(token)


def record_logical_request(domain: str, count: int = 1) -> None:
    session = _CURRENT_SESSION.get()
    if session is not None:
        session.record_logical_request(domain, count)


def record_actual_llm_calls(domain: str, count: int = 1) -> None:
    session = _CURRENT_SESSION.get()
    if session is not None:
        session.record_actual_llm_calls(domain, count)


def record_generated(domain: str, count: int = 1) -> None:
    session = _CURRENT_SESSION.get()
    if session is not None:
        session.record_generated(domain, count)


def record_consumed(domain: str, count: int = 1) -> None:
    session = _CURRENT_SESSION.get()
    if session is not None:
        session.record_consumed(domain, count)


def record_reuse_hit(domain: str, count: int = 1) -> None:
    session = _CURRENT_SESSION.get()
    if session is not None:
        session.record_reuse_hit(domain, count)


def record_implicit_reuse_once(domain: str, fact_key: Any, consumer_id: str) -> bool:
    session = _CURRENT_SESSION.get()
    if session is None:
        return False
    return session.record_implicit_reuse_once(domain, fact_key, consumer_id)


__all__ = [
    "ClinicalFactReuseSession",
    "clinical_fact_reuse_telemetry",
    "current_clinical_fact_reuse_telemetry",
    "record_actual_llm_calls",
    "record_consumed",
    "record_generated",
    "record_implicit_reuse_once",
    "record_logical_request",
    "record_reuse_hit",
]
