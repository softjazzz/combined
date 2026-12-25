"""会诊补充合同。默认关闭；支持受控预演（只读）与经审批的缺行新增落库，不自动修订。"""

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import re

from medqc_ingest import daily_dual, discharge_roster
from medqc_ingest.clinical_daily import KEYS, clinical_source_database, require
from medqc_ingest.clinical_visit_index import VisitIndexPolicy, binding_csv
from medqc_ingest.config import PassfilePostgresSettings, source_zone
from medqc_ingest.control.cache_day_proof import valid_cache_dependency
from medqc_ingest.control.models import ControlError
from medqc_ingest.control.pipeline import explicit_window
from medqc_ingest.control.runtime import ControlRuntime
from medqc_ingest.daily_dual_runner import _parse_bindings
from medqc_ingest.delivery import VersionedPublishService
from medqc_ingest.domain import (
    ErrorKind, FieldMapping, IngestError, InterfaceSpec, PublishSpec, RunMode,
    advisory_lock_key, build_records, canonical_json, sha256_hex,
)
from medqc_ingest.frozen_replay import require_isolated_target
from medqc_ingest.repositories.postgres import (
    PostgresCdmRepository, PostgresIngestRepository,
    _TARGET_TYPE_COMPATIBILITY, _connect, _read_cdm_contract,
)
from medqc_ingest.service import ExtractService
from medqc_ingest.surgery_standard_single import _endpoint

NAME = "clinical.public.consultation_record"
WEB = "web.consultation_record"
REV = "clinical-consult-insert-v1"
FIELDS = (*KEYS, "visit_type", "record_content", "record_time", "last_modifier",
          "last_modifier_id", "last_modified_time", "update_time", "is_deleted",
          "record_status", "document_status")
MAPPING = tuple(
    FieldMapping("host_institute" if k == "institute_id" else k,
                 "last_modified_datetime" if k == "last_modified_time" else k,
                 "timestamptz" if k == "record_time" else ("datetime" if k.endswith("_time") else "text"))
    for k in FIELDS[:11]
)
SPEC = InterfaceSpec(NAME, NAME, 1, (*KEYS, "host_institute"), "cdm.consultation_record", (*FIELDS, "host_institute"),
                     REV, PublishSpec("cdm", "consultation_record", KEYS,
                                      tuple(m.target for m in MAPPING), MAPPING))
WHERE = "(institute_id,patient_id,visit_id,document_id)=(%s,%s,%s,%s)"
MAX_RANGE_DAYS = 90
INDEX_BATCH_SIZE = 500
CONSULT_REASONS = (
    "inserted",
    "would_insert",
    "unchanged",
    "deleted",
    "template_review",
    "status_review",
    "time_review",
    "binding_review",
    "visit_index_unavailable",
    "institution_mismatch",
    "duplicate_source",
    "identity_conflict",
    "target_conflict",
    "version_or_identity_conflict",
    "delete_review",
)
COUNTS = frozenset("consult_" + name for name in CONSULT_REASONS)
_APPROVAL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
_BLANK_HEADER_LINE = re.compile(
    r"^(?:(?:会诊|申请|执行|审核|记录|主治|主任|住院|经治)?(?:医师|医生)?(?:签名|签字)"
    r"|会诊(?:申请|意见|目的|科室|时间|日期)|申请(?:科室|时间|日期)|执行(?:情况|记录)|日期|时间|科室)"
    r"\s*[:：]?\s*$"
)


def _is_blank_template(body):
    """仅隔离空白、纯标点或无实际填写值的空签名/空表头模板，不做任何医学语义过滤。"""
    if not isinstance(body, str) or not body.strip() or not any(ch.isalnum() for ch in body):
        return True
    remaining = [
        line.strip()
        for line in body.splitlines()
        if line.strip() and not _BLANK_HEADER_LINE.fullmatch(line.strip())
    ]
    return not remaining or not any(ch.isalnum() for line in remaining for ch in line)


def _digest(keys):
    return sha256_hex(canonical_json(dict(zip(KEYS, keys, strict=True))))


def _validate_approval(approval_ref):
    require(
        isinstance(approval_ref, str) and _APPROVAL_RE.fullmatch(approval_ref) is not None,
        "consult_approval_ref",
    )


