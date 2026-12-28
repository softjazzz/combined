"""临床演示病区统一业务时钟与上下文（仅请求级 ContextVar，严禁修改服务器系统时间）。"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Iterator, Literal

DemoMode = Literal["official", "standard", "historical"]

DEMO_STANDARD_SOURCE_ID = "demo_standard"
DEMO_HISTORICAL_SOURCE_ID = "demo_historical"
DEMO_SOURCE_IDS = frozenset({DEMO_STANDARD_SOURCE_ID, DEMO_HISTORICAL_SOURCE_ID})
DEMO_STATE_SOURCE_PREFIX = "demo:"

_SHANGHAI_TZ = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class DemoWardContext:
    """单次请求内的只读演示病区上下文（时间、来源与状态隔离命名空间）。"""

    mode: Literal["standard", "historical"]
    source_id: str
    state_source_id: str
    ward_id: str
    demo_now: datetime  # naive +08:00
    binding: str
    pack_fingerprint: str = ""
    allowed_cases: frozenset[tuple[str, str, str]] = frozenset()


_DEMO_CONTEXT: ContextVar[DemoWardContext | None] = ContextVar(
    "clinical_demo_ward_context",
    default=None,
)


def is_demo_source_id(value: str | None) -> bool:
    clean = str(value or "").strip().lower()
    return clean in DEMO_SOURCE_IDS or clean.startswith(DEMO_STATE_SOURCE_PREFIX)


def build_demo_state_source_id(
    mode: Literal["standard", "historical"],
    ward_id: str,
    pack_fingerprint: str = "",
) -> str:
    clean_mode = str(mode).strip().lower()
    clean_ward = str(ward_id or "").strip().lower()
    if clean_mode not in {"standard", "historical"} or not clean_ward:
        raise ValueError("invalid_demo_state_source_scope")
    clean_fp = str(pack_fingerprint or "").strip().lower()[:12]
    if clean_fp:
        return f"demo:{clean_mode}:{clean_ward}:{clean_fp}"
    return f"demo:{clean_mode}:{clean_ward}"


def parse_demo_state_source_id(value: str | None) -> tuple[Literal["standard", "historical"], str, str] | None:
    raw = str(value or "").strip().lower()
    if not raw.startswith(DEMO_STATE_SOURCE_PREFIX):
        return None
    parts = raw.split(":")
    if len(parts) not in {3, 4}:
        return None
    mode, ward_id = parts[1], parts[2]
    pack_fp = parts[3] if len(parts) == 4 else ""
    if mode not in {"standard", "historical"} or not ward_id:
        return None
    return mode, ward_id, pack_fp  # type: ignore[return-value]


def get_demo_context() -> DemoWardContext | None:
    return _DEMO_CONTEXT.get()


def is_demo_active() -> bool:
    return _DEMO_CONTEXT.get() is not None


def get_demo_state_source_id() -> str | None:
    ctx = _DEMO_CONTEXT.get()
    return ctx.state_source_id if ctx is not None else None


def get_demo_now_naive() -> datetime | None:
    ctx = _DEMO_CONTEXT.get()
    return ctx.demo_now if ctx is not None else None


def get_demo_now_aware() -> datetime | None:
    ctx = _DEMO_CONTEXT.get()
    if ctx is None:
        return None
    return ctx.demo_now.replace(tzinfo=_SHANGHAI_TZ)


def get_demo_utc_now() -> datetime:
    ctx = _DEMO_CONTEXT.get()
    if ctx is None:
        return datetime.now(timezone.utc).replace(microsecond=0)
    return ctx.demo_now.replace(tzinfo=_SHANGHAI_TZ).astimezone(timezone.utc).replace(microsecond=0)


def effective_hospital_now_naive() -> datetime:
    demo_dt = get_demo_now_naive()
    if demo_dt is not None:
        return demo_dt
    return datetime.now(_SHANGHAI_TZ).replace(tzinfo=None, microsecond=0)


def effective_hospital_now_aware() -> datetime:
    demo_dt = get_demo_now_aware()
    if demo_dt is not None:
        return demo_dt
    return datetime.now(_SHANGHAI_TZ).replace(microsecond=0)


def effective_hospital_today() -> date:
    return effective_hospital_now_naive().date()


@contextmanager
def demo_context(ctx: DemoWardContext | None) -> Iterator[DemoWardContext | None]:
    token = _DEMO_CONTEXT.set(ctx)
    try:
        yield ctx
    finally:
        _DEMO_CONTEXT.reset(token)
