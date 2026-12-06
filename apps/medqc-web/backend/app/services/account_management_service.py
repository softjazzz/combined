"""持久账号管理；固定账号 owner，不依赖演示身份或内存回退。"""

import json
import logging
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import MetaData, func, or_, select, text
from sqlalchemy.exc import IntegrityError

from ..core.security import get_password_hash
from ..database.connection import SessionLocal
from ..database.models.v36_reports import SysUser
from ..database.models.account_registration import registration_is_approved
from .defect_rectification_service import RectificationError, _persistent_roles, _effective_persistent_roles
from .sys_governance import bump_user_token_version_in_session
from .user_scope_owner import resolve_user_owner_schema

logger = logging.getLogger(__name__)
ROLES = {"admin", "qc_manager", "qc_staff", "dept_qc", "dept_director", "coder", "doctor"}


def _iso(value):
    return value.replace(tzinfo=timezone.utc).isoformat() if value else None


def _view(row):
    return {
        key: row[key]
        for key in (
            "id",
            "username",
            "email",
            "display_name",
            "institute_id",
            "department",
            "is_active",
        )
    } | {
        "roles": sorted(_persistent_roles(row["role"], row["roles_json"])),
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
        "last_login_at": _iso(row["last_login_at"]),
    }


class AccountManagementService:
    def __init__(self, session_factory=None):
        self.sessions = session_factory or SessionLocal

    def _table(self, session):
        owner = resolve_user_owner_schema(session)
        return SysUser.__table__.to_metadata(MetaData(), schema=owner)

    def _admin(self, session, table, actor_id, *, for_update=True):
        statement = select(table).where(table.c.id == actor_id)
        if for_update:
            statement = statement.with_for_update()
        row = (
            session.execute(
                statement
            )
            .mappings()
            .one_or_none()
        )
        if (
            row is None
            or not row["is_active"]
            or "admin" not in _effective_persistent_roles(row["role"], row["roles_json"])
            or not registration_is_approved(session, table, actor_id)
        ):
            raise RectificationError("仅持久系统管理员可以管理账号", 403)
        return row

    def _write_lock(self, session):
        # 串行维护账号，避免大小写冲突及多个管理员相互停用的竞态。
        if session.get_bind().dialect.name == "postgresql":
            session.execute(text("SELECT pg_advisory_xact_lock(10252501)"))

    def _scope(self, actor, institute_id):
        if self._scoped_institute(actor) and actor["institute_id"] != institute_id:
            raise RectificationError("仅可管理本机构账号", 403)

    def _scoped_institute(self, actor):
        if _persistent_roles(actor["role"], actor["roles_json"]) & {"sync_admin", "super_admin"}:
            return None
        return actor["institute_id"]

    def list(
        self, actor_id, *, keyword="", role=None, active=None, page=1, page_size=20
    ):
        if (
            not 1 <= page <= 10000
            or not 1 <= page_size <= 100
            or role not in (None, *ROLES)
        ):
            raise RectificationError("账号筛选无效")
        with self.sessions() as session, session.begin():
            table = self._table(session)
            actor = self._admin(session, table, actor_id, for_update=False)
            statement = select(table)
            if self._scoped_institute(actor):
                statement = statement.where(
                    table.c.institute_id == actor["institute_id"]
                )
            if keyword.strip():
                pattern = f"%{keyword.strip().lower().replace('/', '//').replace('%', '/%').replace('_', '/_')}%"
                statement = statement.where(
                    or_(
                        *(
                            func.lower(column).like(pattern, escape="/")
                            for column in (
                                table.c.username,
                                table.c.email,
                                table.c.display_name,
                                table.c.department,
                            )
                        )
                    )
                )
            if active is not None:
                statement = statement.where(table.c.is_active == active)
            # 角色 JSON 由同一解析器校验，不以包含字符串判断授权；不读取口令哈希。
            if role:
                candidates = session.execute(
                    statement.with_only_columns(
                        table.c.id, table.c.role, table.c.roles_json
                    )
                ).mappings()
                ids = [
                    row["id"]
                    for row in candidates
                    if role in _persistent_roles(row["role"], row["roles_json"])
                ]
                statement = statement.where(table.c.id.in_(ids))
            total = session.scalar(
                select(func.count()).select_from(statement.subquery())
            )
            start = (page - 1) * page_size
            columns = [column for column in table.c if column.name != "password_hash"]
            rows = session.execute(
                statement.with_only_columns(*columns)
                .order_by(table.c.created_at.desc(), table.c.id)
                .offset(start)
                .limit(page_size)
            ).mappings()
            return {
                "items": [_view(row) for row in rows],
                "total": total,
                "page": page,
                "page_size": page_size,
                "actor_id": actor_id,
                "managed_institute_id": self._scoped_institute(actor),
            }

    def create(self, actor_id, data):
        try:
            with self.sessions() as session, session.begin():
                self._write_lock(session)
                table = self._table(session)
                actor = self._admin(session, table, actor_id)
                self._scope(actor, data["institute_id"])
                username, email = (
                    data["username"].strip(),
                    data["email"].strip().lower(),
                )
                duplicate = session.scalar(
                    select(table.c.id)
                    .where(
                        or_(
                            func.lower(table.c.username) == username.lower(),
                            func.lower(table.c.email) == email,
                            func.lower(table.c.username) == email,
                            func.lower(table.c.email) == username.lower(),
                            table.c.phone == username,
                        )
                    )
                    .limit(1)
                )
                if duplicate:
                    raise RectificationError("用户名或邮箱已被使用", 409)
                roles = sorted(set(data["roles"]))
                if not roles or set(roles) - ROLES:
                    raise RectificationError("账号角色无效")
                now = datetime.now(timezone.utc).replace(tzinfo=None)
                user_id = str(uuid4())
                session.execute(
                    table.insert().values(
                        id=user_id,
                        username=username,
                        email=email,
                        display_name=data["display_name"],
                        institute_id=data["institute_id"],
                        department=data["department"],
                        role=roles[0],
                        roles_json=json.dumps(roles),
                        is_active=True,
                        password_hash=get_password_hash(data["password"]),
                        created_at=now,
                        updated_at=now,
                    )
                )
                row = (
                    session.execute(select(table).where(table.c.id == user_id))
                    .mappings()
                    .one()
                )
                result = _view(row)
            logger.info("account.create actor_id=%s target_id=%s", actor_id, user_id)
            return result
        except IntegrityError as exc:
            raise RectificationError("账号标识冲突，请刷新核对", 409) from exc

    def update(self, actor_id, user_id, data):
        with self.sessions() as session, session.begin():
            self._write_lock(session)
            table = self._table(session)
            actor = self._admin(session, table, actor_id)
            row = (
                session.execute(
                    select(table).where(table.c.id == user_id).with_for_update()
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise RectificationError("账号不存在", 404)
            if not registration_is_approved(session, table, user_id):
                raise RectificationError("待审或驳回账号必须通过注册审批开通，不能直接启用", 409)
            self._scope(actor, row["institute_id"])
            old_roles = _persistent_roles(row["role"], row["roles_json"])
            if old_roles - ROLES:
                raise RectificationError("专用角色由原权限系统维护，不在此覆盖", 409)
            roles = sorted(set(data["roles"]))
            if not roles or set(roles) - ROLES:
                raise RectificationError("账号角色无效")
            old_inst = (row["institute_id"] or "").strip() or None
            new_inst = (data.get("institute_id") or "").strip() or None
            is_unbound_global_admin = old_inst is None and "admin" in old_roles
            if new_inst is None and not (is_unbound_global_admin and "admin" in roles):
                raise RectificationError("机构 ID 不能为空", 422)
            self._scope(actor, new_inst)
            expected = data["expected_updated_at"]
            if expected is not None and expected.tzinfo is not None:
                expected = expected.astimezone(timezone.utc).replace(tzinfo=None)
            if expected != row["updated_at"]:
                raise RectificationError("账号已被修改，请刷新后再操作", 409)
            if user_id == actor_id and (
                not data["is_active"]
                or set(roles) != old_roles
                or new_inst != old_inst
                or data["department"] != row["department"]
            ):
                raise RectificationError("不能变更自身授权范围、角色或停用自身", 409)
            was_active_admin = bool(row["is_active"]) and (
                "admin" in _effective_persistent_roles(row["role"], row["roles_json"])
            )
            remains_active_admin_in_same_institute = (
                bool(data["is_active"])
                and ("admin" in roles)
                and (new_inst == old_inst)
            )
            if was_active_admin and not remains_active_admin_in_same_institute:
                inst_filter = (
                    table.c.institute_id == old_inst
                    if old_inst
                    else or_(table.c.institute_id.is_(None), table.c.institute_id == "")
                )
                other_candidates = session.execute(
                    select(table.c.id, table.c.role, table.c.roles_json).where(
                        table.c.id != user_id,
                        table.c.is_active == True,  # noqa: E712
                        inst_filter,
                    )
                ).mappings()
                has_other_active_admin = any(
                    "admin" in _effective_persistent_roles(cand["role"], cand["roles_json"])
                    and registration_is_approved(session, table, cand["id"])
                    for cand in other_candidates
                )
                if not has_other_active_admin:
                    raise RectificationError("禁止停用、降权或迁出本机构最后一个活跃管理员", 409)
            session.execute(
                table.update()
                .where(table.c.id == user_id)
                .values(
                    display_name=data["display_name"],
                    institute_id=new_inst,
                    department=data["department"],
                    role=roles[0],
                    roles_json=json.dumps(roles),
                    is_active=data["is_active"],
                    updated_at=datetime.now(timezone.utc).replace(tzinfo=None),
                )
            )
            security_scope_changed = (
                bool(data["is_active"]) != bool(row["is_active"])
                or set(roles) != old_roles
                or new_inst != old_inst
                or str(data["department"] or "").strip() != str(row["department"] or "").strip()
            )
            if security_scope_changed:
                bump_user_token_version_in_session(session, table.schema, user_id)
            result = _view(
                session.execute(select(table).where(table.c.id == user_id))
                .mappings()
                .one()
            )
        logger.info(
            "account.update actor_id=%s target_id=%s active=%s roles=%s",
            actor_id,
            user_id,
            data["is_active"],
            roles,
        )
        return result

    def reset_password(self, actor_id, user_id, password, *, expected_updated_at=None):
        if (
            not isinstance(password, str)
            or len(password) < 12
            or len(password.encode("utf-8")) > 72
        ):
            raise RectificationError("口令至少12个字符，UTF-8长度不得超过72字节", 422)
        with self.sessions() as session, session.begin():
            self._write_lock(session)
            table = self._table(session)
            actor = self._admin(session, table, actor_id)
            row = (
                session.execute(
                    select(table).where(table.c.id == user_id).with_for_update()
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                raise RectificationError("账号不存在", 404)
            if not registration_is_approved(session, table, user_id):
                raise RectificationError("待审或驳回账号必须通过注册审批开通，不能重置密码", 409)
            self._scope(actor, row["institute_id"])
            if _persistent_roles(row["role"], row["roles_json"]) - ROLES:
                raise RectificationError("专用角色由原权限系统维护，不在此重置密码", 409)
            if user_id == actor_id:
                raise RectificationError("不能在此重置自身密码，请前往个人设置修改密码", 409)
            if expected_updated_at is not None:
                expected = expected_updated_at
                if expected.tzinfo is not None:
                    expected = expected.astimezone(timezone.utc).replace(tzinfo=None)
                if expected != row["updated_at"]:
                    raise RectificationError("账号已被修改，请刷新后再操作", 409)
            session.execute(
                table.update()
                .where(table.c.id == user_id)
                .values(
                    password_hash=get_password_hash(password),
                    updated_at=datetime.now(timezone.utc).replace(tzinfo=None),
                )
            )
            bump_user_token_version_in_session(session, table.schema, user_id)
            result = _view(
                session.execute(select(table).where(table.c.id == user_id))
                .mappings()
                .one()
            )
        logger.info(
            "account.reset_password actor_id=%s target_id=%s",
            actor_id,
            user_id,
        )
        return result
