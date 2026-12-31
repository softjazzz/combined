"""在院专用只读证据。候选配置不能自行证明跨源归属。"""

from collections import Counter
from medqc_ingest.domain import canonical_json, sha256_hex


def token(value):
    return sha256_hex(canonical_json(value))


def install(q):
    q.execute("""
    CREATE TABLE IF NOT EXISTS ward.report_identity(
      t text,event_id text,owner_key text[] NOT NULL,PRIMARY KEY(t,event_id),UNIQUE(t,owner_key));
    CREATE TABLE IF NOT EXISTS ward.frame_evidence(
      batch uuid PRIMARY KEY,sha256 text NOT NULL,required text[] NOT NULL);
    CREATE TABLE IF NOT EXISTS ward.blocked_batch(
      batch uuid PRIMARY KEY,reason text NOT NULL,blocked_at timestamptz NOT NULL DEFAULT clock_timestamp());
    CREATE OR REPLACE VIEW ward.clinical_roster_v1 AS
      SELECT f.* FROM ward.frozen f WHERE NOT EXISTS
      (SELECT FROM ward.blocked_batch b WHERE b.batch=f.batch_id);
    """)
    # 旧帧仅凭配置生成，不能追认跨源证据。纯 Clinical 历史保留。
    q.execute("""
    INSERT INTO ward.blocked_batch(batch,reason)
    SELECT batch,'legacy_cache_unverified' FROM (
        SELECT batch_id AS batch,snapshot FROM ward.frozen UNION ALL
        SELECT batch,snapshot FROM ward.frames
    ) u WHERE NOT EXISTS(SELECT FROM ward.frame_evidence e WHERE e.batch=u.batch)
      AND (snapshot @> '{"rows":[{"materials":[{"source":"cache"}]}]}' OR
           snapshot @> '{"rows":[{"content_only_materials":[{"source":"cache"}]}]}' OR
           EXISTS(SELECT FROM jsonb_array_elements(snapshot->'rows') r
                  WHERE jsonb_typeof(r->'formal_host')='array'))
    ON CONFLICT DO NOTHING""")


def verify(cfg, candidates, session, now):
    if not candidates or not cfg.get("evidence"):
        return {}, {}
    spec = cfg["evidence"]
    if spec["service"] != "ward_evidence" or spec["user"] != "ward_evidence_ro":
        raise ValueError("evidence_identity")
    with session(spec, "evidence") as q:
        q.execute("""SELECT rolsuper OR rolcreaterole OR rolcreatedb OR rolbypassrls OR
           EXISTS(SELECT FROM pg_auth_members WHERE member=r.oid) OR
           EXISTS(SELECT FROM unnest(ARRAY['proof.institution','proof.host_stay','proof.report_owner',
               'sync_material.daily_dual_binding','cache.clinical_patient_visit_cache_data']) rel
               WHERE has_table_privilege(rel,'INSERT,UPDATE,DELETE,TRUNCATE')
               OR has_any_column_privilege(rel,'INSERT,UPDATE'))
           FROM pg_roles r WHERE rolname=current_user""")
        if q.fetchone() != (False,):
            raise ValueError("evidence_privileges")
        # 独立维护的同截面只读关系，不能从 verified_pairs 反向构造。
        q.execute(
            """SELECT business_institute,clinical_institute FROM proof.institution
                   WHERE valid_from<=%s AND %s<valid_until""",
            (now, now),
        )
        policies = q.fetchall()
        if len(policies) != 1 or not all(policies[0]):
            return {}, {}
        business, clinical = policies[0]
        q.execute("""SELECT institute_id,patient_id,visit_id,native_institute_id,native_patient_id,native_visit_id
                     FROM sync_material.daily_dual_binding""")
        ledger = q.fetchall()
        by_host = Counter(r[:3] for r in ledger)
        by_native = Counter(r[3:] for r in ledger)
        bound = set(ledger)
        q.execute(
            """SELECT i.institute_id,i.patient_id,i.visit_id
                     FROM cache.clinical_patient_visit_cache_data i
                     JOIN unnest(%s::text[],%s::text[]) p(patient_id,visit_id)
                     USING(patient_id,visit_id)
                     WHERE i.institute_id=%s""",
            ([h[1] for h in candidates], [h[2] for h in candidates], clinical),
        )
        indexed = set(q)
        q.execute(
            """SELECT institute_id,patient_id,visit_id FROM proof.host_stay
                     WHERE institute_id=%s""",
            (business,),
        )
        hosts = Counter(q)
        pairs = {}
        for h, n in candidates.items():
            if (
                (h[0], n[0]) != (business, clinical)
                or h[1:] != n[1:]
                or hosts[h] != 1
                or n not in indexed
            ):
                continue
            if by_host[h] or by_native[n]:
                if by_host[h] != 1 or by_native[n] != 1 or h + n not in bound:
                    continue
            pairs[h] = n
        if not pairs:
            return {}, {}
        # 同一来源事件与来源行必须双向唯一。事件号独立于住院键。
        q.execute("""SELECT interface_name,event_id,source_key_hash,institute_id,patient_id,visit_id,payload_sha256
                     FROM proof.report_owner""")
        rows = q.fetchall()
        events = Counter(r[:2] for r in rows)
        origins = Counter((r[0], r[2]) for r in rows)
        proofs = {
            (t, k): (event, (i, p, v), fp)
            for t, event, k, i, p, v, fp in rows
            if isinstance(event, str)
            and event.strip()
            and event == event.strip()
            and events[t, event] == origins[t, k] == 1
        }
        return pairs, proofs


def check_report(q, t, k, native, event):
    if not event:
        return "report_unverified"
    owner = [*k, *native]
    q.execute(
        """INSERT INTO ward.report_identity VALUES(%s,%s,%s) ON CONFLICT DO NOTHING""",
        (t, event, owner),
    )
    q.execute(
        """SELECT owner_key FROM ward.report_identity WHERE t=%s AND event_id=%s""",
        (t, event),
    )
    if q.fetchone() != (owner,):
        return "report_owner_conflict"
    return None


def invalidate(q, active):
    # 永久吊销，不回写原快照。未确认帧同样受控。
    q.execute(
        """INSERT INTO ward.blocked_batch(batch,reason)
       SELECT batch,'cross_source_evidence_lost' FROM ward.frame_evidence
       WHERE NOT required <@ %s::text[] ON CONFLICT DO NOTHING""",
        (sorted(active),),
    )
