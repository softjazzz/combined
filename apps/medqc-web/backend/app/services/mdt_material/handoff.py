"""单份材料交接。院方只读配置只能在现有临床病例范围内授权，拟请科室不产生权限。"""

import json
import os
from pathlib import Path
from uuid import UUID

from .access import _unique_sites

_FIELDS = {"institute_id", "department", "actor_id", "material_id", "permission"}


def attending(institute, actor):
    # 账号表无职称。医院未核定的账号不能从姓名、病案签名或请求里的角色推断职称。
    try:
        mapping = json.loads(os.getenv("MEDQC_MDT_ATTENDING_IDS", "{}"), object_pairs_hook=_unique_sites)
    except (ValueError, RecursionError):
        return False
    ids = mapping.get(institute) if isinstance(mapping, dict) else None
    return isinstance(ids, list) and all(isinstance(i, str) for i in ids) and actor in ids


def grants(scope, actor: str) -> dict[str, str]:
    """view 只可看审核后的正文。review 须另有主治资格，才可看草稿、取证和签署。"""
    try:
        config = os.getenv("MEDQC_MDT_MATERIAL_GRANTS", "[]")
        if config.startswith("@"):
            path = Path(config[1:])
            if not path.is_absolute():
                return {}
            config = path.read_text(encoding="utf-8")
        rows = json.loads(config, object_pairs_hook=_unique_sites)
        if not isinstance(rows, list) or not scope:
            return {}
        seen = set()
        allowed = {}
        for row in rows:
            if not isinstance(row, dict) or set(row) != _FIELDS:
                return {}
            if any(not isinstance(v, str) or not v or v.strip() != v or "*" in v for v in row.values()):
                return {}
            material = row["material_id"]
            permission = row["permission"]
            key = (row["institute_id"], row["actor_id"], material)
            if key in seen or str(UUID(material)) != material or permission not in ("view", "review"):
                return {}
            seen.add(key)
            if (
                row["institute_id"] == scope.institute_id
                and row["department"] == scope.department
                and row["actor_id"] == actor
                and (permission == "view" or attending(scope.institute_id, actor))
            ):
                allowed[material] = permission
        return allowed
    except (OSError, ValueError, RecursionError):
        return {}