def _validate_isolated_db(cfg):
    require(
        cfg.database != "clinical_data"
        and not os.getenv("PGHOSTADDR")
        and not os.getenv("PGSERVICE")
        and cfg.host == "127.0.0.1"
        and cfg.port == 62996,
        "consult_isolated_only",
    )
    with closing(_connect(cfg, ErrorKind.SOURCE_CONNECT, "consult_probe", readonly=True)) as conn:
        with conn.cursor() as q:
            q.execute(
                "SELECT current_setting('cluster_name'),current_database(),"
                "host(inet_server_addr()),inet_server_port()"
            )
            require(
                q.fetchone() == ("delivery_synthetic", cfg.database, cfg.host, cfg.port),
                "consult_cluster",
            )


def _validate_formal_target_db(cfg):
    with closing(_connect(cfg, ErrorKind.CDM_CONNECT, "consult_formal_probe", readonly=True)) as conn:
        with conn.cursor() as q:
            q.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            q.execute("SET LOCAL statement_timeout='15s'")
            q.execute(
                "SELECT current_database(),current_user,"
                "current_setting('server_version_num')::int,current_setting('port')::int"
            )
            db, role, version, port = q.fetchone()
            require(
                db == cfg.database
                and role == cfg.user
                and port == cfg.port
                and version // 10000 == 16,
                "consult_formal_target",
            )


def _validate_readonly_source_db(cfg):
    with closing(_connect(cfg, ErrorKind.SOURCE_CONNECT, "consult_source_probe", readonly=True)) as conn:
        with conn.cursor() as q:
            q.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            q.execute("SET LOCAL statement_timeout='15s'")
            q.execute("SELECT current_database(),current_setting('transaction_read_only')")
            require(q.fetchone() == (cfg.database, "on"), "consult_source_readonly")


def _validate(settings, policy, *, execute=False, approval_ref=None, index_source=None):
    i, c, source = settings
    require(not os.getenv("PGHOSTADDR") and not os.getenv("PGSERVICE"), "consult_endpoint_env")
    clinical_source_database(source)
    if execute:
        _validate_approval(approval_ref)
    if policy.target == "formal":
        _endpoint(i, "ingest")
        _endpoint(c, "cdm")
        require(source.database == "clinical_data", "consult_formal_source")
        if execute:
            require(c.user == "medqc_sync", "consult_writer_role")
        _validate_formal_target_db(i)
        _validate_formal_target_db(c)
        _validate_readonly_source_db(source)
        if index_source is not None and index_source != source:
            _validate_readonly_source_db(index_source)
    else:
        require_isolated_target(i, "ingest")
        require_isolated_target(c, "cdm")
        for cfg in (*settings, *((index_source,) if index_source is not None else ())):
            _validate_isolated_db(cfg)


def _visit_index_available(index_source):
    """核实索引连接上是否存在且可读 cache.clinical_patient_visit_cache_data，不假定归属 clinical_data。"""
    with closing(_connect(index_source, ErrorKind.SOURCE_CONNECT, "consult_index_probe", readonly=True)) as conn:
        with conn.cursor() as q:
            q.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            q.execute("SET LOCAL statement_timeout='15s'")
            q.execute(
                "SELECT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname='cache')"
            )
            if q.fetchone() != (True,):
                return False
            q.execute("SELECT has_schema_privilege(current_user, 'cache', 'USAGE')")
            if q.fetchone() != (True,):
                return False
            q.execute("SELECT to_regclass('cache.clinical_patient_visit_cache_data')")
            if q.fetchone()[0] is None:
                return False
            q.execute(
                "SELECT has_table_privilege(current_user, 'cache.clinical_patient_visit_cache_data', 'SELECT')"
            )
            return q.fetchone() == (True,)


def _validate_target_contract(conn, target):
    """只读校验目标表主键、必选列存在性与类型兼容性，确保 --preview 也能提前暴露合同不匹配。"""
    try:
        columns, primary_key = _read_cdm_contract(conn, target)
    except IngestError:
        raise
    except Exception:
        raise IngestError(ErrorKind.CDM_WRITE, "read_cdm_contract") from None
    if tuple(primary_key) != target.primary_key:
        raise IngestError(ErrorKind.PUBLISH_CONTRACT, "cdm_primary_key_mismatch")
    compatible = {
        mapping.target
        for mapping in target.mappings
        if mapping.target in columns
        and columns[mapping.target] in _TARGET_TYPE_COMPATIBILITY[mapping.target_type]
    }
    if set(target.required_columns) - compatible:
        raise IngestError(ErrorKind.PUBLISH_CONTRACT, "cdm_required_columns_missing")


