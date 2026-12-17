"""出院处方独立后置。只新增完整主从组，不能用新开推断发药或替代东华医嘱。"""

from collections import defaultdict
from contextlib import closing
from dataclasses import replace
from datetime import date

from medqc_ingest import daily_dual_runner as dual
from medqc_ingest.clinical_daily import clinical_source_database, require
from medqc_ingest.domain import ErrorKind, canonical_json, sha256_hex
from medqc_ingest.frozen_replay import require_isolated_target
from medqc_ingest.repositories.postgres import _connect
from medqc_ingest.surgery_standard import locked_snapshot

HEADER = "inpat_prescription"
ITEM = "inpat_prescription_item"
CASE = "institute_id=%s AND patient_id=%s AND visit_id=%s"
KEY = CASE + " AND prescription_id=%s"
BASE = """institute_id,patient_id,visit_id,prescription_id,is_deleted::text AS is_deleted,
          record_status,last_modified_time,update_time"""
COLUMNS = {
    HEADER: BASE
    + """,order_type,order_status,prescription_status,presc_type,
    prescribed_time AT TIME ZONE 'Asia/Shanghai' AS prescribed_datetime,
    reviewed_time AT TIME ZONE 'Asia/Shanghai' AS reviewed_datetime,
    canceled_time AT TIME ZONE 'Asia/Shanghai' AS canceled_datetime,
    prescribed_doctor,prescribed_dept""",
    ITEM: BASE
    + """,prescription_item_id,drug_code,generic_name,brand_name,drug_specification,
    drug_frequency,drug_apply_method,single_dose,single_dose_unit,dose_form,total_dose,
    package_unit,medication_duration""",
}


def digest(value):
    return sha256_hex(canonical_json(value))


def _groups(q, native):
    groups = defaultdict(lambda: ([], []))
    for i, table in enumerate((HEADER, ITEM)):
        q.execute(
            f"SELECT to_jsonb(t) FROM (SELECT {COLUMNS[table]} FROM public.{table} "
            f"WHERE {CASE}) t ORDER BY prescription_id" + (",prescription_item_id" if i else ""),
            native,
        )
        for (row,) in q:
            groups[row["prescription_id"]][i].append(row)
    return groups


def _target(q, key):
    result = []
    for table in (HEADER, ITEM):
        order = " ORDER BY prescription_item_id" if table == ITEM else ""
        q.execute(f"SELECT to_jsonb(t) FROM cdm.{table} t WHERE {KEY}{order} FOR UPDATE", key)
        result.append([row for (row,) in q])
    return result


def _insert(q, table, row):
    q.execute(
        f"INSERT INTO cdm.{table} SELECT (jsonb_populate_record(NULL::cdm.{table}, %s::jsonb)).*",
        (canonical_json(row),),
    )


def _apply(q, job_id, key, native_hash, pin, heads, items):
    """只对本同步拥有、读回指纹未漂移的组执行显式撤回，源缺行不做删除。"""
    if not (key[-1] or "").strip() or len(heads) != 1:
        return "rx_pending", "orphan_or_duplicate_header", None
    h = heads[0]
    q.execute(
        "SELECT native_hash,source_pin,row_stamp,withdrawn FROM sync_material.rx_owner "
        f"WHERE {KEY} FOR UPDATE",
        key,
    )
    owner = q.fetchone()
    before = _target(q, key)
    stamp = digest(before)
    if owner:
        if owner[0] != native_hash or owner[2] != stamp:
            return "rx_pending", "owner_drift", stamp
    elif any(before):
        return "rx_pending", "foreign_target", stamp
    cancel = (
        h["is_deleted"] == "1"
        or h["canceled_datetime"] is not None
        or h["order_status"] in ("撤销", "取消", "作废", "已撤销", "已取消")
    )
    # 已交付明细被明确删除时隔离整张处方，防止残缺处方被当作完整用药。
    deleted_item = bool(
        owner
        and not owner[3]
        and any(
            i["is_deleted"] == "1"
            and i["prescription_item_id"] in {t["prescription_item_id"] for t in before[1]}
            for i in items
        )
    )
    if cancel or deleted_item:
        if not owner or owner[3]:
            return "rx_excluded", "inactive", stamp
        for table in (HEADER, ITEM):
            q.execute(f"UPDATE cdm.{table} SET is_deleted='1' WHERE {KEY}", key)
        if cancel:
            q.execute(
                f"UPDATE cdm.{HEADER} SET canceled_datetime=%s,order_status=%s WHERE {KEY}",
                (h["canceled_datetime"], h["order_status"] or before[0][0]["order_status"], *key),
            )
        after = _target(q, key)
        require(all(r["is_deleted"] == "1" for part in after for r in part), "rx_cancel_readback")
        stamp = digest(after)
        q.execute(
            "UPDATE sync_material.rx_owner SET withdrawn=true,source_pin=%s,row_stamp=%s,"
            f"job_id=%s WHERE {KEY}",
            (pin, stamp, job_id, *key),
        )
        if deleted_item and not cancel:
            return "rx_pending", "item_deleted_group_withdrawn", stamp
        return "rx_withdrawn", "explicit_cancel", stamp
    if owner and owner[3]:
        return "rx_pending", "withdrawn", stamp
    if h["order_type"] != "出院带药":
        if owner or not h["order_type"]:
            return "rx_pending", "type_unknown_or_changed", stamp
        return "rx_excluded", "other_type", None
    if (
        h["order_status"] != "新开"
        or h["is_deleted"] != "0"
        or h["record_status"] is not None
        or h["prescription_status"] is not None
    ):
        return "rx_pending", "unverified_status", stamp
    ids = [i["prescription_item_id"] for i in items]
    if (
        not ids
        or not all((v or "").strip() for v in ids)
        or len(set(ids)) != len(ids)
        or any(
            i["record_status"] is not None
            or i["is_deleted"] != "0"
            or not any((i[k] or "").strip() for k in ("generic_name", "brand_name"))
            for i in items
        )
    ):
        return "rx_pending", "incomplete_or_inactive_items", stamp
    if owner:
        if owner[1] == pin:
            return "unchanged", "verified", stamp
        return "rx_pending", "changed_group", stamp
    expected = [[dict(row, institute_id=key[0]) for row in part] for part in (heads, items)]
    _insert(q, HEADER, expected[0][0])
    for item in expected[1]:
        _insert(q, ITEM, item)
    after = _target(q, key)
    require(after == expected, "rx_group_readback")
    stamp = digest(after)
    q.execute(
        "INSERT INTO sync_material.rx_owner VALUES(%s,%s,%s,%s,%s,%s,%s,false,%s)",
        (*key, native_hash, pin, stamp, job_id),
    )
    return "inserted", "verified", stamp


