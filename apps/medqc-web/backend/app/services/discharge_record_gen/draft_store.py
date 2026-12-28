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
import tempfile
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
        server_values: Mapping[str, str] | None = None,
        message: str | None = None,
        code: str | None = None,
    ):
        self.expected_revision = expected_revision
        self.current_revision = current_revision
        self.changed_fields = list(changed_fields)
        self.updated_at = updated_at
        self.material_version = material_version
        self.server_values = {str(k): str(v or "") for k, v in (server_values or {}).items()}
        self.code = code
        summary = f"（涉及栏目：{'、'.join(self.changed_fields)}）" if self.changed_fields else ""
        self.message = (
            message
            if message is not None
            else (
                f"草稿版本冲突：本地预期版本 {expected_revision}，服务端最新版本为 {current_revision}{summary}，"
                "已保留当前手稿，请刷新对照后再保存"
            )
        )
        super().__init__(self.message)

    def to_detail(self) -> dict[str, Any]:
        detail = {
            "message": self.message,
            "expected_revision": self.expected_revision,
            "current_revision": self.current_revision,
            "draft_revision": self.current_revision,
            "changed_fields": self.changed_fields,
            "updated_at": self.updated_at,
            "material_version": self.material_version,
            "server_values": self.server_values,
        }
        if self.code:
            detail["code"] = self.code
        return detail


def _now_iso() -> str:
    from ..clinical_demo_ward.clock import get_demo_utc_now

    return get_demo_utc_now().replace(tzinfo=None).isoformat(timespec="seconds") + "Z"


