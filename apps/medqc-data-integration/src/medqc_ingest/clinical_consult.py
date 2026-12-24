"""会诊补充合同。仅显式隔离联验；以已发布出院底册为入口，首次新增后不自动修订。"""

from collections import Counter
from contextlib import closing
from datetime import date
import os
import re

from medqc_ingest import daily_dual, discharge_roster
from medqc_ingest.clinical_daily import KEYS, clinical_source_database, require
from medqc_ingest.clinical_visit_index import VisitIndexPolicy, binding_csv
from medqc_ingest.control.pipeline import explicit_window
from medqc_ingest.daily_dual_runner import _parse_bindings
from medqc_ingest.delivery import VersionedPublishService
from medqc_ingest.domain import (
    ErrorKind, FieldMapping, IngestError, InterfaceSpec, PublishSpec, RunMode,
    advisory_lock_key, build_records, canonical_json, sha256_hex,
)
from medqc_ingest.frozen_replay import require_isolated_target
from medqc_ingest.repositories.postgres import (
    PostgresCdmRepository, PostgresIngestRepository, _connect,
)
from medqc_ingest.service import ExtractService

NAME = "clinical.public.consultation_record"
WEB = "web.consultation_record"
REV = "clinical-consult-insert-v1"
FIELDS = (*KEYS, "visit_type", "record_content", "record_time", "last_modifier",
          "last_modifier_id", "last_modified_time", "update_time", "is_deleted",
          "record_status", "document_status")
MAPPING = tuple(
    FieldMapping("host_institute" if k == "institute_id" else k,
                 "last_modified_datetime" if k == "last_modified_time" else k,
                 "datetime" if k.endswith("_time") else "text")
    for k in FIELDS[:11]
)
SPEC = InterfaceSpec(NAME, NAME, 1, (*KEYS, "host_institute"), "cdm.consultation_record", (*FIELDS, "host_institute"),
                     REV, PublishSpec("cdm", "consultation_record", KEYS,
                                      tuple(m.target for m in MAPPING), MAPPING))
WHERE = "(institute_id,patient_id,visit_id,document_id)=(%s,%s,%s,%s)"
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


def _validate(settings, index_source=None):
    i, c, source = settings
    require_isolated_target(i, "ingest")
    require_isolated_target(c, "cdm")
    clinical_source_database(source)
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


def _resolve(q, index_source, policy, host):
    native = (policy.clinical_institute, *host[1:])
    existing = daily_dual.binding_rows(q, host, native)
    if existing:
        return ("bound", native) if existing == [(*host, *native)] else ("binding_review", None)
    if index_source is None or not _visit_index_available(index_source):
        return ("visit_index_unavailable", None)
    raw = binding_csv(index_source, {host}, policy)
    resolved, ambiguous = _parse_bindings(raw, sha256_hex(raw.decode("utf-8")))
    if not ambiguous and resolved == {host: native}:
        return ("bound", native)
    return ("binding_review", None)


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


def _one(settings, iq, cq, day, host, native, values):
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
    batch = ExtractService(lambda: _Member(values), PostgresIngestRepository(i), 1).run(
        SPEC, day.isoformat(), RunMode.INCREMENTAL, *explicit_window(day.isoformat()))
    result = VersionedPublishService(PostgresIngestRepository(i), _InsertOnly(c, host, native),
                                     revision=REV).run(SPEC, source_date=day, batch_ids=[batch.batch_id])
    require(result.written == 1, "consult_not_written")
    return "inserted"


def collect(settings, policy, day: date, proof, *, enabled=False, index_source=None):
    """独立出院批次，既有绑定或独立住院索引连接（不硬编码归属 clinical_data），首版缺行新增。未接生产调度。"""
    require(enabled is True and policy.target == "isolated", "consult_disabled")
    policy = VisitIndexPolicy.load(vars(policy))
    require(day.isoformat() >= policy.first_discharge_day, "consult_scope")
    settings = tuple(settings)
    _validate(settings, index_source=index_source)
    i, c, source = settings
    idx_cfg = source if index_source is None else index_source
    counts = Counter()
    with (closing(_connect(i, ErrorKind.SOURCE_CONNECT, "consult_raw", readonly=True)) as ic,
          closing(_connect(c, ErrorKind.SOURCE_CONNECT, "consult_cdm", readonly=True)) as cc,
          closing(_connect(source, ErrorKind.SOURCE_CONNECT, "consult_source", readonly=True)) as sc,
          ic.cursor() as iq, cc.cursor() as cq, sc.cursor() as sq):
        for q, lock in ((iq, "extract:web.discharge_record"), (cq, "target:web.discharge_record"),
                        (cq, "target:" + WEB)):
            q.execute("SELECT pg_try_advisory_xact_lock(%s)", (advisory_lock_key(lock),))
            require(q.fetchone() == (True,), "consult_busy")
        iq.execute("SELECT epoch::text FROM sync_delivery.identity")
        cases = discharge_roster.discover(iq, cq, day, proof, iq.fetchone()[0])
        for host in sorted(cases):
            if host[0] != policy.business_institute:
                counts["institution_mismatch"] += 1
                continue
            status, native = _resolve(cq, idx_cfg, policy, host)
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
                          _one(settings, iq, cq, day, host, native, (*row, host[0])))
                counts[reason] += 1
    return dict(counts)