def _run(q, src, cases, policy, job_id):
    counts = dict.fromkeys(
        (
            "catalog_roster",
            "rx_missing_binding",
            "rx_pending",
            "rx_items",
            "fetched",
            "inserted",
            "unchanged",
            "rx_excluded",
            "rx_withdrawn",
        ),
        0,
    )
    counts["catalog_roster"] = len(cases)
    bindings = {}
    for case in sorted(cases):
        native = (policy.clinical_institute, *case[1:])
        src.execute(
            f"SELECT DISTINCT institute_id,patient_id,visit_id "
            f"FROM cache.clinical_patient_visit_cache_data WHERE {CASE}",
            native,
        )
        if case[0] == policy.business_institute and src.fetchall() == [native]:
            bindings[case] = native
    conflicts = dual._binding_conflicts(q, cases, bindings)
    for case in sorted(cases):
        if case not in bindings or case in conflicts:
            counts["rx_missing_binding"] += 1
            q.execute(
                "INSERT INTO sync_material.rx_action VALUES(%s,%s,%s,'rx_missing_binding',"
                "'unresolved_visit',NULL)",
                (job_id, digest(case), digest(None)),
            )
            continue
        native = bindings[case]
        groups = _groups(src, native)
        q.execute(
            f"SELECT prescription_id FROM sync_material.rx_owner WHERE {CASE} AND NOT withdrawn",
            case,
        )
        for (pid,) in q.fetchall():
            groups.setdefault(pid, ([], []))
        for pid, (heads, items) in groups.items():
            counts["fetched"] += len(heads)
            key = (*case, pid)
            pin = digest([native, heads, items])
            action, reason, stamp = _apply(q, job_id, key, digest(native), pin, heads, items)
            counts[action] += 1
            if action == "inserted":
                counts["rx_items"] += len(items)
            q.execute(
                "INSERT INTO sync_material.rx_action VALUES(%s,%s,%s,%s,%s,%s)",
                (job_id, digest(key), pin, action, reason, stamp),
            )
    return counts


def followup_rx(job, files, binding):
    from medqc_ingest.surgery_standard_single import _endpoint

    request = job["request"]
    plan = request["daily_dual_evidence"]
    day = date.fromisoformat(request["start_date"])
    source = binding.source
    policy = files.visit_index
    clinical_source_database(source)
    if policy.target == "formal":
        _endpoint(binding.ingest, "ingest")
        _endpoint(binding.cdm, "cdm")
        require(binding.cdm.user == "medqc_sync" and source.database == "clinical_data", "rx_scope")
        source = replace(source, user=files.rx_source_user, password_file=files.rx_password_file)
    else:
        require_isolated_target(binding.cdm, "cdm")
        require_isolated_target(binding.ingest, "ingest")
        require(source.database != "clinical_data", "rx_synthetic_only")
    cases, *_ = dual._published_roster(
        binding, day, plan["dependencies"], {}, trial=True, discharge_anchors={}
    )
    job_id = job["job_id"]
    with locked_snapshot(
        binding.cdm, "cdm", [("clinical:discharge_rx", False)], readonly=False
    ) as q:
        q.execute("SELECT counts FROM sync_material.rx_run WHERE job_id=%s", (job_id,))
        prior = q.fetchone()
        if prior:
            counts = prior[0]
        else:
            with (
                closing(
                    _connect(source, ErrorKind.SOURCE_CONNECT, "rx_source", readonly=True)
                ) as conn,
                conn.cursor() as src,
            ):
                src.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                src.execute("SET LOCAL TIME ZONE 'UTC'")
                src.execute("SET LOCAL statement_timeout='30s'")
                src.execute(
                    "SELECT current_database(),current_user,current_setting('is_superuser')"
                )
                db, user, admin = src.fetchone()
                require(
                    db == source.database
                    and user == source.user
                    and (policy.target != "formal" or admin == "off"),
                    "rx_source_identity",
                )
                counts = _run(q, src, cases, policy, job_id)
            q.execute(
                "INSERT INTO sync_material.rx_run(job_id,source_day,observation,approval_ref,"
                "evidence,counts) VALUES(%s,%s,%s,%s,%s,%s)",
                (
                    job_id,
                    day,
                    plan["observation"],
                    files.rx_approval_ref,
                    canonical_json(plan),
                    canonical_json(counts),
                ),
            )
    return {
        "counts": counts,
        "source_limited": bool(counts["rx_pending"] or counts["rx_missing_binding"]),
    }