def _parse_utc_iso(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _has_future_demo_version(existing: Mapping[str, Any] | None) -> bool:
    if existing is None:
        return False
    from ..clinical_demo_ward.clock import get_demo_utc_now, is_demo_active

    if not is_demo_active():
        return False
    cutoff = get_demo_utc_now()
    upd = _parse_utc_iso(existing.get("updated_at"))
    return upd is not None and upd > cutoff


def _apply_demo_clock_visibility(
    actor: str,
    tri_str: str,
    existing: dict[str, Any] | None,
) -> dict[str, Any]:
    """演示模式下时钟回拨时隐藏未来草稿；若历史快照中存在 <= demo_now 的旧版则还原该时点视图。"""
    if existing is None:
        return _empty_session(actor, tri_str)
    from ..clinical_demo_ward.clock import get_demo_utc_now, is_demo_active

    if not is_demo_active():
        return deepcopy(existing)

    cutoff = get_demo_utc_now()
    upd = _parse_utc_iso(existing.get("updated_at"))
    if upd is None or upd <= cutoff:
        return deepcopy(existing)

    history = existing.get("history") or []
    visible_history: list[dict[str, Any]] = []
    for snap in history:
        snap_dt = _parse_utc_iso(snap.get("saved_at"))
        if snap_dt is not None and snap_dt <= cutoff:
            visible_history.append(snap)
    if not visible_history:
        return _empty_session(actor, tri_str)

    latest = visible_history[-1]
    prior_history = visible_history[:-1]
    return {
        "exists": True,
        "actor_id": actor,
        "tri_key": tri_str,
        "draft_revision": int(latest.get("draft_revision") or 0),
        "material_version": str(latest.get("material_version") or ""),
        "values": deepcopy(latest.get("values", {})),
        "confirmed_supplements": deepcopy(latest.get("confirmed_supplements", [])),
        "manual_ranges": deepcopy(latest.get("manual_ranges", {})),
        "medication_decision": str(latest.get("medication_decision") or "pending"),
        "none_reason": str(latest.get("none_reason") or ""),
        "history": deepcopy(prior_history),
        "history_count": len(prior_history),
        "updated_at": latest.get("saved_at"),
        "last_changed_fields": [],
        "last_action": str(latest.get("action") or "save"),
    }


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
    tri_str = "|".join(parts)
    from ..clinical_demo_ward.clock import get_demo_state_source_id

    demo_scope = get_demo_state_source_id()
    if demo_scope:
        tri_str = f"{demo_scope}::{tri_str}"
    return actor, tri_str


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
    """线程安全且跨进程安全的草稿会话存储（SQLite 原子条件版本写入，支持纯内存测试模式）。"""

    def __init__(self, db_path: str | Path | None = None):
        self._lock = RLock()
        self._sessions: dict[tuple[str, str], dict[str, Any]] = {}
        raw_path = str(db_path).strip() if db_path is not None else ""
        self._db_path = Path(raw_path) if raw_path and raw_path != ":memory:" else None
        if self._db_path is not None:
            self._init_sqlite()

    def _connect(self) -> sqlite3.Connection:
        assert self._db_path is not None
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def _init_sqlite(self) -> None:
        assert self._db_path is not None
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS discharge_draft_sessions (
                    actor_id TEXT NOT NULL,
                    tri_key TEXT NOT NULL,
                    draft_revision INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (actor_id, tri_key)
                )
                """
            )
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(discharge_draft_sessions)").fetchall()
            }
            if "draft_revision" not in cols:
                conn.execute(
                    "ALTER TABLE discharge_draft_sessions ADD COLUMN draft_revision INTEGER NOT NULL DEFAULT 0"
                )
                rows = conn.execute(
                    "SELECT actor_id, tri_key, payload_json FROM discharge_draft_sessions"
                ).fetchall()
                for actor_id, tri_key, payload_json in rows:
                    try:
                        rev = int(json.loads(payload_json).get("draft_revision") or 0)
                    except Exception:
                        rev = 0
                    conn.execute(
                        "UPDATE discharge_draft_sessions SET draft_revision = ? WHERE actor_id = ? AND tri_key = ?",
                        (rev, actor_id, tri_key),
                    )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        finally:
            conn.close()

    def _read_sqlite(self, conn: sqlite3.Connection, key: tuple[str, str]) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT draft_revision, payload_json FROM discharge_draft_sessions WHERE actor_id = ? AND tri_key = ?",
            key,
        ).fetchone()
        if not row:
            return None
        loaded = json.loads(row[1])
        loaded["draft_revision"] = int(row[0])
        return loaded

    def _build_demo_clock_conflict(
        self,
        *,
        actor: str,
        tri_str: str,
        expected_revision: int,
        existing: dict[str, Any] | None,
    ) -> DraftRevisionConflictError:
        """演示时钟回拨冲突：禁止覆盖未来版本，同时仅暴露当前时点可见数据，绝不回传未来正文或版本信息。"""
        visible = _apply_demo_clock_visibility(actor, tri_str, existing)
        return DraftRevisionConflictError(
            expected_revision=expected_revision,
            current_revision=int(visible.get("draft_revision") or 0),
            changed_fields=[],
            updated_at=visible.get("updated_at"),
            material_version=str(visible.get("material_version") or ""),
            server_values=dict(visible.get("values") or {}),
            message=(
                "当前演示时钟早于该草稿的后续保存时点，已阻止覆盖后续版本且不展示未来内容；"
                "请推进演示时钟或重置演示病区后再操作"
            ),
            code="demo_clock_future_version_conflict",
        )

    def _build_conflict(
        self,
        *,
        expected_revision: int,
        existing: dict[str, Any] | None,
        candidate_values: Mapping[str, str] | None = None,
    ) -> DraftRevisionConflictError:
        current_rev = int(existing["draft_revision"]) if existing else 0
        existing_values = existing.get("values", {}) if existing else {}
        changed = (
            _changed_field_keys(existing_values, candidate_values)
            if candidate_values is not None
            else (existing.get("last_changed_fields", []) if existing else [])
        )
        return DraftRevisionConflictError(
            expected_revision=expected_revision,
            current_revision=current_rev,
            changed_fields=changed or (existing.get("last_changed_fields", []) if existing else []),
            updated_at=existing.get("updated_at") if existing else None,
            material_version=existing.get("material_version", "") if existing else "",
            server_values=existing_values,
        )

    def _build_next_save_record(
        self,
        *,
        actor: str,
        tri_str: str,
        existing: dict[str, Any] | None,
        clean_material_ver: str,
        clean_values: dict[str, str],
        clean_supplements: list[dict[str, Any]],
        clean_manual: dict[str, list[dict[str, Any]]],
        clean_decision: str,
        clean_none_reason: str,
        action: str,
    ) -> dict[str, Any]:
        current_rev = int(existing["draft_revision"]) if existing else 0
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
        return {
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

    def _build_next_undo_record(
        self,
        *,
        actor: str,
        tri_str: str,
        existing: dict[str, Any],
        step_count: int,
    ) -> dict[str, Any]:
        current_rev = int(existing["draft_revision"])
        history = list(existing["history"])
        target = None
        for _ in range(min(step_count, len(history))):
            target = history.pop()
        assert target is not None

        next_rev = current_rev + 1
        now = _now_iso()
        changed_fields = _changed_field_keys(existing.get("values", {}), target.get("values", {}))
        return {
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

    def _write_sqlite_cas(
        self,
        conn: sqlite3.Connection,
        key: tuple[str, str],
        *,
        expected_revision: int,
        record: dict[str, Any],
    ) -> bool:
        payload_json = json.dumps(record, ensure_ascii=False, sort_keys=True)
        updated_at = str(record.get("updated_at") or _now_iso())
        next_rev = int(record["draft_revision"])
        if expected_revision == 0:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO discharge_draft_sessions
                    (actor_id, tri_key, draft_revision, payload_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (key[0], key[1], next_rev, payload_json, updated_at),
            )
            return cur.rowcount == 1
        cur = conn.execute(
            """
            UPDATE discharge_draft_sessions
            SET draft_revision = ?, payload_json = ?, updated_at = ?
            WHERE actor_id = ? AND tri_key = ? AND draft_revision = ?
            """,
            (next_rev, payload_json, updated_at, key[0], key[1], expected_revision),
        )
        return cur.rowcount == 1

    def load_session(self, actor_id: str, tri_key: Any) -> dict[str, Any]:
        actor, tri_str = _validate_scope(actor_id, tri_key)
        with self._lock:
            if self._db_path is not None:
                # 跨进程安全：始终以 SQLite 最新提交行作为唯一真相，禁止读过期进程缓存
                conn = self._connect()
                try:
                    existing = self._read_sqlite(conn, (actor, tri_str))
                finally:
                    conn.close()
                return _apply_demo_clock_visibility(actor, tri_str, existing)
            existing = self._sessions.get((actor, tri_str))
            return _apply_demo_clock_visibility(actor, tri_str, existing)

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
            if self._db_path is not None:
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    existing = self._read_sqlite(conn, (actor, tri_str))
                    if _has_future_demo_version(existing):
                        conn.execute("ROLLBACK")
                        raise self._build_demo_clock_conflict(
                            actor=actor,
                            tri_str=tri_str,
                            expected_revision=exp_rev,
                            existing=existing,
                        )
                    current_rev = int(existing["draft_revision"]) if existing else 0
                    if exp_rev != current_rev:
                        conn.execute("ROLLBACK")
                        raise self._build_conflict(
                            expected_revision=exp_rev,
                            existing=existing,
                            candidate_values=clean_values,
                        )
                    record = self._build_next_save_record(
                        actor=actor,
                        tri_str=tri_str,
                        existing=existing,
                        clean_material_ver=clean_material_ver,
                        clean_values=clean_values,
                        clean_supplements=clean_supplements,
                        clean_manual=clean_manual,
                        clean_decision=clean_decision,
                        clean_none_reason=clean_none_reason,
                        action=action,
                    )
                    ok = self._write_sqlite_cas(
                        conn,
                        (actor, tri_str),
                        expected_revision=exp_rev,
                        record=record,
                    )
                    if not ok:
                        latest = self._read_sqlite(conn, (actor, tri_str))
                        conn.execute("ROLLBACK")
                        raise self._build_conflict(
                            expected_revision=exp_rev,
                            existing=latest,
                            candidate_values=clean_values,
                        )
                    conn.execute("COMMIT")
                    return deepcopy(record)
                except DraftRevisionConflictError:
                    raise
                except Exception:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    raise
                finally:
                    conn.close()

            existing = self._sessions.get((actor, tri_str))
            if _has_future_demo_version(existing):
                raise self._build_demo_clock_conflict(
                    actor=actor,
                    tri_str=tri_str,
                    expected_revision=exp_rev,
                    existing=existing,
                )
            current_rev = int(existing["draft_revision"]) if existing else 0
            if exp_rev != current_rev:
                raise self._build_conflict(
                    expected_revision=exp_rev,
                    existing=existing,
                    candidate_values=clean_values,
                )
            record = self._build_next_save_record(
                actor=actor,
                tri_str=tri_str,
                existing=existing,
                clean_material_ver=clean_material_ver,
                clean_values=clean_values,
                clean_supplements=clean_supplements,
                clean_manual=clean_manual,
                clean_decision=clean_decision,
                clean_none_reason=clean_none_reason,
                action=action,
            )
            self._sessions[(actor, tri_str)] = deepcopy(record)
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
            if self._db_path is not None:
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    existing = self._read_sqlite(conn, (actor, tri_str))
                    if _has_future_demo_version(existing):
                        conn.execute("ROLLBACK")
                        raise self._build_demo_clock_conflict(
                            actor=actor,
                            tri_str=tri_str,
                            expected_revision=exp_rev,
                            existing=existing,
                        )
                    current_rev = int(existing["draft_revision"]) if existing else 0
                    if exp_rev != current_rev:
                        conn.execute("ROLLBACK")
                        raise self._build_conflict(expected_revision=exp_rev, existing=existing)
                    if existing is None or not existing.get("history"):
                        conn.execute("ROLLBACK")
                        raise ValueError("当前没有可撤销的历史版本")
                    record = self._build_next_undo_record(
                        actor=actor,
                        tri_str=tri_str,
                        existing=existing,
                        step_count=step_count,
                    )
                    ok = self._write_sqlite_cas(
                        conn,
                        (actor, tri_str),
                        expected_revision=exp_rev,
                        record=record,
                    )
                    if not ok:
                        latest = self._read_sqlite(conn, (actor, tri_str))
                        conn.execute("ROLLBACK")
                        raise self._build_conflict(expected_revision=exp_rev, existing=latest)
                    conn.execute("COMMIT")
                    return deepcopy(record)
                except (DraftRevisionConflictError, ValueError):
                    raise
                except Exception:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    raise
                finally:
                    conn.close()

            existing = self._sessions.get((actor, tri_str))
            if _has_future_demo_version(existing):
                raise self._build_demo_clock_conflict(
                    actor=actor,
                    tri_str=tri_str,
                    expected_revision=exp_rev,
                    existing=existing,
                )
            current_rev = int(existing["draft_revision"]) if existing else 0
            if exp_rev != current_rev:
                raise self._build_conflict(expected_revision=exp_rev, existing=existing)
            if existing is None or not existing.get("history"):
                raise ValueError("当前没有可撤销的历史版本")
            record = self._build_next_undo_record(
                actor=actor,
                tri_str=tri_str,
                existing=existing,
                step_count=step_count,
            )
            self._sessions[(actor, tri_str)] = deepcopy(record)
            return deepcopy(record)

    def confirm_review_snapshot(
        self,
        actor_id: str,
        tri_key: Any,
        *,
        expected_revision: int,
        expected_values: Mapping[str, str],
        check_id: str,
    ) -> dict[str, Any]:
        """P0-2：在审核最终批准输出点执行短事务原子条件版本确认（不跨模型调用持锁）。

        - 若服务端存在已暂存草稿（draft_revision > 0），必须在 BEGIN IMMEDIATE 短事务内原子核对：
          1) expected_revision == current_revision；
          2) 审核正文 expected_values 与服务端最新保存正文逐字段一致；
          3) 条件 UPDATE ... WHERE draft_revision = ? 写入审核记录并验证 rowcount == 1。
        - 任意并发修改导致版本或内容不一致时，立即回滚并抛 DraftRevisionConflictError（409）。
        """
        actor, tri_str = _validate_scope(actor_id, tri_key)
        exp_rev = int(expected_revision)
        clean_expected = {str(k): str(v or "") for k, v in (expected_values or {}).items()}
        now = _now_iso()

        def _values_match(existing_record: Mapping[str, Any]) -> bool:
            stored = existing_record.get("values") or {}
            keys = set(stored.keys()) | set(clean_expected.keys())
            return all(str(stored.get(k) or "") == str(clean_expected.get(k) or "") for k in keys)

        with self._lock:
            if self._db_path is not None:
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    existing = self._read_sqlite(conn, (actor, tri_str))
                    if _has_future_demo_version(existing):
                        conn.execute("ROLLBACK")
                        raise self._build_demo_clock_conflict(
                            actor=actor,
                            tri_str=tri_str,
                            expected_revision=exp_rev,
                            existing=existing,
                        )
                    current_rev = int(existing["draft_revision"]) if existing else 0
                    if existing is None or current_rev <= 0:
                        if exp_rev != 0:
                            conn.execute("ROLLBACK")
                            raise self._build_conflict(
                                expected_revision=exp_rev,
                                existing=existing,
                                candidate_values=clean_expected,
                            )
                        conn.execute("COMMIT")
                        return {"confirmed": True, "draft_revision": 0, "reviewed_at": now}

                    if exp_rev != current_rev or not _values_match(existing):
                        conn.execute("ROLLBACK")
                        raise self._build_conflict(
                            expected_revision=exp_rev,
                            existing=existing,
                            candidate_values=clean_expected,
                        )

                    updated_record = deepcopy(existing)
                    updated_record["last_reviewed_check_id"] = str(check_id or "")
                    updated_record["last_reviewed_at"] = now
                    cur = conn.execute(
                        """
                        UPDATE discharge_draft_sessions
                        SET payload_json = ?, updated_at = ?
                        WHERE actor_id = ? AND tri_key = ? AND draft_revision = ?
                        """,
                        (
                            json.dumps(updated_record, ensure_ascii=False, sort_keys=True),
                            now,
                            actor,
                            tri_str,
                            exp_rev,
                        ),
                    )
                    if cur.rowcount != 1:
                        latest = self._read_sqlite(conn, (actor, tri_str))
                        conn.execute("ROLLBACK")
                        raise self._build_conflict(
                            expected_revision=exp_rev,
                            existing=latest,
                            candidate_values=clean_expected,
                        )
                    conn.execute("COMMIT")
                    return {
                        "confirmed": True,
                        "draft_revision": current_rev,
                        "reviewed_at": now,
                    }
                except DraftRevisionConflictError:
                    raise
                except Exception:
                    try:
                        conn.execute("ROLLBACK")
                    except Exception:
                        pass
                    raise
                finally:
                    conn.close()

            existing = self._sessions.get((actor, tri_str))
            if _has_future_demo_version(existing):
                raise self._build_demo_clock_conflict(
                    actor=actor,
                    tri_str=tri_str,
                    expected_revision=exp_rev,
                    existing=existing,
                )
            current_rev = int(existing["draft_revision"]) if existing else 0
            if existing is None or current_rev <= 0:
                if exp_rev != 0:
                    raise self._build_conflict(
                        expected_revision=exp_rev,
                        existing=existing,
                        candidate_values=clean_expected,
                    )
                return {"confirmed": True, "draft_revision": 0, "reviewed_at": now}
            if exp_rev != current_rev or not _values_match(existing):
                raise self._build_conflict(
                    expected_revision=exp_rev,
                    existing=existing,
                    candidate_values=clean_expected,
                )
            existing["last_reviewed_check_id"] = str(check_id or "")
            existing["last_reviewed_at"] = now
            return {"confirmed": True, "draft_revision": current_rev, "reviewed_at": now}

    def clear_scoped(self, actor_id: str, *, source_scope: str) -> int:
        clean_actor = str(actor_id or "").strip()
        clean_scope = str(source_scope or "").strip().lower()
        if not clean_actor or not clean_scope.startswith("demo:"):
            raise ValueError("cannot_clear_non_demo_discharge_scope")
        prefix = f"{clean_scope}::"
        removed = 0
        with self._lock:
            to_del = [
                k for k in self._sessions.keys()
                if k[0] == clean_actor and k[1].startswith(prefix)
            ]
            for k in to_del:
                self._sessions.pop(k, None)
                removed += 1
            if self._db_path is not None and self._db_path.exists():
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    cur = conn.execute(
                        "DELETE FROM discharge_draft_sessions WHERE actor_id = ? AND substr(tri_key, 1, ?) = ?",
                        (clean_actor, len(prefix), prefix),
                    )
                    removed = max(removed, int(cur.rowcount or 0))
                    conn.execute("COMMIT")
                finally:
                    conn.close()
        return removed

    def clear(self) -> None:
        with self._lock:
            self._sessions.clear()
            if self._db_path is not None and self._db_path.exists():
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute("DELETE FROM discharge_draft_sessions")
                    conn.execute("COMMIT")
                finally:
                    conn.close()


def _resolve_default_db_path() -> str | None:
    configured = os.getenv("MEDQC_DISCHARGE_DRAFT_STORE_PATH", "").strip()
    if configured:
        return None if configured == ":memory:" else configured
    # 默认落盘到运行期系统临时/数据目录（严禁写入 git 仓库），保障服务重启后草稿持久保留与跨进程一致性
    return str(Path(tempfile.gettempdir()) / "medqc_runtime" / "discharge_draft_sessions.sqlite3")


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


def confirm_review_snapshot(
    actor_id: str,
    tri_key: Any,
    *,
    expected_revision: int,
    expected_values: Mapping[str, str],
    check_id: str,
) -> dict[str, Any]:
    return _DEFAULT_STORE.confirm_review_snapshot(
        actor_id,
        tri_key,
        expected_revision=expected_revision,
        expected_values=expected_values,
        check_id=check_id,
    )


def clear_scoped_sessions(actor_id: str, *, source_scope: str) -> int:
    return _DEFAULT_STORE.clear_scoped(actor_id, source_scope=source_scope)


def clear_sessions() -> None:
    _DEFAULT_STORE.clear()
