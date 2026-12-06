"""Idempotent dictionary synchronization for sys.sys_roles, sys.sys_departments, and evaluation item departments.

Usage:
  python scripts/sync_sys_dictionaries.py --dry-run
  python scripts/sync_sys_dictionaries.py --apply
"""

from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
import sys
import uuid

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import text

from app.database.connection import engine
from app.services.sys_governance import (
    BUILTIN_SYS_ROLES,
    canonical_department_code,
    normalize_department_name,
)

_TEST_DEPT_PREFIXES = ("测试", "原始部门", "新部门", "部门1")


def _is_test_department(name: str) -> bool:
    return any(name.startswith(prefix) for prefix in _TEST_DEPT_PREFIXES)


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed sys_roles/sys_departments and unify drifted department names.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Inspect planned dictionary & department updates.")
    mode.add_argument("--apply", action="store_true", help="Apply dictionary seeds and width normalization.")
    args = parser.parse_args()

    if engine is None:
        raise RuntimeError("DATABASE_URL is not configured")

    now = datetime.utcnow()
    with engine.begin() as conn:
        existing_roles = {
            str(r[0])
            for r in conn.execute(text("SELECT role_code FROM sys.sys_roles")).all()
        }
        roles_to_insert = [r for r in BUILTIN_SYS_ROLES if r["role_code"] not in existing_roles]

        # Collect observed clinical departments across admission_record & qc_evaluation_items
        observed_raw: set[str] = set()
        for q in (
            "SELECT DISTINCT department FROM qc.qc_evaluation_items WHERE department IS NOT NULL AND TRIM(department) <> ''",
            "SELECT DISTINCT dept_name FROM cdm.admission_record WHERE dept_name IS NOT NULL AND TRIM(dept_name) <> ''",
            "SELECT DISTINCT department FROM sys.sys_users WHERE department IS NOT NULL AND TRIM(department) <> ''",
        ):
            try:
                with conn.begin_nested():
                    for row in conn.execute(text(q)).all():
                        if row[0]:
                            observed_raw.add(str(row[0]))
            except Exception:
                pass

        canonical_names = sorted(
            {
                normalize_department_name(raw)
                for raw in observed_raw
                if normalize_department_name(raw) and not _is_test_department(normalize_department_name(raw))
            }
        )

        existing_dept_names = {
            normalize_department_name(r[0])
            for r in conn.execute(text("SELECT name FROM sys.sys_departments")).all()
        }
        existing_dept_codes = {
            str(r[0])
            for r in conn.execute(text("SELECT code FROM sys.sys_departments")).all()
        }
        depts_to_insert = [
            name
            for name in canonical_names
            if name not in existing_dept_names and canonical_department_code(name) not in existing_dept_codes
        ]

        # Detect width/alias drift in qc.qc_evaluation_items
        eval_depts = [
            (str(r[0]), int(r[1]))
            for r in conn.execute(
                text(
                    "SELECT department, COUNT(*) FROM qc.qc_evaluation_items "
                    "WHERE department IS NOT NULL AND department <> '' GROUP BY department"
                )
            ).all()
        ]
        drift_updates = []
        for raw_name, cnt in eval_depts:
            canon = normalize_department_name(raw_name)
            if canon and canon != raw_name:
                drift_updates.append((raw_name, canon, cnt))

        print(
            f"[{'dry-run' if args.dry_run else 'apply'}] "
            f"roles_existing={len(existing_roles)} roles_to_seed={len(roles_to_insert)} | "
            f"depts_existing={len(existing_dept_names)} depts_to_seed={len(depts_to_insert)} | "
            f"eval_items_dept_drift_groups={len(drift_updates)} "
            f"eval_items_dept_drift_rows={sum(c for _, _, c in drift_updates)}"
        )
        for raw_name, canon, cnt in drift_updates:
            print(f"  drift: {raw_name!r} -> {canon!r} ({cnt} rows)")

        if args.apply:
            for r in roles_to_insert:
                conn.execute(
                    text(
                        "INSERT INTO sys.sys_roles "
                        "(id, role_code, role_name, description, is_builtin, is_active, created_at, updated_at) "
                        "VALUES (:id, :role_code, :role_name, :description, :is_builtin, TRUE, :now, :now) "
                        "ON CONFLICT (role_code) DO NOTHING"
                    ),
                    {
                        "id": str(uuid.uuid4()),
                        "role_code": r["role_code"],
                        "role_name": r["role_name"],
                        "description": r["description"],
                        "is_builtin": bool(r["is_builtin"]),
                        "now": now,
                    },
                )

            for idx, name in enumerate(depts_to_insert, start=1):
                code = canonical_department_code(name)
                conn.execute(
                    text(
                        "INSERT INTO sys.sys_departments "
                        "(id, code, name, category, is_active, sort_order, created_at, updated_at) "
                        "VALUES (:id, :code, :name, :category, TRUE, :sort_order, :now, :now) "
                        "ON CONFLICT (code) DO NOTHING"
                    ),
                    {
                        "id": str(uuid.uuid4()),
                        "code": code,
                        "name": name[:100],
                        "category": "clinical",
                        "sort_order": idx,
                        "now": now,
                    },
                )

            for raw_name, canon, _ in drift_updates:
                conn.execute(
                    text(
                        "UPDATE qc.qc_evaluation_items SET department = :canon "
                        "WHERE department = :raw_name"
                    ),
                    {"canon": canon, "raw_name": raw_name},
                )

            total_roles = conn.execute(text("SELECT COUNT(*) FROM sys.sys_roles")).scalar()
            total_depts = conn.execute(text("SELECT COUNT(*) FROM sys.sys_departments")).scalar()
            print(f"[done] sys_roles={total_roles} sys_departments={total_depts}")
        else:
            conn.rollback()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