def _resolve_cases(q, index_source, policy, cases):
    """按日批量解析住院绑定：先复用既有 daily_dual_binding，再按批查询远程住院索引。"""
    results = {}
    unbound = []
    for host in sorted(cases):
        if host[0] != policy.business_institute:
            results[host] = ("institution_mismatch", None)
            continue
        native = (policy.clinical_institute, *host[1:])
        existing = daily_dual.binding_rows(q, host, native)
        if existing:
            results[host] = (
                ("bound", native) if existing == [(*host, *native)] else ("binding_review", None)
            )
            continue
        unbound.append(host)
    if not unbound:
        return results
    if index_source is None or not _visit_index_available(index_source):
        for host in unbound:
            results[host] = ("visit_index_unavailable", None)
        return results
    resolved = {}
    ambiguous = set()
    by_native = {}
    for offset in range(0, len(unbound), INDEX_BATCH_SIZE):
        chunk = set(unbound[offset : offset + INDEX_BATCH_SIZE])
        raw = binding_csv(index_source, chunk, policy)
        chunk_resolved, chunk_ambiguous = _parse_bindings(raw, sha256_hex(raw.decode("utf-8")))
        ambiguous.update(chunk_ambiguous)
        for host, native in chunk_resolved.items():
            prior_host = by_native.get(native)
            if host in resolved or (prior_host is not None and prior_host != host):
                ambiguous.add(host)
                if prior_host is not None:
                    ambiguous.add(prior_host)
                    resolved.pop(prior_host, None)
                resolved.pop(host, None)
                continue
            resolved[host] = native
            by_native[native] = host
    for host in unbound:
        native = (policy.clinical_institute, *host[1:])
        if host not in ambiguous and resolved.get(host) == native:
            results[host] = ("bound", native)
        else:
            results[host] = ("binding_review", None)
    return results


class _Member:
    """一次只投递原生完整键的一份冻结文书。"""
    columns = SPEC.source_columns

    def __init__(self, values):
        self.rows = [values]

    def open(self):
        pass

    def close(self):
        pass

    def query(self, spec, arguments):
        require(spec == SPEC, "consult_contract")
        return self

    def fetchmany(self, size):
        rows, self.rows = self.rows, []
        return rows


def guard_cache(q, row):
    """Web 后到时，禁止接管 Clinical 已签收的目标或另号复制同一正文。"""
    q.execute("SELECT 1 FROM sync_delivery.receipt WHERE interface_name=%s LIMIT 1", (NAME,))
    if q.fetchone() is None:
        return
    q.execute("SELECT target_key_hash FROM sync_delivery.receipt WHERE interface_name=%s "
              "AND target_key_hash=%s", (NAME, _digest(tuple(row[k] for k in KEYS))))
    require(q.fetchone() is None, "consult_clinical_owner")
    q.execute("SELECT institute_id,patient_id,visit_id,document_id FROM cdm.consultation_record "
              "WHERE institute_id=%s AND (document_id=%s OR (patient_id=%s AND visit_id=%s "
              "AND record_content=%s))", (row["institute_id"], row["document_id"],
                                          row["patient_id"], row["visit_id"], row["record_content"]))
    for keys in q.fetchall():
        q.execute("SELECT 1 FROM sync_delivery.receipt WHERE interface_name=%s "
                  "AND target_key_hash=%s", (NAME, _digest(keys)))
        require(q.fetchone() is None, "consult_clinical_duplicate")


class _InsertOnly(PostgresCdmRepository):
    def __init__(self, settings, host, native):
        super().__init__(settings)
        self.host, self.native = host, native

    def upsert_target(self, target, rows):
        require(target == SPEC.publish and len(rows) == 1, "consult_contract")
        row = rows[0]
        require(tuple(row[k] for k in KEYS[:3]) == self.host, "consult_target_identity")
        with self._connection.cursor() as q:
            daily_dual.bind_case(q, self.host, self.native, execute=True)
            names = target.target_columns
            q.execute("INSERT INTO cdm.consultation_record (" + ",".join(names)
                      + ") VALUES (" + ",".join(["%s"] * len(names)) + ") RETURNING "
                      + ",".join(names), tuple(row[k] for k in names))
            require(q.fetchone() == tuple(row[k] for k in names), "consult_readback")
        return 1


