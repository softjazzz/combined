"""按本人 + 病例三键隔离的出院草稿会话暂存与乐观锁版本控制。

安全与工程边界：
1. 默认 fail-closed：缺少合法 actor_id 或完整三键直接拒绝（DraftAccessError -> 403）。
2. 严格按 (actor_id, institute_id|patient_id|visit_id) 隔离，不同医生、不同病例完全互不可见。
3. 乐观锁 expected_revision 严格校验：双窗口并发冲突抛 DraftRevisionConflictError（409），
   携带服务端最新 draft_revision 与变更栏目摘要，绝不静默覆盖手稿。
4. 维护最近 10 步撤销历史栈（MAX_HISTORY = 10）；每次保存、撤销或恢复均严格递增 draft_revision，
   确保即使撤销回完全相同的正文，也绝不能复用旧 check_id。
5. 默认使用线程安全进程内存储，可选指定 git 仓库外的运行期 SQLite 文件持久化（严禁写入仓库目录）。
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from threading import RLock
from typing import Any, Mapping, Sequence

from .supplements import normalize_tri_key

MAX_HISTORY = 10


class DraftAccessError(PermissionError):
    """草稿会话缺少合法医生或三键身份时触发（映射 403）。"""


class DraftRevisionConflictError(RuntimeError):
    """草稿乐观锁版本冲突异常（映射 409）。"""

    def __init__(
        self,
        *,
        expected_revision: int,
        current_revision: int,
        changed_fields: Sequence[str] = (),
        updated_at: str | None = None,
        material_version: str = "",
    ):
        self.expected_revision = expected_revision
        self.current_revision = current_revision
        self.changed_fields = list(changed_fields)
        self.updated_at = updated_at
        self.material_version = material_version
        summary = f"（涉及栏目：{'、'.join(self.changed_fields)}）" if self.changed_fields else ""
        self.message = (
            f"草稿版本冲突：本地预期版本 {expected_revision}，服务端最新版本为 {current_revision}{summary}，"
            "已保留当前手稿，请刷新对照后再保存"
        )
        super().__init__(self.message)

    def to_detail(self) -> dict[str, Any]:
        return {
            "message": self.message,
            "expected_revision": self.expected_revision,
            "current_revision": self.current_revision,
            "changed_fields": self.changed_fields,
            "updated_at": self.updated_at,
            "material_version": self.material_version,
        }


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds") + "Z"


def _validate_scope(actor_id: str, tri_key: Any) -> tuple[str, str]:
    actor = str(actor_id or "").strip()
    if not actor:
        raise DraftAccessError("缺少医生身份标识，拒绝访问草稿会话")
    if isinstance(tri_key, Mapping):
        parts = [str(tri_key.get(k) or "").strip() for k in ("institute_id", "patient_id", "visit_id")]
    elif isinstance(tri_key, (tuple, list)):
        parts = [str(x or "").strip() for x in tri_key]
    else:
        raw = normalize_tri_key(tri_key)
        parts = [p.strip() for p in raw.split("|")]
    if len(parts) != 3 or any(not p for p in parts):
        raise DraftAccessError("缺少完整病例三键，拒绝访问草稿会话")
    return actor, "|".join(parts)


def _normalize_manual_ranges(manual_ranges: Any) -> dict[str, list[dict[str, Any]]]:
    if not isinstance(manual_ranges, Mapping):
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    for k, items in manual_ranges.items():
        if not isinstance(k, str) or not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
            continue
        cleaned: list[dict[str, Any]] = []
        for item in items:
            row = item.model_dump() if hasattr(item, "model_dump") else (dict(item) if isinstance(item, Mapping) else None)
            if row is None:
                continue
            cleaned.append(row)
        out[k] = cleaned
    return out


def _normalize_supplements(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        return []
    out: list[dict[str, Any]] = []
    for item in items:
        row = item.model_dump() if hasattr(item, "model_dump") else (dict(item) if isinstance(item, Mapping) else None)
        if row is not None:
            out.append(row)
    return out


def _changed_field_keys(old_values: Mapping[str, Any], new_values: Mapping[str, Any]) -> list[str]:
    keys = sorted(set(old_values.keys()) | set(new_values.keys()))
    return [k for k in keys if str(old_values.get(k) or "") != str(new_values.get(k) or "")]


def _empty_session(actor_id: str, tri_key_str: str) -> dict[str, Any]:
    return {
        "exists": False,
        "actor_id": actor_id,
        "tri_key": tri_key_str,
        "draft_revision": 0,
        "material_version": "",
        "values": {},
        "confirmed_supplements": [],
        "manual_ranges": {},
        "medication_decision": "pending",
        "none_reason": "",
        "history": [],
        "history_count": 0,
        "updated_at": None,
        "last_changed_fields": [],
    }


class DraftSessionStore:
    """线程安全草稿会话存储（支持纯内存或运行期独立 SQLite 持久化）。"""

    def __init__(self, db_path: str | Path | None = None):
        self._lock = RLock()
        self._sessions: dict[tuple[str, str], dict[str, Any]] = {}
        self._db_path = Path(db_path) if db_path else None
        if self._db_path is not None:
            self._init_sqlite()

    def _init_sqlite(self) -> None:
        assert self._db_path is not None
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(self._db_path)) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS discharge_draft_sessions (
                    actor_id TEXT NOT NULL,
                    tri_key TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (actor_id, tri_key)
                )
                """
            )
            conn.commit()

    def _read_raw(self, key: tuple[str, str]) -> dict[str, Any] | None:
        if key in self._sessions:
            return deepcopy(self._sessions[key])
        if self._db_path is None:
            return None
        with sqlite3.connect(str(self._db_path)) as conn:
            row = conn.execute(
                "SELECT payload_json FROM discharge_draft_sessions WHERE actor_id = ? AND tri_key = ?",
                key,
            ).fetchone()
        if not row:
            return None
        loaded = json.loads(row[0])
        self._sessions[key] = deepcopy(loaded)
        return loaded

    def _write_raw(self, key: tuple[str, str], record: dict[str, Any]) -> None:
        self._sessions[key] = deepcopy(record)
        if self._db_path is None:
            return
        with sqlite3.connect(str(self._db_path)) as conn:
            conn.execute(
                """
                INSERT INTO discharge_draft_sessions (actor_id, tri_key, payload_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(actor_id, tri_key) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (
                    key[0],
                    key[1],
                    json.dumps(record, ensure_ascii=False, sort_keys=True),
                    str(record.get("updated_at") or _now_iso()),
                ),
            )
            conn.commit()

    def load_session(self, actor_id: str, tri_key: Any) -> dict[str, Any]:
        actor, tri_str = _validate_scope(actor_id, tri_key)
        with self._lock:
            existing = self._read_raw((actor, tri_str))
            if existing is None:
                return _empty_session(actor, tri_str)
            return deepcopy(existing)

    def save_session(
        self,
        actor_id: str,
        tri_key: Any,
        *,
        expected_revision: int,
        material_version: str,
        values: Mapping[str, str],
        confirmed_supplements: Sequence[Mapping[str, Any]] = (),
        manual_ranges: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        medication_decision: str = "pending",
        none_reason: str = "",
        action: str = "save",
    ) -> dict[str, Any]:
        actor, tri_str = _validate_scope(actor_id, tri_key)
        exp_rev = int(expected_revision)
        if exp_rev < 0:
            raise ValueError("expected_revision 不能为负数")

        clean_values = {str(k): str(v or "") for k, v in (values or {}).items()}
        clean_supplements = _normalize_supplements(confirmed_supplements)
        clean_manual = _normalize_manual_ranges(manual_ranges)
        clean_decision = str(medication_decision or "pending")
        clean_none_reason = str(none_reason or "")
        clean_material_ver = str(material_version or "")

        with self._lock:
            existing = self._read_raw((actor, tri_str))
            current_rev = int(existing["draft_revision"]) if existing else 0
            if exp_rev != current_rev:
                changed = _changed_field_keys(
                    existing.get("values", {}) if existing else {},
                    clean_values,
                )
                raise DraftRevisionConflictError(
                    expected_revision=exp_rev,
                    current_revision=current_rev,
                    changed_fields=changed or (existing.get("last_changed_fields", []) if existing else []),
                    updated_at=existing.get("updated_at") if existing else None,
                    material_version=existing.get("material_version", "") if existing else "",
                )

            history: list[dict[str, Any]] = list(existing.get("history", [])) if existing else []
            if existing is not None:
                snapshot = {
                    "draft_revision": current_rev,
                    "saved_at": existing.get("updated_at"),
                    "material_version": existing.get("material_version", ""),
                    "values": deepcopy(existing.get("values", {})),
                    "confirmed_supplements": deepcopy(existing.get("confirmed_supplements", [])),
                    "manual_ranges": deepcopy(existing.get("manual_ranges", {})),
                    "medication_decision": existing.get("medication_decision", "pending"),
                    "none_reason": existing.get("none_reason", ""),
                    "action": existing.get("last_action", "save"),
                }
                history.append(snapshot)
                if len(history) > MAX_HISTORY:
                    history = history[-MAX_HISTORY:]

            next_rev = current_rev + 1
            now = _now_iso()
            changed_fields = _changed_field_keys(
                existing.get("values", {}) if existing else {},
                clean_values,
            )
            record = {
                "exists": True,
                "actor_id": actor,
                "tri_key": tri_str,
                "draft_revision": next_rev,
                "material_version": clean_material_ver,
                "values": clean_values,
                "confirmed_supplements": clean_supplements,
                "manual_ranges": clean_manual,
                "medication_decision": clean_decision,
                "none_reason": clean_none_reason,
                "history": history,
                "history_count": len(history),
                "updated_at": now,
                "last_changed_fields": changed_fields,
                "last_action": action,
            }
            self._write_raw((actor, tri_str), record)
            return deepcopy(record)

    def undo_session(
        self,
        actor_id: str,
        tri_key: Any,
        *,
        expected_revision: int,
        steps: int = 1,
    ) -> dict[str, Any]:
        """从最近 10 步撤销栈恢复快照，且严格递增 draft_revision（绝不复用旧 check_id）。"""
        actor, tri_str = _validate_scope(actor_id, tri_key)
        exp_rev = int(expected_revision)
        step_count = max(1, int(steps or 1))
        with self._lock:
            existing = self._read_raw((actor, tri_str))
            current_rev = int(existing["draft_revision"]) if existing else 0
            if exp_rev != current_rev:
                raise DraftRevisionConflictError(
                    expected_revision=exp_rev,
                    current_revision=current_rev,
                    changed_fields=existing.get("last_changed_fields", []) if existing else [],
                    updated_at=existing.get("updated_at") if existing else None,
                    material_version=existing.get("material_version", "") if existing else "",
                )
            if existing is None or not existing.get("history"):
                raise ValueError("当前没有可撤销的历史版本")

            history = list(existing["history"])
            target = None
            for _ in range(min(step_count, len(history))):
                target = history.pop()
            assert target is not None

            next_rev = current_rev + 1
            now = _now_iso()
            changed_fields = _changed_field_keys(existing.get("values", {}), target.get("values", {}))
            record = {
                "exists": True,
                "actor_id": actor,
                "tri_key": tri_str,
                "draft_revision": next_rev,
                "material_version": str(target.get("material_version") or existing.get("material_version") or ""),
                "values": deepcopy(target.get("values", {})),
                "confirmed_supplements": deepcopy(target.get("confirmed_supplements", [])),
                "manual_ranges": deepcopy(target.get("manual_ranges", {})),
                "medication_decision": str(target.get("medication_decision") or "pending"),
                "none_reason": str(target.get("none_reason") or ""),
                "history": history,
                "history_count": len(history),
                "updated_at": now,
                "last_changed_fields": changed_fields,
                "last_action": "undo",
                "restored_from_revision": int(target.get("draft_revision") or 0),
            }
            self._write_raw((actor, tri_str), record)
            return deepcopy(record)

    def clear(self) -> None:
        with self._lock:
            self._sessions.clear()
            if self._db_path is not None and self._db_path.exists():
                with sqlite3.connect(str(self._db_path)) as conn:
                    conn.execute("DELETE FROM discharge_draft_sessions")
                    conn.commit()


def _resolve_default_db_path() -> str | None:
    configured = os.getenv("MEDQC_DISCHARGE_DRAFT_STORE_PATH", "").strip()
    return configured or None


_DEFAULT_STORE = DraftSessionStore(db_path=_resolve_default_db_path())


def load_session(actor_id: str, tri_key: Any) -> dict[str, Any]:
    return _DEFAULT_STORE.load_session(actor_id, tri_key)


def save_session(
    actor_id: str,
    tri_key: Any,
    *,
    expected_revision: int,
    material_version: str,
    values: Mapping[str, str],
    confirmed_supplements: Sequence[Mapping[str, Any]] = (),
    manual_ranges: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    medication_decision: str = "pending",
    none_reason: str = "",
    action: str = "save",
) -> dict[str, Any]:
    return _DEFAULT_STORE.save_session(
        actor_id,
        tri_key,
        expected_revision=expected_revision,
        material_version=material_version,
        values=values,
        confirmed_supplements=confirmed_supplements,
        manual_ranges=manual_ranges,
        medication_decision=medication_decision,
        none_reason=none_reason,
        action=action,
    )


def undo_session(
    actor_id: str,
    tri_key: Any,
    *,
    expected_revision: int,
    steps: int = 1,
) -> dict[str, Any]:
    return _DEFAULT_STORE.undo_session(
        actor_id,
        tri_key,
        expected_revision=expected_revision,
        steps=steps,
    )


def clear_sessions() -> None:
    _DEFAULT_STORE.clear()
