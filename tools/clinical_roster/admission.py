"""在院试评专用的入院章节和诊断子项，不读病案首页。"""

from collections import defaultdict
from datetime import datetime
from psycopg2.extras import Json, execute_values

TABLE = "admission_record"
DX = "admission_record_diagnosis"
TCM = "admission_record_tcm_diagnosis"
SECTIONS = {
    "chief_complaint": "主诉",
    "history_of_present_illness": "现病史",
    "past_history": "既往史",
    "personal_history": "个人史",
    "marital_delivery_history": "婚育史",
    "menstrual_history": "月经史",
    "family_history": "家族史",
    "allergy_history": "过敏史",
    "drug_allergy_history": "药物过敏史",
    "food_allergy_history": "食物过敏史",
    "vaccination_history": "接种史",
    "checkup": "体格检查",
    "checkup_special": "专科检查",
    "assist_exam": "辅助检查",
}
KEY = ("institute_id", "patient_id", "visit_id", "document_id")
FIELDS = {
    "diagnosis_type",
    "diagnosis_no",
    "diagnosis_main",
    "diagnosis_name",
    "diagnosis_code",
    "diagnosis_source",
    "tcm_diagnosis_disease",
    "tcm_diagnosis_code",
    "last_modified_time",
    "record_status",
    "document_status",
}


def assemble(data, old):
    sections = {}
    for k in SECTIONS:
        text = data.get(k)
        if text is not None and not isinstance(text, str):
            return None, "invalid_section"
        if text and text.strip():
            sections[k] = text
    if data.get("document_status") != "有效" and not sections:
        return None, "unverified_admission"
    if old and old["projection"].get("sections", {}).keys() - sections.keys():
        return None, "section_loss"
    raw = data.get("record_content")
    if raw is not None and not isinstance(raw, str):
        return None, "invalid_source_value"
    original = bool(raw and raw.strip())
    if (
        not original
        and old
        and old["projection"].get("content_origin", "original") == "original"
    ):
        return None, "original_loss"
    if not original:
        data["record_content"] = "\n".join(
            f"{SECTIONS[k]}：{text}" for k, text in sections.items()
        )
    return dict(
        sections=sections,
        content_origin="original" if original else "structured",
        document_status=data.get("document_status"),
        record_status=data.get("record_status"),
        review_verified=False,
    ), None


def install(q):
    # 仅独立库。旧表同一次住院只有一行，升级不改行内容。
    q.execute("""SELECT conname,array_agg(a.attname::text ORDER BY p.n)
       FROM pg_constraint c CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY p(id,n)
       JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=p.id
       WHERE c.conrelid='cdm.admission_record'::regclass AND c.contype='p' GROUP BY conname""")
    row = q.fetchone()
    if row == ("admission_record_pkey", list(KEY[:3])):
        q.execute("""ALTER TABLE cdm.admission_record DROP CONSTRAINT admission_record_pkey,
            ADD PRIMARY KEY(institute_id,patient_id,visit_id,document_id)""")
    elif not row or row[1] != list(KEY):
        raise ValueError("admission_key_contract")
    q.execute("""CREATE TABLE IF NOT EXISTS ward.diagnosis_item(
       k text[] primary key, native text[] not null, accepted jsonb, problem text)""")


def read(q, tables, scope, columns):
    children = defaultdict(list)
    for table in sorted(set(tables)):
        if table not in {DX, TCM}:
            raise ValueError("diagnosis_table")
        cols = columns(q, table)
        required = {*KEY, "diagnosis_id", "is_deleted", "diagnosis_type"}
        if (
            not required <= cols
            or not (
                {"diagnosis_name"}
                if table == DX
                else {"diagnosis_name", "tcm_diagnosis_disease"}
            )
            & cols
        ):
            raise ValueError("diagnosis_contract")
        names = sorted(required | (cols & FIELDS))
        args = tuple(map(list, zip(*scope))) if scope else ([], [], [])
        q.execute(
            f"""SELECT to_jsonb(x) FROM (SELECT {",".join(names)} FROM public.{table}
          JOIN unnest(%s::text[],%s::text[],%s::text[]) s(institute_id,patient_id,visit_id)
          USING(institute_id,patient_id,visit_id)) x""",
            args,
        )
        for (data,) in q:
            doc, dx = data["document_id"], data["diagnosis_id"]
            if not all(
                isinstance(x, (int, str)) and not isinstance(x, bool) and str(x).strip()
                for x in (doc, dx)
            ):
                continue
            children[table, data["institute_id"], str(doc), str(dx)].append(data)
    return children