def _one(settings, iq, cq, day, host, native, values, *, execute, planned_docs, planned_bodies):
    i, c, _ = settings
    doc, body = values[3], values[5]
    if not isinstance(doc, str) or not doc.strip() or doc.strip() != doc or values[:3] != native:
        return "identity_conflict"
    record, = build_records(SPEC.source_columns, [values], SPEC.key_fields)
    # 源 PK 不含患者与住院，阻止同一文号改挂其他病例或改写已冻结版本。
    iq.execute("SELECT source_key_hash,row_hash FROM cache_raw.source_record "
               "WHERE interface_name=%s AND payload->>'institute_id'=%s "
               "AND payload->>'document_id'=%s", (NAME, native[0], doc))
    previous = iq.fetchall()
    if previous and previous != [(record.source_key_hash, record.row_hash)]:
        if len(previous) == 1 and previous[0][0] == record.source_key_hash and values[11] == "1":
            return "delete_review"
        return "version_or_identity_conflict"
    if values[11] != "0" or values[12] is not None or values[13] is not None:
        return "deleted" if values[11] == "1" else "status_review"
    if _is_blank_template(body):
        return "template_review"
    if any(values[n] is None for n in (6, 9, 10)):
        return "time_review"
    target = (*host, doc)
    cq.execute("SELECT document_id,patient_id,visit_id,record_content FROM cdm.consultation_record "
               "WHERE institute_id=%s AND (document_id=%s OR (patient_id=%s AND visit_id=%s "
               "AND record_content=%s))", (host[0], doc, host[1], host[2], body))
    matches = cq.fetchall()
    cq.execute("SELECT interface_name,source_key_hash,generation FROM sync_delivery.receipt "
               "WHERE interface_name IN (%s,%s) AND target_key_hash=%s", (NAME, WEB, _digest(target)))
    receipts = cq.fetchall()
    if matches or receipts:
        if (previous and matches == [(doc, host[1], host[2], body)] and len(receipts) == 1
                and receipts[0][:2] == (NAME, record.source_key_hash)):
            iq.execute("SELECT generation FROM sync_delivery.current_revision "
                       "WHERE interface_name=%s AND source_key_hash=%s", (NAME, record.source_key_hash))
            if iq.fetchone() == (receipts[0][2],):
                return "unchanged"
        return "target_conflict"
    if not execute:
        if (host[0], doc) in planned_docs or (host, body) in planned_bodies:
            return "target_conflict"
        planned_docs.add((host[0], doc))
        planned_bodies.add((host, body))
        return "would_insert"
    batch = ExtractService(lambda: _Member(values), PostgresIngestRepository(i), 1).run(
        SPEC, day.isoformat(), RunMode.INCREMENTAL, *explicit_window(day.isoformat()))
    result = VersionedPublishService(PostgresIngestRepository(i), _InsertOnly(c, host, native),
                                     revision=REV).run(SPEC, source_date=day, batch_ids=[batch.batch_id])
    require(result.written == 1, "consult_not_written")
    return "inserted"


def discover_discharge_proof(ingest, cdm, day: date):
    """从已落库的 ingest/cdm 只读快照中解析指定出院日最新已验证的 web.discharge_record 发布证明。"""
    require(type(day) is date, "consult_day")
    with (
        closing(_connect(ingest, ErrorKind.INGEST_CONNECT, "consult_proof_ingest", readonly=True)) as ic,
        closing(_connect(cdm, ErrorKind.CDM_CONNECT, "consult_proof_cdm", readonly=True)) as cc,
        ic.cursor() as iq,
        cc.cursor() as cq,
    ):
        iq.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        iq.execute("SET LOCAL statement_timeout='15s'")
        cq.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cq.execute("SET LOCAL statement_timeout='15s'")
        iq.execute("SELECT epoch::text FROM sync_delivery.identity")
        epoch_row = iq.fetchone()
        require(epoch_row is not None, "consult_discharge_proof_missing")
        epoch = epoch_row[0]
        iq.execute(
            "SELECT batch_id FROM sync_ops.sync_batch "
            "WHERE interface_name=%s AND status='succeeded' "
            "AND window_start AT TIME ZONE 'Asia/Shanghai'=%s::date "
            "AND window_end AT TIME ZONE 'Asia/Shanghai'=(%s::date+1) "
            "AND rows_fetched=rows_inserted+rows_updated+rows_unchanged "
            "ORDER BY batch_id DESC LIMIT 1",
            (discharge_roster.INTERFACE, day, day),
        )
        batch_row = iq.fetchone()
        require(batch_row is not None, "consult_discharge_proof_missing")
        batch_id = int(batch_row[0])
        scope_hash = sha256_hex(canonical_json({"source_date": day.isoformat(), "batches": [batch_id]}))
        cq.execute(
            "SELECT o.operation_id::text,o.selected,o.written "
            "FROM sync_delivery.operation o "
            "JOIN sync_delivery.contract c USING(interface_name,source_epoch,mapping_hash) "
            "WHERE o.interface_name=%s AND o.source_epoch::text=%s AND o.scope_hash=%s "
            "AND NOT c.bootstrap_required "
            "ORDER BY o.commit_order DESC LIMIT 1",
            (discharge_roster.INTERFACE, epoch, scope_hash),
        )
        op_row = cq.fetchone()
        require(op_row is not None, "consult_discharge_proof_missing")
        proof = {
            "batch": batch_id,
            "operation": op_row[0],
            "selected": int(op_row[1]),
            "written": int(op_row[2]),
        }
        require(valid_cache_dependency(proof), "consult_discharge_proof_invalid")
        return proof


