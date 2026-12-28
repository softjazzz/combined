"""历史病历演示模式独立数据源加载器（严格失败闭合，严禁回退读取生产 CDM 或 legacy_pg）。

支持两种经授权且脱敏的历史演示数据包形态（均遵循 clinical_demo_pack_v1 合同）：
1. 便携 SQLite 数据包目录（环境变量 `DEMO_HISTORICAL_PACK_PATH`，内含 `manifest.json` + `demo_cdm.sqlite`）；
2. 独立只读 PostgreSQL 历史演示库（`DEMO_HISTORICAL_CDM_DATABASE_URL` + `DEMO_HISTORICAL_CDM_PGPASSFILE`
   + `DEMO_HISTORICAL_CDM_SCHEMA` + `DEMO_HISTORICAL_MANIFEST_PATH`）。

任何配置缺失、清单不合法、未声明脱敏、或连接/读取失败，一律抛出 `DemoHistoricalSourceUnavailableError`（HTTP 503），
绝不自动回退到正式生产数据源。
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import sqlite3
from typing import Any

from sqlalchemy import create_engine, inspect as sa_inspect, text
from sqlalchemy.engine import make_url

from .pack_contract import DemoPackManifest, DemoWardDefinition, validate_demo_pack_manifest

_CDM_ALLOWED_TABLES = frozenset(
    {
        "inpat_registration",
        "patient_information",
        "diagnosis",
        "admission_record",
        "admission_record_diagnosis",
        "first_course_record",
        "first_course_record_diagnosis",
        "daily_course_record",
        "senior_course_record",
        "consultation_record",
        "nursing_record",
        "crisis_value_record",
        "rescue_record",
        "labtest_master",
        "labtest_item_report",
        "exam_master",
        "exam_item_report",
        "pathology_exam_master",
        "pathology_exam_report",
        "presurg_summary",
        "presurg_discussion",
        "surgery_record",
        "anesthesia_record",
        "postsurg_firstcourse_record",
        "postane_surveil_record",
        "handover_record",
        "handoff_record",
        "transfer_in_record",
        "transfer_out_record",
        "inpat_drug_order",
        "inpat_nondrug_order",
        "inpat_bill_item",
        "discharge_record",
        "discharge_record_diagnosis",
        "mr",
        "mr_diagnosis",
        "mr_surgery",
        "death_record",
        "death_discussion",
    }
)


class DemoHistoricalSourceUnavailableError(RuntimeError):
    """历史病历演示数据源不可用（路由层映射 HTTP 503，严禁回退生产数据）。"""

    def __init__(self, code: str = "demo_historical_source_unavailable", message: str | None = None) -> None:
        self.code = code
        self.message = (
            message
            or "历史病历演示数据源暂不可用，已阻断回退到正式生产数据，请联系同步侧检查脱敏演示数据包配置。"
        )
        super().__init__(self.message)


@dataclass(frozen=True)
class HistoricalSourceInspection:
    available: bool
    source_kind: str  # "sqlite_pack" | "postgres_readonly" | "unconfigured" | "invalid"
    reason_code: str
    message: str
    manifest: DemoPackManifest | None = None
    pack_dir: Path | None = None
    pg_url: str = ""
    pg_passfile: str = ""
    pg_schema: str = "cdm"


def inspect_historical_demo_source() -> HistoricalSourceInspection:
    """只读探测独立历史演示数据源可用性，永不触碰正式 CDM 配置或连接池。"""
    pack_path_raw = os.getenv("DEMO_HISTORICAL_PACK_PATH", "").strip()
    if pack_path_raw:
        pack_dir = Path(pack_path_raw)
        manifest_path = pack_dir / "manifest.json"
        sqlite_path = pack_dir / "demo_cdm.sqlite"
        if not pack_dir.is_dir() or not manifest_path.is_file() or not sqlite_path.is_file():
            return HistoricalSourceInspection(
                available=False,
                source_kind="invalid",
                reason_code="demo_historical_pack_incomplete",
                message="历史病历演示数据包目录缺少 manifest.json 或 demo_cdm.sqlite，已阻断回退生产数据。",
            )
        try:
            raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest = validate_demo_pack_manifest(raw_manifest, expected_mode="historical")
        except Exception as exc:
            return HistoricalSourceInspection(
                available=False,
                source_kind="invalid",
                reason_code="demo_historical_manifest_invalid",
                message=f"历史病历演示数据包清单校验失败（{type(exc).__name__}），已阻断回退生产数据。",
            )
        return HistoricalSourceInspection(
            available=True,
            source_kind="sqlite_pack",
            reason_code="ok",
            message="历史病历演示数据包已就绪（只读隔离）",
            manifest=manifest,
            pack_dir=pack_dir,
        )

    pg_url = os.getenv("DEMO_HISTORICAL_CDM_DATABASE_URL", "").strip()
    pg_manifest_raw = os.getenv("DEMO_HISTORICAL_MANIFEST_PATH", "").strip()
    if pg_url:
        if not pg_manifest_raw or not Path(pg_manifest_raw).is_file():
            return HistoricalSourceInspection(
                available=False,
                source_kind="invalid",
                reason_code="demo_historical_manifest_missing",
                message="已配置独立历史演示库但缺少 DEMO_HISTORICAL_MANIFEST_PATH 清单，已阻断回退生产数据。",
            )
        try:
            parsed = make_url(pg_url)
            if parsed.drivername not in {"postgresql", "postgresql+psycopg2"} or not parsed.database:
                raise ValueError("invalid_demo_historical_pg_url")
            raw_manifest = json.loads(Path(pg_manifest_raw).read_text(encoding="utf-8"))
            manifest = validate_demo_pack_manifest(raw_manifest, expected_mode="historical")
        except Exception as exc:
            return HistoricalSourceInspection(
                available=False,
                source_kind="invalid",
                reason_code="demo_historical_pg_config_invalid",
                message=f"独立历史演示库配置校验失败（{type(exc).__name__}），已阻断回退生产数据。",
            )
        pg_schema = os.getenv("DEMO_HISTORICAL_CDM_SCHEMA", "cdm").strip() or "cdm"
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", pg_schema):
            return HistoricalSourceInspection(
                available=False,
                source_kind="invalid",
                reason_code="demo_historical_pg_config_invalid",
                message="独立历史演示库 Schema 配置非法，已阻断回退生产数据。",
            )
        pg_passfile = os.getenv("DEMO_HISTORICAL_CDM_PGPASSFILE", "").strip()
        return HistoricalSourceInspection(
            available=True,
            source_kind="postgres_readonly",
            reason_code="ok",
            message="独立只读历史演示库已就绪",
            manifest=manifest,
            pg_url=pg_url,
            pg_passfile=pg_passfile,
            pg_schema=pg_schema,
        )

    return HistoricalSourceInspection(
        available=False,
        source_kind="unconfigured",
        reason_code="demo_historical_source_not_configured",
        message="当前环境尚未接入脱敏历史病历演示数据包（未配置 DEMO_HISTORICAL_PACK_PATH 或独立历史演示库），请使用标准演示模式或联系同步侧提供数据包。",
    )


def load_historical_ward_tables(
    ward: DemoWardDefinition,
    inspection: HistoricalSourceInspection | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """从独立历史演示数据源加载指定演示病区的原始 CDM 表（仅限清单内授权病例三键）。"""
    info = inspection or inspect_historical_demo_source()
    if not info.available or info.manifest is None:
        raise DemoHistoricalSourceUnavailableError(info.reason_code, info.message)

    allowed_tris = {(c.institute_id, c.patient_id, c.visit_id) for c in ward.cases}
    allowed_patients = {(c.institute_id, c.patient_id) for c in ward.cases}

    if info.source_kind == "sqlite_pack" and info.pack_dir is not None:
        sqlite_path = info.pack_dir / "demo_cdm.sqlite"
        try:
            conn = sqlite3.connect(f"file:{sqlite_path.as_posix()}?mode=ro", uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            try:
                tables_out: dict[str, list[dict[str, Any]]] = {}
                existing = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                for tbl in sorted(existing & _CDM_ALLOWED_TABLES):
                    rows = [dict(r) for r in conn.execute(f'SELECT * FROM "{tbl}"').fetchall()]
                    if tbl == "patient_information":
                        tables_out[tbl] = [
                            r
                            for r in rows
                            if (
                                str(r.get("institute_id") or "").strip(),
                                str(r.get("patient_id") or "").strip(),
                            )
                            in allowed_patients
                        ]
                    else:
                        tables_out[tbl] = [
                            r
                            for r in rows
                            if (
                                str(r.get("institute_id") or "").strip(),
                                str(r.get("patient_id") or "").strip(),
                                str(r.get("visit_id") or "").strip(),
                            )
                            in allowed_tris
                        ]
                return tables_out
            finally:
                conn.close()
        except Exception as exc:
            raise DemoHistoricalSourceUnavailableError(
                "demo_historical_sqlite_read_failed",
                f"历史病历演示数据包读取失败（{type(exc).__name__}），已阻断回退生产数据。",
            ) from exc

    if info.source_kind == "postgres_readonly" and info.pg_url:
        connect_args: dict[str, Any] = {
            "connect_timeout": 5,
            "options": "-c default_transaction_read_only=on",
        }
        if info.pg_passfile:
            connect_args["passfile"] = info.pg_passfile
        eng = None
        try:
            eng = create_engine(
                info.pg_url,
                connect_args=connect_args,
                pool_size=1,
                max_overflow=0,
                pool_timeout=5,
                hide_parameters=True,
            )
            with eng.connect() as conn:
                inspector = sa_inspect(conn)
                tables_out = {}
                for tbl in sorted(_CDM_ALLOWED_TABLES):
                    if not inspector.has_table(tbl, schema=info.pg_schema):
                        continue
                    cols = {c["name"] for c in inspector.get_columns(tbl, schema=info.pg_schema)}
                    if tbl == "patient_information":
                        if not {"institute_id", "patient_id"}.issubset(cols):
                            continue
                        clauses = [
                            f"(institute_id = :i_{idx} AND patient_id = :p_{idx})"
                            for idx in range(len(allowed_patients))
                        ]
                        params = {}
                        for idx, (iid, pid) in enumerate(sorted(allowed_patients)):
                            params[f"i_{idx}"] = iid
                            params[f"p_{idx}"] = pid
                    else:
                        if not {"institute_id", "patient_id", "visit_id"}.issubset(cols):
                            continue
                        clauses = [
                            f"(institute_id = :i_{idx} AND patient_id = :p_{idx} AND visit_id = :v_{idx})"
                            for idx in range(len(allowed_tris))
                        ]
                        params = {}
                        for idx, (iid, pid, vid) in enumerate(sorted(allowed_tris)):
                            params[f"i_{idx}"] = iid
                            params[f"p_{idx}"] = pid
                            params[f"v_{idx}"] = vid
                    if not clauses:
                        tables_out[tbl] = []
                        continue
                    sql = text(
                        f'SELECT * FROM "{info.pg_schema}"."{tbl}" WHERE ' + " OR ".join(clauses)
                    )
                    tables_out[tbl] = [dict(r._mapping) for r in conn.execute(sql, params).fetchall()]
                return tables_out
        except Exception as exc:
            raise DemoHistoricalSourceUnavailableError(
                "demo_historical_pg_read_failed",
                f"独立历史演示库读取失败（{type(exc).__name__}），已阻断回退生产数据。",
            ) from exc
        finally:
            if eng is not None:
                eng.dispose()

    raise DemoHistoricalSourceUnavailableError(info.reason_code, info.message)
