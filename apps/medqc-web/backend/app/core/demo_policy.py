"""全系统演示账号统一业务权限与生产保护策略（单一可信源）。

原则：
1. 演示身份只以服务端可信主体 `is_demo_account` 为准，绝不信任前端或请求体伪造的角色/标记。
2. 绝不将演示账号提升为 `super_admin` / `developer`，不向普通 `doctor` / `dept_director` / `dept_qc` / `qc_staff` 扩大权限。
3. 业务体验权限（全业务操作、病历全景、AI 出院记录隔离草稿、AI 查房要点、受控 MDT、自定义质控隔离草稿/试跑、报告导出、同步/系统只读查看）与“超管/正式质控全量七状态工程态结果可见性”以及“生产破坏性操作保护”（改密、账号写操作、授权激活、正式规则发布/覆盖、生产同步写入/触发、生产系统配置写入、内部排障抓包）严格分离。
   功能演示账号完整保留业务体验操作权，但不向客户暴露“数据不足、未完成、暂停占位、质控部分完成、不适用、技术异常”等工程态/内部诊断。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Optional

from fastapi import Depends, HTTPException

from .roles import effective_roles, is_demo_account_email

PRIVILEGED_DEMO_EXEMPT_ROLES = frozenset({"sync_admin", "super_admin", "developer"})
DEMO_FULL_BUSINESS_ROLES = frozenset({"admin", "qc_manager"})
NON_DEMO_FULL_RESULT_ROLES = frozenset(
    {"admin", "qc_manager", "qc_staff", "sync_admin", "super_admin", "developer"}
)


def extract_normalized_roles(current_user: Optional[Mapping[str, Any]]) -> set[str]:
    if not isinstance(current_user, Mapping):
        return set()
    raw_roles = current_user.get("roles")
    roles: set[str] = set()
    if isinstance(raw_roles, (list, tuple, set, frozenset)):
        roles.update(effective_roles([str(r) for r in raw_roles if r]))
    elif isinstance(raw_roles, str) and raw_roles.strip():
        roles.update(effective_roles([raw_roles.strip()]))
    single = str(current_user.get("role") or "").strip()
    if single:
        roles.update(effective_roles([single]))
    return {r.strip().lower() for r in roles if isinstance(r, str) and r.strip()}


def is_demo_principal(current_user: Optional[Mapping[str, Any]]) -> bool:
    """仅以服务端主体 `is_demo_account` 布尔值或内置演示邮箱判定。"""
    if not isinstance(current_user, Mapping):
        return False
    explicit = current_user.get("is_demo_account")
    if isinstance(explicit, bool):
        return explicit
    return is_demo_account_email(current_user.get("email"))


def is_demo_production_mutation_blocked(current_user: Optional[Mapping[str, Any]]) -> bool:
    """演示账号（不含 sync_admin/super_admin/developer）禁止修改生产配置、密码、用户、授权与正式规则。"""
    if not is_demo_principal(current_user):
        return False
    return not bool(extract_normalized_roles(current_user).intersection(PRIVILEGED_DEMO_EXEMPT_ROLES))


def is_demo_business_full_access(current_user: Optional[Mapping[str, Any]]) -> bool:
    """经后端可信身份确认的功能演示账号（如 admin@medqc.com / qc@medqc.com）：
    允许在授权机构范围内完整体验全部非破坏性业务功能，且绝不提升为 super_admin/developer；
    质控结果工程态可见性由 `can_view_full_qc_results` 独立控制。
    """
    if not is_demo_principal(current_user):
        return False
    roles = extract_normalized_roles(current_user)
    if roles.intersection(PRIVILEGED_DEMO_EXEMPT_ROLES):
        return False
    return bool(roles.intersection(DEMO_FULL_BUSINESS_ROLES))


def can_view_full_qc_results(current_user: Optional[Mapping[str, Any]]) -> bool:
    """是否允许查看全部七状态（S01-S07）、数据不足、未完成、暂停占位与技术异常等工程态质控结果。
    - 超级管理员/开发运维（super_admin/sync_admin/developer）与非演示正式管理/质控员可查看全量；
    - 非超管功能演示账号（is_demo_account=True）仅展示客户面向已确认医疗结论，不暴露工程态诊断；
    - 纯医生仍仅看已确认问题（S02），不扩大普通医生权限。
    """
    if not isinstance(current_user, Mapping):
        return False
    roles = extract_normalized_roles(current_user)
    if roles.intersection(PRIVILEGED_DEMO_EXEMPT_ROLES):
        return True
    if is_demo_principal(current_user):
        return False
    return bool(roles.intersection(NON_DEMO_FULL_RESULT_ROLES))


def can_use_clinical_demo_ward(current_user: Optional[Mapping[str, Any]]) -> bool:
    """是否具备临床演示病区体验权限（fail-closed，默认仅向明确授权的演示/管理账号开放）。

    - 允许：具备业务体验权的功能演示账号（`is_demo_business_full_access`）、超管/同步运维/开发
      （`super_admin`/`sync_admin`/`developer`），或服务端可信主体显式标记 `can_use_clinical_demo_ward=True`；
    - 拒绝：普通 `doctor` / `dept_director` / `dept_qc` / `qc_staff` / `coder` / `reviewer` 等未获演示授权账号。
    """
    if not isinstance(current_user, Mapping):
        return False
    if current_user.get("can_use_clinical_demo_ward") is True:
        return True
    roles = extract_normalized_roles(current_user)
    if roles.intersection(PRIVILEGED_DEMO_EXEMPT_ROLES):
        return True
    if is_demo_business_full_access(current_user):
        return True
    return False


def reject_demo_production_mutation(
    current_user: Optional[Mapping[str, Any]],
    detail: str = "演示账号禁止执行生产配置写入或破坏性管理操作",
) -> None:
    if is_demo_production_mutation_blocked(current_user):
        raise HTTPException(status_code=403, detail=detail)


def require_non_demo_mutation(
    detail: str = "演示账号禁止执行生产配置写入或破坏性管理操作",
):
    from .security import get_current_user

    def _guard(current_user: dict = Depends(get_current_user)) -> dict:
        reject_demo_production_mutation(current_user, detail)
        return current_user

    return _guard


def build_demo_capabilities(current_user: Optional[Mapping[str, Any]]) -> dict[str, bool]:
    """服务端生成的只读能力视图，供前端对齐展示边界（最终授权始终由后端接口裁决）。"""
    from ..services.mdt_material import access as mdt_access

    roles = extract_normalized_roles(current_user)
    is_demo = is_demo_principal(current_user)
    full_demo = is_demo_business_full_access(current_user)
    privileged = bool(roles.intersection(PRIVILEGED_DEMO_EXEMPT_ROLES))
    mutations_blocked = is_demo_production_mutation_blocked(current_user)
    can_view_all = can_view_full_qc_results(current_user)
    can_export = privileged or full_demo or (
        not is_demo and bool(roles.intersection({"admin", "qc_manager", "sync_admin", "super_admin"}))
    )
    can_clinical_ai = full_demo or bool(roles.intersection({"doctor", "dept_director"}))
    can_custom_qc = privileged or full_demo or (
        not is_demo and bool(roles.intersection({"admin", "qc_manager", "qc_staff"}))
    )
    can_sync_readonly = privileged or full_demo or (
        not is_demo and bool(roles.intersection({"admin", "qc_manager", "sync_admin", "super_admin"}))
    )
    return {
        "is_demo_account": is_demo,
        "full_business_access": full_demo,
        "can_view_all_qc_results": can_view_all,
        "can_export_qc_results": can_export,
        "can_use_clinical_ai": can_clinical_ai,
        "can_use_custom_qc_demo": can_custom_qc,
        "can_view_sync_and_system_readonly": can_sync_readonly,
        "production_mutations_blocked": mutations_blocked,
        "mdt_prepare_enabled": mdt_access.enabled(),
        "can_use_clinical_demo_ward": can_use_clinical_demo_ward(current_user),
    }