def collect(
    settings,
    policy,
    day: date,
    proof,
    *,
    enabled=False,
    execute=False,
    approval_ref=None,
    index_source=None,
):
    """独立出院批次；默认关闭且默认只读预演，显式 enabled+execute+approval_ref 才缺行新增。未接生产调度。"""
    require(enabled is True, "consult_disabled")
    require(type(execute) is bool, "consult_execute_flag")
    policy = VisitIndexPolicy.load(vars(policy))
    require(day.isoformat() >= policy.first_discharge_day, "consult_scope")
    settings = tuple(settings)
    _validate(settings, policy, execute=execute, approval_ref=approval_ref, index_source=index_source)
    i, c, source = settings
    idx_cfg = source if index_source is None else index_source
    counts = Counter()
    planned_docs = set()
    planned_bodies = set()
    lock_fn = "pg_try_advisory_xact_lock" if execute else "pg_try_advisory_xact_lock_shared"
    with (closing(_connect(i, ErrorKind.INGEST_CONNECT, "consult_raw", readonly=True)) as ic,
          closing(_connect(c, ErrorKind.CDM_CONNECT, "consult_cdm", readonly=True)) as cc,
          closing(_connect(source, ErrorKind.SOURCE_CONNECT, "consult_source", readonly=True)) as sc,
          ic.cursor() as iq, cc.cursor() as cq, sc.cursor() as sq):
        sq.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        sq.execute("SET LOCAL statement_timeout='15s'")
        _validate_target_contract(cc, SPEC.publish)
        for q, lock in ((iq, "extract:web.discharge_record"), (cq, "target:web.discharge_record"),
                        (cq, "target:" + WEB)):
            q.execute(f"SELECT {lock_fn}(%s)", (advisory_lock_key(lock),))
            require(q.fetchone() == (True,), "consult_busy")
        iq.execute("SELECT epoch::text FROM sync_delivery.identity")
        cases = discharge_roster.discover(iq, cq, day, proof, iq.fetchone()[0])
        resolved_cases = _resolve_cases(cq, idx_cfg, policy, cases)
        for host in sorted(cases):
            status, native = resolved_cases[host]
            if not native:
                counts[status] += 1
                continue
            sq.execute("SELECT " + ",".join(FIELDS) + " FROM public.consultation_record "
                       "WHERE (institute_id,patient_id,visit_id)=(%s,%s,%s) ORDER BY document_id "
                       "LIMIT 20001", native)
            rows = sq.fetchall()
            require(len(rows) <= 20000, "consult_source_limit")
            duplicates = Counter(r[3] for r in rows)
            for row in rows:
                reason = ("duplicate_source" if duplicates[row[3]] != 1 else
                          _one(settings, iq, cq, day, host, native, (*row, host[0]),
                               execute=execute, planned_docs=planned_docs,
                               planned_bodies=planned_bodies))
                counts[reason] += 1
    return dict(counts)