def order(row):
    no = str(row.get("diagnosis_no", ""))
    return (
        row["source_table"],
        str(row["diagnosis_type"]),
        int(no) if no.isascii() and no.isdigit() and len(no) < 12 else 10**12,
        str(row["diagnosis_id"]),
    )


def reconcile(q, batch, items, children, now, scope, instant):
    # 父项必须是本轮已通过核验的同一文书。子项独立审计，不修改入院正文或父项时钟。
    parents = {}
    for n, reason, event, t in items:
        if t == TABLE and not reason and event:
            event["projection"]["diagnoses"] = []
            parents[(*n, event["key"])] = event
    q.execute("select k,native,accepted,problem from ward.diagnosis_item")
    prior = {tuple(k): (tuple(n), a, p) for k, n, a, p in q}
    updates = []
    history = []
    held = 0
    for key in sorted(prior.keys() | children.keys()):
        table, org, doc, dx = key
        found = children.get(key, [])
        data = found[0] if found else {}
        owner = tuple(data.get(k) for k in KEY[:3])
        n, accepted, previous = prior.get(key, (owner, None, None))
        accepted_seen = accepted.pop("observed_at", None) if accepted else None
        if not found and n not in scope:
            continue
        parent = parents.get((*n, doc))
        reason = None
        if previous in {"duplicate_diagnosis", "deletion_review", "lifecycle_review"}:
            reason = previous
        elif not found:
            reason = "source_missing"
        elif len(found) != 1:
            reason = "duplicate_diagnosis"
        elif owner != n:
            reason = "source_owner_drift"
        elif not parent:
            reason = "no_verified_parent"
        elif str(data["is_deleted"]).lower() not in ("false", "0"):
            reason = "deletion_review"
        elif any(
            data.get(f) not in (None, "", "有效", "Save")
            for f in ("record_status", "document_status")
        ):
            reason = "lifecycle_review"
        elif table == DX and data["diagnosis_type"] not in ("初步诊断", "入院诊断"):
            reason = "diagnosis_type_review"
        elif not any(
            isinstance(data.get(f), str) and data[f].strip()
            for f in ("diagnosis_name", "tcm_diagnosis_disease")
        ):
            reason = "blank_diagnosis"
        else:
            try:
                stamp = instant(data.get("last_modified_time"))
                old = instant(accepted.get("last_modified_time")) if accepted else None
                if stamp and datetime.fromisoformat(stamp) > now:
                    reason = "future_metadata"
                elif (accepted and accepted != data) or previous in (
                    "source_missing",
                    "deletion_review",
                    "lifecycle_review",
                    "clock_not_advanced",
                ):
                    if (
                        not old
                        or not stamp
                        or datetime.fromisoformat(stamp) <= datetime.fromisoformat(old)
                    ):
                        reason = "clock_not_advanced"
            except (TypeError, ValueError, OverflowError):
                reason = "invalid_clock"
        observed = (
            accepted_seen if data == accepted and not previous else now.isoformat()
        )
        if reason:
            held += 1
        else:
            parent["projection"]["diagnoses"].append(
                dict(
                    source_table=table,
                    observed_at=observed,
                    **{
                        k: v
                        for k, v in data.items()
                        if k not in KEY and k != "is_deleted" and v is not None
                    },
                )
            )
        if key not in prior or previous != reason or (not reason and data != accepted):
            value = (
                dict(data, observed_at=observed)
                if not reason
                else (dict(accepted, observed_at=accepted_seen) if accepted else None)
            )
            updates.append((list(key), list(n), Json(value) if value else None, reason))
            history.append(
                (batch, table, list(key), Json(value) if value else None, reason)
            )
    if updates:
        execute_values(
            q,
            """INSERT INTO ward.diagnosis_item VALUES %s ON CONFLICT(k) DO UPDATE SET
            accepted=excluded.accepted,problem=excluded.problem""",
            updates,
        )
        execute_values(
            q, "INSERT INTO ward.history(batch,t,k,event,problem) VALUES %s", history
        )
    for event in parents.values():
        event["projection"]["diagnoses"].sort(key=order)
    return held, len(updates)