def followup_consult(job, files, binding):
    """每日出院随动受控入口（须显式开启 clinical_consult=True，沿用全部隔离/正式与防覆盖守卫）。"""
    from medqc_ingest.control.runner import UnitFailure

    require(files is not None and files.clinical_consult is True, "consult_disabled")
    require(binding is not None and binding.enabled, "consult_profile_disabled")
    policy = files.visit_index
    require(policy is not None, "consult_visit_index_policy_missing")
    request = job["request"]
    plan = request["daily_dual_evidence"]
    day = date.fromisoformat(request["start_date"])
    proof = plan["dependencies"][discharge_roster.INTERFACE]
    require(valid_cache_dependency(proof), "consult_discharge_proof_invalid")
    approval_ref = f"AUTO-CONSULT:{policy.approval_ref}"
    try:
        counts = collect(
            (binding.ingest, binding.cdm, binding.source),
            policy,
            day,
            proof,
            enabled=True,
            execute=True,
            approval_ref=approval_ref,
        )
    except IngestError as error:
        raise UnitFailure(
            error.kind,
            error.location,
            result={
                "error_kind": error.kind,
                "error_location": error.location,
            },
        ) from None
    return {"counts": {"consult_" + key: int(val) for key, val in counts.items()}}


def _iso_date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("日期必须为 YYYY-MM-DD") from None
    if parsed.isoformat() != value:
        raise argparse.ArgumentTypeError("日期必须为 YYYY-MM-DD")
    return parsed


def add_arguments(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser.allow_abbrev = False
    parser.add_argument("--worker-config", required=True, type=Path, help="worker 运行配置文件路径")
    parser.add_argument("--day", type=_iso_date, help="单日上海出院业务日 YYYY-MM-DD（与 --day-from/--day-to 互斥）")
    parser.add_argument("--day-from", type=_iso_date, help="区间起始上海出院日 YYYY-MM-DD（须与 --day-to 成对使用）")
    parser.add_argument("--day-to", type=_iso_date, help="区间结束上海出院日 YYYY-MM-DD（须与 --day-from 成对使用）")
    parser.add_argument("--enable", action="store_true", help="显式启用本次会诊任务（默认关闭）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true", help="只读预演模式（默认，绝不写入任何表）")
    mode.add_argument("--execute", action="store_true", help="受控缺行新增写入模式（须同时提供 --enable 与 --approval-ref）")
    parser.add_argument("--approval-ref", help="受控执行审批编号（--execute 必填）")
    parser.add_argument("--proof-file", type=Path, help="可选：显式指定单日出院日证明 JSON 文件（仅允许配合 --day）")
    parser.add_argument("--index-user", help="可选：独立住院索引只读角色（默认复用 clinical_source）")
    parser.add_argument("--index-passfile", type=Path, help="可选：独立住院索引口令文件（不接受明文口令）")
    parser.add_argument("--index-database", help="可选：独立住院索引库名（默认复用 clinical_source）")
    parser.add_argument("--output", type=Path, help="可选：写入脱敏计数 JSON 报告（新建独占 0600 文件）")
    return parser


def _resolve_days(args: argparse.Namespace, *, today: date) -> tuple[list[date], bool]:
    has_single = args.day is not None
    has_from = args.day_from is not None
    has_to = args.day_to is not None
    has_range = has_from or has_to
    if has_single and has_range:
        require(False, "consult_day_mode_conflict")
    if not has_single and not has_range:
        require(False, "consult_day_required")
    if has_range:
        require(has_from and has_to, "consult_day_range_pair_required")
        require(args.proof_file is None, "consult_range_proof_file_forbidden")
        require(args.day_from <= args.day_to, "consult_day_range_order")
        span = (args.day_to - args.day_from).days + 1
        require(span <= MAX_RANGE_DAYS, "consult_day_range_limit")
        require(args.day_to <= today, "consult_future_day_forbidden")
        return [args.day_from + timedelta(days=offset) for offset in range(span)], True
    require(args.day <= today, "consult_future_day_forbidden")
    return [args.day], False


def _write_output(path: Path | None, payload: dict) -> None:
    if path is None:
        return
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
        "w",
        encoding="utf-8",
        newline="\n",
    ) as out:
        out.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="medqc-ingest clinical-consult",
        description="Clinical 会诊记录受控只读预演与经审批缺行新增入口（默认关闭）",
    )
    return add_arguments(parser)


def _build_index_source(base_source, args):
    if not (args.index_user or args.index_passfile or args.index_database):
        return None
    if isinstance(base_source, PassfilePostgresSettings):
        return replace(
            base_source,
            user=args.index_user or base_source.user,
            password_file=args.index_passfile or base_source.password_file,
            database=args.index_database or base_source.database,
        )
    return replace(
        base_source,
        user=args.index_user or base_source.user,
        database=args.index_database or base_source.database,
    )


def run_cli(args: argparse.Namespace) -> int:
    execute = bool(args.execute)
    now_shanghai = datetime.now(source_zone("Asia/Shanghai"))
    triggered = now_shanghai.isoformat()
    is_range = args.day_from is not None or args.day_to is not None
    scope = {
        "interface": NAME,
        "mode": "execute" if execute else "preview",
        **(
            {
                "day_from": args.day_from.isoformat() if args.day_from else None,
                "day_to": args.day_to.isoformat() if args.day_to else None,
            }
            if is_range
            else {"day": args.day.isoformat() if args.day else None}
        ),
        "triggered_at": triggered,
    }
    completed_days: list[str] = []
    daily_reports: list[dict] = []
    total_counts: Counter = Counter()
    days: list[date] = []
    current_idx: int | None = None
    target_name: str | None = None
    try:
        days, is_range = _resolve_days(args, today=now_shanghai.date())
        require(args.enable is True, "consult_disabled")
        if execute:
            _validate_approval(args.approval_ref)
        bindings = ControlRuntime.load(args.worker_config, role="worker").load_bindings()
        binding = bindings["clinical_primary_pilot"]
        require(binding.enabled, "consult_profile_disabled")
        daily_files = bindings.get("daily_dual")
        policy = getattr(daily_files, "visit_index", None)
        require(policy is not None, "consult_visit_index_policy_missing")
        target_name = policy.target
        index_source = _build_index_source(binding.source, args)
        if not is_range:
            day = days[0]
            if args.proof_file is not None:
                proof = json.loads(args.proof_file.read_text(encoding="utf-8"))
                require(valid_cache_dependency(proof), "consult_discharge_proof_invalid")
            else:
                proof = discover_discharge_proof(binding.ingest, binding.cdm, day)
            counts = collect(
                (binding.ingest, binding.cdm, binding.source),
                policy,
                day,
                proof,
                enabled=args.enable,
                execute=execute,
                approval_ref=args.approval_ref,
                index_source=index_source,
            )
            report = {
                **scope,
                "target": target_name,
                "approval_ref": args.approval_ref if execute else None,
                "proof": proof,
                "counts": counts,
            }
            _write_output(args.output, report)
            print(json.dumps(report, ensure_ascii=False))
            return 0

        for idx, current_day in enumerate(days):
            current_idx = idx
            proof = discover_discharge_proof(binding.ingest, binding.cdm, current_day)
            counts = collect(
                (binding.ingest, binding.cdm, binding.source),
                policy,
                current_day,
                proof,
                enabled=args.enable,
                execute=execute,
                approval_ref=args.approval_ref,
                index_source=index_source,
            )
            daily_reports.append(
                {"day": current_day.isoformat(), "proof": proof, "counts": counts}
            )
            completed_days.append(current_day.isoformat())
            total_counts.update(counts)
        report = {
            **scope,
            "target": target_name,
            "approval_ref": args.approval_ref if execute else None,
            "completed_days": completed_days,
            "failed_day": None,
            "pending_days": [],
            "daily": daily_reports,
            "counts": dict(total_counts),
        }
        _write_output(args.output, report)
        print(json.dumps(report, ensure_ascii=False))
        return 0
    except Exception as exc:
        code = exc.location if isinstance(exc, (IngestError, ControlError)) else type(exc).__name__
        error_payload = {
            **scope,
            "error": code,
            "sqlstate": getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None),
        }
        if is_range and current_idx is not None and current_idx < len(days):
            error_payload.update(
                {
                    "target": target_name,
                    "approval_ref": args.approval_ref if execute else None,
                    "failed_day": days[current_idx].isoformat(),
                    "completed_days": completed_days,
                    "pending_days": [d.isoformat() for d in days[current_idx + 1 :]],
                    "daily": daily_reports,
                    "counts": dict(total_counts),
                }
            )
            if args.output is not None:
                try:
                    _write_output(args.output, error_payload)
                except OSError:
                    pass
        print(json.dumps(error_payload, ensure_ascii=False))
        return 1


def main(argv=None) -> int:
    return run_cli(build_parser().parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
