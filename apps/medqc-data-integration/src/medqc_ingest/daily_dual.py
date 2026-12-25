"""日常病程双源写入规则，使用当前回执和标准行归属。"""

import re
from collections import defaultdict
from contextlib import contextmanager
from datetime import timedelta
from hashlib import sha256

from medqc_ingest import daily_dedup_preview as dedup
from medqc_ingest import daily_standard_pending as standard
from medqc_ingest import primary_store
from medqc_ingest import surgery_standard as std
from medqc_ingest.clinical_daily import require
from medqc_ingest.config import source_zone
from medqc_ingest.delivery import contract_identity
from medqc_ingest.domain import IngestError, canonical_json

KIND = standard.KIND
CACHE = "web." + KIND
OWNER = standard.OWNER
TARGET = standard.TARGET
AUDIT = "sync_material.daily_dual_outcome"
BINDING = "sync_material.daily_dual_binding"
CACHE_EVENTS = "sync_material.daily_dual_cache_event"
DELETE = ("IS_DELETED_APPROVED_HOLD",)
REVIEW_EVIDENCE = std.MEMBER_EVIDENCE_ERRORS | {
    "cache_provenance_unconfirmed",
    "clinical_ownership_unconfirmed",
    "record_time_not_comparable",
}


def last_closed_days(now):
    require(now.tzinfo is not None, "daily_clock_offset_missing")
    today = now.astimezone(source_zone("Asia/Shanghai")).date()
    return tuple(today - timedelta(days=offset) for offset in range(7, 0, -1))


def published_pair(units, day, interfaces=("web.mr", CACHE)):
    result = []
    for interface in interfaces:
        matches = [
            unit
            for unit in units
            if unit["interface_name"] == interface
            and unit["source_date"] == day
            and unit["phase"] == "publish"
        ]
        if len(matches) != 1:
            return None
        unit = matches[0]
        selected = unit["result"].get("selected")
        if unit["status"] != "succeeded" or type(selected) is not int or selected < 0:
            return None
        result.append(unit)
    return tuple(result)


_PUNCTUATION_FOR_REVIEW = str.maketrans("，。；：！？（）．％", ",.;:!?().%")


def _format_body(note):
    # 仅对比明确的格式等价，不删除标点或改变数值、单位、药名等文字。
    body = dedup._normalized(note)
    return body.translate(_PUNCTUATION_FOR_REVIEW) if body else None


_HISTORICAL_PUNCTUATION = str.maketrans(",;:()?!", "，；：（）？！")


def _historical_review_body(body):
    # 原对账可能截掉签名后的内容，仅用于历史待核，不能用来证实重复。
    body = re.sub(r"^查房内容[:：]\s*:?\s*", "", body or "")
    body = re.sub(r"医师签名[:：].*$", "", body, flags=re.S)
    return re.sub(r"\s+", "", body.translate(_HISTORICAL_PUNCTUATION))


def _same_id_decision(note, existing):
    if dedup._body(note) != dedup._body(existing):
        normalized = _format_body(note)
        if normalized is not None and normalized == _format_body(existing):
            return dedup.Decision("review", "same_id_normalized_body_match", existing.document_id)
        return dedup.Decision("conflict", "same_id_body_conflict", existing.document_id)
    if dedup._conflicting_time(note, existing):
        return dedup.Decision("review", "record_time_conflict", existing.document_id)
    return dedup.Decision("match", "same_id_exact", existing.document_id)


def independent_days(note, clinical, cache):
    """同前缀候选在无同号缓存、无缺时/空文同族成员时，仅对业务日唯一且正文非同文重复的当前文书返回可豁免同族集合。"""
    family = std._family(note.document_id)
    cache_ids = {n.document_id for n in cache if std._family(n.document_id) == family}
    if note.document_id in cache_ids:
        return set()
    seen = {}
    for n in (*clinical, *cache):
        if std._family(n.document_id) != family:
            continue
        body = _format_body(n)
        if not body or n.record_time is None:
            return set()
        pair = (n.record_time.date(), body)
        if seen.setdefault(n.document_id, pair) != pair:
            return set()
    if note.document_id not in seen or len(seen) < 2:
        return set()
    note_day, note_body = seen[note.document_id]
    peers = set(seen) - {note.document_id}
    if any(seen[doc][0] == note_day or seen[doc][1] == note_body for doc in peers):
        return set()
    return peers


def decide(note, clinical, cache, *, independent=()):
    """全住院逐字匹配，独立身份仅接受已验证的文书关联证据。"""
    body = dedup._body(note)
    rows = list(cache)
    same = next((row for row in rows if row.document_id == note.document_id), None)
    D = dedup.Decision
    if body is None:
        return D("review", "empty_clinical_body")
    if same is not None:
        return _same_id_decision(note, same)
    exact = [row for row in rows if dedup._body(row) == body]
    if exact:
        comparable = [row for row in exact if not dedup._conflicting_time(note, row)]
        if not comparable:
            return D("review", "record_time_conflict")
        if len(comparable) != 1:
            return D("review", "multiple_matches")
        other = comparable[0]
        if note.record_time is None or other.record_time is None:
            return D("review", "record_time_not_comparable", other.document_id)
        competitors = [
            row
            for row in clinical
            if dedup._body(row) == body and not dedup._conflicting_time(row, other)
        ]
        if len(competitors) != 1 or competitors[0].document_id != note.document_id:
            return D("review", "multiple_matches", other.document_id)
        return D("match", "cross_id_exact", other.document_id)
    normalized = _format_body(note)
    if normalized and any(_format_body(row) == normalized for row in rows):
        return D("review", "normalized_body_match")
    family = std._family(note.document_id)
    if any(
        row.document_id != note.document_id
        and std._family(row.document_id) == family
        and row.document_id not in independent
        for row in (*clinical, *rows)
    ):
        return D("review", "ambiguous_revision")
    return D("insert", "no_matching_body")


def body_sha(body):
    return sha256(body.encode("utf8")).hexdigest()


def record(q, keys, revision, epoch, action, reason, *, publication=None, counterpart=None):
    q.execute(
        f"INSERT INTO {AUDIT} ({','.join(std.KEYS)},source_epoch,source_key_hash,generation,pin,"
        "action,reason,publication,counterpart) "
        "VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb) "
        "ON CONFLICT DO NOTHING",
        (
            *keys,
            epoch,
            revision.source_key,
            revision.generation,
            revision.pin,
            action,
            reason,
            canonical_json(publication),
            canonical_json(counterpart),
        ),
    )


def read_owner(q, keys):
    q.execute(
        f"SELECT source_epoch::text,source_key_hash,generation,activation,body_sha256,row_stamp "
        f"FROM {OWNER} WHERE {std.WHERE_KEY}",
        keys,
    )
    return q.fetchone()


def bind_case(q, case, native, *, execute):
    if execute:
        q.execute(
            f"INSERT INTO {BINDING} VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (*case, *native),
        )
    existing = binding_rows(q, case, native)
    require(
        existing == [(*case, *native)] or (not execute and not existing),
        "daily_binding_conflict",
    )


def binding_rows(q, case, native):
    q.execute(
        f"SELECT * FROM {BINDING} WHERE (institute_id,patient_id,visit_id)=(%s,%s,%s) "
        "OR (native_institute_id,native_patient_id,native_visit_id)=(%s,%s,%s)",
        (*case, *native),
    )
    return q.fetchall()


def clinical_publication(iq, q, native, contract, revision):
    materials = primary_store._collect(
        iq, q, "clinical", KIND, native, contract, exact_key=revision.source_key
    )
    if not materials:
        return None
    material = materials[0]
    pub = material["publication"]
    if (pub["generation"], pub["row_hash"]) != (revision.generation, revision.pin):
        return None
    require(tuple(material["native_key"][:3]) == native, "daily_material_binding")
    return material


def read_identity(q, case, records):
    """只有两端都匹配当前冻结 pin 的关系才属于本次判定。"""
    q.execute(
        "SELECT document_id,pin,other_document_id,other_pin,relation "
        "FROM sync_material.daily_dual_identity "
        "WHERE institute_id=%s AND patient_id=%s AND visit_id=%s",
        case,
    )
    independent, predecessors, successors = defaultdict(set), defaultdict(set), defaultdict(set)
    for doc, pin, other, other_pin, relation in q.fetchall():
        if (
            doc not in records
            or records[doc][0].pin != pin
            or other not in records
            or records[other][0].pin != other_pin
        ):
            continue
        if relation == "independent":
            independent[doc].add(other)
            independent[other].add(doc)
        else:
            predecessors[doc].add(other)
            successors[other].add(doc)
    return independent, predecessors, successors


def _replacement_ancestors(document, predecessors, successors, independent):
    ancestors = set()
    pending = [(document, old) for old in predecessors[document]]
    while pending:
        new, old = pending.pop()
        if old == document or successors[old] != {new} or old in independent[new]:
            return None
        if old not in ancestors:
            ancestors.add(old)
            pending.extend((old, earlier) for earlier in predecessors[old])
    return ancestors


def write_row(q, keys, values, pub, *, execute, expected_stamp):
    existing = expected_stamp is not None
    if not execute:
        return "would_update" if existing else "would_insert"
    if existing:
        q.execute(
            f"UPDATE {TARGET} s SET "
            + ",".join(col + "=%s" for col in standard.FIELDS)
            + " WHERE "
            + std.WHERE_KEY
            + f" AND {std.STAMP}=%s RETURNING document_id",
            (*values, *keys, expected_stamp),
        )
        require(q.fetchone() == (keys[3],), "daily_dual_update_guard")
    else:
        columns = (*std.KEYS, *standard.FIELDS)
        q.execute(
            f"INSERT INTO {TARGET} ({','.join(columns)}) VALUES("
            + ",".join(["%s"] * len(columns))
            + ")",
            (*keys, *values),
        )
    actual = standard._standard_row(q, keys)
    require(actual is not None and actual[:-1] == values, "daily_dual_row_readback")
    owner = (
        pub["source_epoch"],
        pub["source_key_hash"],
        pub["generation"],
        pub["activation"],
        body_sha(values[0]),
        actual[-1],
    )
    owner_conflict = (
        f"ON CONFLICT ({','.join(std.KEYS)}) DO UPDATE SET "
        "generation=excluded.generation,activation=excluded.activation,"
        "body_sha256=excluded.body_sha256,row_stamp=excluded.row_stamp"
        if existing
        else ""
    )
    q.execute(
        f"INSERT INTO {OWNER} ({','.join(std.KEYS)},source_epoch,source_key_hash,generation,"
        "activation,body_sha256,row_stamp) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) " + owner_conflict,
        (*keys, *owner),
    )
    require(read_owner(q, keys) == owner, "daily_dual_owner_readback")
    return "updated" if existing else "inserted"


def withdraw(q, keys, owner):
    q.execute(
        f"DELETE FROM {TARGET} s WHERE {std.WHERE_KEY} AND {std.STAMP}=%s RETURNING document_id",
        (*keys, owner[-1]),
    )
    require(q.fetchone() == (keys[3],), "daily_dual_withdraw_guard")
    q.execute(
        f"DELETE FROM {OWNER} WHERE {std.WHERE_KEY} AND row_stamp=%s RETURNING document_id",
        (*keys, owner[-1]),
    )
    require(q.fetchone() == (keys[3],), "daily_dual_withdraw_owner")
    require(standard._standard_row(q, keys) is None, "daily_dual_withdraw_readback")


def _replacement_rows(q, keys, replaces, records, epoch):
    pending = {}
    for old in sorted(replaces):
        old_keys = (*keys[:3], old)
        revision = records[old][0]
        row, owner = standard._standard_row(q, old_keys), read_owner(q, old_keys)
        if row is None and owner is None:
            q.execute(
                f"SELECT 1 FROM {AUDIT} WHERE source_epoch=%s AND source_key_hash=%s "
                "AND generation=%s AND action='replaced_by' LIMIT 1",
                (epoch, revision.source_key, revision.generation),
            )
            if q.fetchone() is None:
                pending[old_keys] = None
            continue
        if (
            row is None
            or owner is None
            or owner[:3] != (epoch, revision.source_key, revision.generation)
            or owner[-1] != row[-1]
        ):
            return {}, old
        pending[old_keys] = owner
    return pending, None


def _finish_replacements(q, replacements, records, epoch, successor, publication, *, execute):
    result = {
        "replacement_withdrawn" if execute else "would_withdraw_replacements": sum(
            owner is not None for owner in replacements.values()
        ),
        "documents": [],
    }
    for old_keys, old_owner in replacements.items():
        old = records[old_keys[3]][0]
        result["documents"].append(
            {
                "document_id": old_keys[3],
                "source_key_hash": old.source_key,
                "generation": old.generation,
            }
        )
        if execute:
            if old_owner is not None:
                withdraw(q, old_keys, old_owner)
            # 旧行尚未落库时也登记替换屏障，后续从同一冻结版本补缺不能复活旧版。
            record(
                q,
                old_keys,
                old,
                epoch,
                "replaced_by",
                "verified_replacement",
                counterpart={"document_id": successor, "publication": publication},
            )
    return result


def _known_clinical_row(iq, q, keys, native, contract, records, owner, epoch):
    if keys[3] not in records:
        return False
    revision = records[keys[3]][0]
    row = standard._standard_row(q, keys)
    if (
        row is None
        or owner[:3] != (epoch, revision.source_key, revision.generation)
        or owner[-1] != row[-1]
        or not row[0]
        or owner[4] != body_sha(row[0])
    ):
        return False
    material = clinical_publication(iq, q, native, contract, revision)
    return (
        material is not None
        and owner[3] == material["publication"]["activation"]
        and row[:-1] == standard._values(material)
    )


def _cache_candidates(iq, q, keys, native, contract, records, epoch, note, target, independent):
    """先核来源，再把候选交给跨源比对。"""
    cache, publications = {}, {}
    body = dedup._body(note)
    normalized = _format_body(note)
    family = std._family(note.document_id)
    for other in target.values():
        same_id = other.document_id == note.document_id
        same_body = dedup._body(other) == body or (
            normalized is not None and _format_body(other) == normalized
        )
        same_family = std._family(other.document_id) == family
        if not (same_id or same_body or same_family):
            continue
        other_keys = (*keys[:3], other.document_id)
        owner = read_owner(q, other_keys)
        try:
            if owner is not None:
                require(
                    _known_clinical_row(iq, q, other_keys, native, contract, records, owner, epoch),
                    "clinical_ownership_unconfirmed",
                )
                if same_body and other.document_id not in independent:
                    return {}, {}, ("clinical_identity_unconfirmed", other.document_id)
                continue
            publications[other.document_id] = dedup._cache_receipt(
                iq,
                q,
                keys[:3],
                contract,
                other,
                cross_id=False,
            )
        except IngestError as error:
            if error.location not in REVIEW_EVIDENCE:
                raise
            return {}, {}, (error.location, other.document_id)
        cache[other.document_id] = other
        if same_id:
            # 同号的已核回执可以直接判定，不受异号候选影响。
            return {other.document_id: other}, publications, None
    return cache, publications, None


def _current_result(
    iq,
    q,
    keys,
    native,
    contract,
    records,
    revision,
    notes,
    epoch,
    execute,
    *,
    historical_format_review,
    independent_dates=False,
):
    row, owner = standard._standard_row(q, keys), read_owner(q, keys)
    if owner and (
        owner[:2] != (epoch, revision.source_key)
        or owner[2] > revision.generation
        or row is None
        or owner[-1] != row[-1]
    ):
        return "review", "ownership_changed", None, None
    q.execute(
        f"SELECT max(generation) FROM {AUDIT} WHERE source_epoch=%s AND source_key_hash=%s "
        "AND action IN ('withdrawn','held_withdrawn','replaced_by')",
        (epoch, revision.source_key),
    )
    (floor,) = q.fetchone()
    if revision.action != "USABLE":
        if revision.reasons != DELETE:
            if owner and owner[2] < revision.generation:
                if execute:
                    withdraw(q, keys, owner)
                return (
                    ("held_withdrawn" if execute else "would_hold_withdraw"),
                    "lifecycle_unconfirmed",
                    None,
                    None,
                )
            return "held", "lifecycle_unconfirmed", None, None
        if owner and row:
            if execute:
                withdraw(q, keys, owner)
            return ("withdrawn" if execute else "would_withdraw"), "source_deleted", None, None
        return "excluded", "source_deleted", None, None

    if floor is not None and revision.generation <= floor:
        return "review", "current_version_retracted", None, None
    material = clinical_publication(iq, q, native, contract, revision)
    if material is None:
        return "review", "current_receipt_missing", None, None
    pub = material["publication"]
    if not material["body"] or not material["body"].strip():
        return "review", "empty_clinical_body", pub, None
    document = keys[3]
    independent, predecessors, successors = read_identity(q, keys[:3], records)
    if len(successors[document]) > 1:
        return "review", "replacement_relation_ambiguous", pub, None
    if successors[document]:
        (new_doc,) = successors[document]
        new_version = records[new_doc][0]
        if new_doc in independent[document]:
            return "review", "replacement_relation_ambiguous", pub, None
        if new_version.action == "USABLE":
            new = clinical_publication(iq, q, native, contract, new_version)
            if new and new["body"] and new["body"].strip():
                # 保存已有旧行，待新版确实可展示后在同一事务撤回。
                return "review", "replacement_pending", pub, {"document_id": new_doc}

    replaces = _replacement_ancestors(document, predecessors, successors, independent)
    if replaces is None:
        return "review", "replacement_relation_ambiguous", pub, None
    replace_rows, invalid = _replacement_rows(q, keys, replaces, records, epoch)
    if invalid:
        return "review", "replacement_ownership_unconfirmed", pub, {"document_id": invalid}
    related = independent[document] | replaces
    values = standard._values(material)
    if owner and owner[2:4] == (revision.generation, pub["activation"]):
        require(row[:-1] == values and owner[4] == body_sha(values[0]), "daily_dual_owner_body")
        if replace_rows:
            extra = _finish_replacements(
                q,
                replace_rows,
                records,
                epoch,
                document,
                pub,
                execute=execute,
            )
            if any(old_owner is not None for old_owner in replace_rows.values()):
                return (
                    ("replaced" if execute else "would_replace"),
                    "verified_replacement",
                    pub,
                    extra,
                )
        return "unchanged", "same_current_version", pub, None

    target = dedup._target_case(q, keys[:3])
    if owner:
        target.pop(keys[3])
    q.execute(
        f"SELECT counterpart->>'document_id' FROM {AUDIT} "
        "WHERE source_epoch=%s AND source_key_hash=%s "
        "AND action IN ('duplicate','deduplicated') AND generation<=%s "
        "ORDER BY generation DESC,observed_at DESC LIMIT 1",
        (epoch, revision.source_key, revision.generation),
    )
    prior = q.fetchone()
    note = next(note for note in notes if note.document_id == keys[3])
    if prior and prior[0] in target and prior[0] != keys[3]:
        other = target[prior[0]]
        if other.body != values[0]:
            try:
                cache_publication = dedup._cache_receipt(
                    iq, q, keys[:3], contract, other, cross_id=False
                )
            except IngestError as error:
                if error.location not in REVIEW_EVIDENCE:
                    raise
                return "review", error.location, pub, {"document_id": prior[0]}
            normalized = _format_body(note)
            format_match = normalized is not None and normalized == _format_body(other)
            return (
                "review" if format_match else "conflict",
                "linked_cache_normalized_body_match"
                if format_match
                else "linked_cache_body_conflict",
                pub,
                {
                    "document_id": prior[0],
                    "publication": cache_publication,
                },
            )
    for other in replaces:
        target.pop(other, None)
    # HOLD文书的前缀也只是线索。未取得独立身份之前保留待核。
    family_clues = [
        dedup.Note(doc, None, None) for doc in records if records[doc][0].action != "USABLE"
    ]
    # 同号判定有优先权；无同号时才枚举整住院异号候选。
    if document in target:
        target = {document: target[document]}
    cache, cache_publications, unconfirmed = _cache_candidates(
        iq,
        q,
        keys,
        native,
        contract,
        records,
        epoch,
        note,
        target,
        related,
    )
    if unconfirmed:
        reason, other = unconfirmed
        return "review", reason, pub, {"document_id": other}
    if independent_dates and not row and not owner and not replaces:
        # 仅补缺。所有候选兄弟均需要当前代际投递，旧身份、替代或 HOLD 留待核。
        family = {d for d in records if std._family(d) == std._family(document)}
        q.execute("SELECT document_id,other_document_id FROM sync_material.daily_dual_identity WHERE (institute_id,patient_id,visit_id)=(%s,%s,%s)",
                  keys[:3])
        if not any(family.intersection(pair) for pair in q.fetchall()):
            candidates = independent_days(note, (*notes,*family_clues), target.values())
            if candidates and all(
                clinical_publication(iq,q,native,contract,records[d][0]) for d in family-{document}
            ):
                related = related | candidates
    decision = decide(note, (*notes, *family_clues), cache.values(), independent=related)
    match = decision.matched_document_id
    counterpart = None
    if match:
        matched_row = standard._standard_row(q, (*keys[:3], match))
        counterpart = {
            "document_id": match,
            "target_row_stamp": matched_row[-1],
            "publication": cache_publications[match],
        }
    if historical_format_review and decision.reason == "same_id_body_conflict":
        historical_body = _historical_review_body(note.body)
        if historical_body and historical_body == _historical_review_body(cache[match].body):
            return "review", "historical_normalized_body_review", pub, counterpart
    if decision.action in {"match", "conflict"}:
        # Clinical自有行不能当作Caché重复。只认证当前回执并已逐值读回的Caché行。
        try:
            other_pub = cache_publications[match]
            if decision.reason == "cross_id_exact":
                other_pub = dedup._cache_receipt(
                    iq,
                    q,
                    keys[:3],
                    contract,
                    cache[match],
                    cross_id=True,
                )
        except IngestError as error:
            if error.location not in REVIEW_EVIDENCE:
                raise
            return "review", error.location, pub, counterpart
        counterpart["publication"] = other_pub
        if decision.action == "conflict":
            return "conflict", decision.reason, pub, counterpart
        if replace_rows:
            counterpart.update(
                _finish_replacements(
                    q,
                    replace_rows,
                    records,
                    epoch,
                    document,
                    pub,
                    execute=execute,
                )
            )
        if owner:
            if execute:
                withdraw(q, keys, owner)
            return (
                ("deduplicated" if execute else "would_deduplicate"),
                decision.reason,
                pub,
                counterpart,
            )
        return "duplicate", decision.reason, pub, counterpart
    if decision.action == "review":
        return decision.action, decision.reason, pub, counterpart
    q.execute(
        "SELECT 1 FROM sync_delivery.receipt WHERE interface_name=%s AND target_key_hash=%s "
        "LIMIT 1",
        (CACHE, primary_store.digest(dict(zip(std.KEYS, keys, strict=True)))),
    )
    if q.fetchone() is not None:
        return "review", "cache_receipt_conflict", pub, None
    action = write_row(
        q, keys, values, pub, execute=execute, expected_stamp=owner[-1] if owner else None
    )
    if replace_rows:
        extra = _finish_replacements(
            q,
            replace_rows,
            records,
            epoch,
            document,
            pub,
            execute=execute,
        )
        if any(old_owner is not None for old_owner in replace_rows.values()):
            return ("replaced" if execute else "would_replace"), "verified_replacement", pub, extra
        return action, decision.reason, pub, extra
    return action, decision.reason, pub, None


@contextmanager
def current_snapshot(binding, *, execute, discharge_anchor=None):
    contract = binding.contracts[KIND]
    scopes, locks = std.case_snapshot_locks(
        contract,
        [("extract:" + CACHE, True), ("extract:" + contract.spec.name, True)],
        discharge_anchor,
    )
    with (
        std.locked_snapshot(binding.ingest, "ingest", scopes, readonly=True) as iq,
        std.locked_snapshot(binding.cdm, "cdm", locks, readonly=not execute) as q,
    ):
        iq.execute("SELECT epoch::text FROM sync_delivery.identity")
        (epoch,) = iq.fetchone()
        q.execute(
            "SELECT source_epoch::text,mapping_hash,activation,bootstrap_required "
            "FROM sync_delivery.contract WHERE interface_name=%s",
            (contract.spec.name,),
        )
        active = q.fetchone()
        require(
            active
            and active[0] == epoch
            and active[1] == contract_identity(contract.spec, contract.spec.evidence_version)
            and active[3] is False,
            "daily_dual_contract_inactive",
        )
        yield iq, q, contract, epoch, active


def reconcile_member(
    binding,
    case,
    native,
    document,
    *,
    execute,
    pin=None,
    frozen=None,
    historical_format_review=False,
    discharge_anchor=None,
    independent_dates=False,
):
    """历史与队列入口共用。CDM行、归属、逐份结果同一事务提交。"""
    if independent_dates:
        from medqc_ingest.frozen_replay import require_isolated_target
        for role in ("ingest","cdm"):
            require_isolated_target(getattr(binding,role),role)
    with current_snapshot(binding, execute=execute, discharge_anchor=discharge_anchor) as (
        iq,
        q,
        contract,
        epoch,
        active,
    ):
        if discharge_anchor is not None:
            from medqc_ingest import discharge_roster

            discharge_roster.verify_anchor(iq, q, case, discharge_anchor)
        else:
            standard._case_ready(q, case, contract, active)
        try:
            bind_case(q, case, native, execute=execute)
        except IngestError as error:
            if error.location != "daily_binding_conflict":
                raise
            return {"action": "review", "reason": "binding_ambiguous"}
        records = std._current_evidence(iq, contract, native, require_complete=True)
        keys = (*case, document)
        evidence = records.get(document)
        if evidence is None and frozen is not None:
            import json
            from datetime import date

            from medqc_ingest.clinical_daily import ClinicalScope
            from medqc_ingest.domain import build_records
            from medqc_ingest.frozen_replay import ClinicalFrozenSource, FrozenRows
            from medqc_ingest.manual_members import _OfflineAudit

            source = binding.source
            scope = ClinicalScope(
                (native,),
                date.fromisoformat(frozen["day"]),
                contract.digest,
                "DAILY_V1_FROZEN_EVIDENCE",
                True,
                1,
                (source.host, source.port, source.database),
            )
            raw = FrozenRows(contract.columns, (tuple(frozen["values"]),), pin, "daily_v1")
            adapter = ClinicalFrozenSource(raw, contract, scope, _OfflineAudit())
            adapter.open()
            adapter.query(contract.spec, [scope.observation_date.isoformat()])
            (entry,) = build_records(adapter.columns, adapter.fetchmany(2), std.KEYS)
            require(
                entry.row_hash == frozen["pin"] == pin
                and tuple(entry.source_key[field] for field in std.KEYS) == (*native, document),
                "daily_dual_frozen_identity",
            )
            reasons = tuple(
                contract.lifecycle_admission(json.loads(entry.payload["source_payload"]))["reasons"]
            )
            if reasons:
                return {
                    "action": "excluded" if reasons == DELETE else "held",
                    "reason": "source_deleted" if reasons == DELETE else "lifecycle_unconfirmed",
                    "lifecycle_reasons": reasons,
                    "pin": pin,
                }
        if evidence is None or (pin is not None and evidence[0].pin != pin):
            return {"action": "review", "reason": "frozen_version_not_current"}
        revision = evidence[0]
        notes = dedup._clinical_notes(records, {})
        try:
            action, reason, pub, other = _current_result(
                iq,
                q,
                keys,
                native,
                contract,
                records,
                revision,
                notes,
                epoch,
                execute,
                historical_format_review=historical_format_review,
                independent_dates=independent_dates,
            )
        except IngestError as error:
            if error.location not in REVIEW_EVIDENCE:
                raise
            action, reason, pub, other = "review", error.location, None, None
        if (
            execute
            and action != "unchanged"
            and reason
            not in {
                "current_version_retracted",
                "replacement_pending",
            }
        ):
            record(q, keys, revision, epoch, action, reason, publication=pub, counterpart=other)
        return {
            "action": action,
            "reason": reason,
            "generation": revision.generation,
            "pin": revision.pin,
            "lifecycle_reasons": revision.reasons,
            "publication": pub,
            "counterpart": other,
            "replacement_withdrawn": (other or {}).get("replacement_withdrawn", 0),
        }


def reverse_enabled(q):
    # 初始化v1的独立迁移即启用标准表发布保护，未安装的旧目标沿用原路径。
    q.execute("SELECT to_regclass(%s) IS NOT NULL", (CACHE_EVENTS,))
    return q.fetchone()[0]


def _reverse_decision(iq, q, spec, keys, incoming, records, owned, nearby):
    doc = keys[3]
    clinical = dedup._clinical_notes(records, {})
    if doc in owned:
        same = next((note for note in clinical if note.document_id == doc), None)
        if same is None or not dedup._body(incoming):
            return dedup.Decision("conflict", "same_id_body_conflict", doc)
        return _same_id_decision(incoming, same)

    body = dedup._body(incoming)
    normalized = _format_body(incoming)
    related = [
        note
        for note in clinical
        if note.document_id in owned
        and (body and note.body == body or normalized and _format_body(note) == normalized)
    ]
    if not related:
        return dedup.Decision("review", "clinical_ownership_unconfirmed")
    # 原生Caché原文和记录时间同时参与反向唯一性判断，包括尚未处理的同住院成员。
    iq.execute(
        "SELECT payload FROM cache_raw.source_record WHERE interface_name=%s "
        "AND payload->>'institute_id'=%s AND payload->>'patient_id'=%s AND payload->>'visit_id'=%s",
        (spec.name, *keys[:3]),
    )
    cache = [
        dedup.Note(
            row["document_id"],
            row.get("record_content"),
            dedup._record_time(row.get("record_datetime"), cache=True),
            row.get("physician_sign"),
        )
        for (row,) in iq.fetchall()
    ]
    candidates = {row.document_id: row for row in cache}
    candidates.update(dedup._target_case(q, keys[:3]))
    for note in clinical:
        if note.document_id in owned:
            candidates.pop(note.document_id, None)
    candidates[doc] = incoming
    result = decide(incoming, candidates.values(), clinical)
    if result.action == "match" and result.matched_document_id not in owned:
        # 精确命中的是无归属的Clinical文书，其他自有行不能成为撤回目标。
        # 若每条相邻原文的记录时间均明确不同，Caché文书可独立落库。
        if nearby and all(
            note.body == body and dedup._conflicting_time(incoming, note) for note in nearby
        ):
            return dedup.Decision("insert", "distinct_record_times")
        return dedup.Decision("review", "unowned_clinical_match", result.matched_document_id)
    return result


def cache_before_write(
    q, ingest, spec, projected, raw, source, generation, key, operation, contract
):
    """在原Caché发布器持有目标锁、写回执前处理Clinical自有行。"""
    keys = tuple(projected[field] for field in std.KEYS)
    q.execute("SET LOCAL TIME ZONE 'UTC'")
    q.execute(
        f"SELECT document_id,source_epoch::text,source_key_hash,generation,activation,"
        f"body_sha256,row_stamp FROM {OWNER} "
        "WHERE institute_id=%s AND patient_id=%s AND visit_id=%s",
        keys[:3],
    )
    owned = {row[0]: row for row in q.fetchall()}
    if not owned:
        return True
    q.execute(
        f"SELECT native_institute_id,native_patient_id,native_visit_id FROM {BINDING} "
        "WHERE institute_id=%s AND patient_id=%s AND visit_id=%s",
        keys[:3],
    )
    native = q.fetchone()
    own_rows = dedup._target_case(q, keys[:3])
    incoming = dedup.Note(
        keys[3],
        projected["record_content"],
        dedup._record_time(raw.get("record_datetime"), cache=True),
        projected.get("physician_sign"),
    )
    candidates = [
        row
        for doc, row in own_rows.items()
        if doc in owned
        and (
            doc == keys[3] or _format_body(incoming) and _format_body(incoming) == _format_body(row)
        )
    ]
    if not candidates and keys[3] not in owned:
        return True
    from medqc_ingest.domain import advisory_lock_key

    decision = dedup.Decision(
        "review", "binding_unconfirmed", keys[3] if keys[3] in owned else None
    )
    if native is not None and contract is not None:
        q.execute(
            "SELECT pg_try_advisory_xact_lock_shared(%s)",
            (advisory_lock_key("target:" + contract.spec.name),),
        )
        require(q.fetchone()[0], "daily_dual_clinical_publish_busy")
        # 以当前冻结Clinical版本与两侧回执为准。当前源未刷新时也不会猜测替换关系。
        with std.locked_snapshot(
            ingest,
            "ingest",
            [("extract:" + CACHE, True), ("extract:" + contract.spec.name, True)],
            readonly=True,
        ) as iq:
            records = std._current_evidence(iq, contract, native, require_complete=True)
            decision = _reverse_decision(iq, q, spec, keys, incoming, records, owned, candidates)
            if decision.action == "insert":
                return True
            counterpart = owned.get(decision.matched_document_id)
            if decision.action == "match" and counterpart:
                doc, *owner = counterpart
                revision = records[doc][0]
                current = standard._standard_row(q, (*keys[:3], doc))
                material = clinical_publication(iq, q, native, contract, revision)
                if (
                    material is None
                    or current is None
                    or current[-1] != owner[-1]
                    or current[:-1] != standard._values(material)
                    or owner[:4]
                    != [
                        material["publication"][name]
                        for name in ("source_epoch", "source_key_hash", "generation", "activation")
                    ]
                    or material["body"] != projected["record_content"]
                ):
                    decision = dedup.Decision("review", "clinical_ownership_unconfirmed", doc)
                elif doc != keys[3] and keys[3] in own_rows:
                    # 已有标准行按原Caché发布器更新，不能借跨号推广覆盖另一归属。
                    decision = dedup.Decision("review", "cache_target_already_present", doc)
                else:
                    withdraw(q, (*keys[:3], doc), owner)
                    pub = material["publication"]
                    record(
                        q,
                        (*keys[:3], doc),
                        revision,
                        pub["source_epoch"],
                        "deduplicated",
                        decision.reason,
                        publication=pub,
                        counterpart={
                            "document_id": keys[3],
                            "source_key_hash": key,
                            "source_epoch": source,
                            "generation": generation,
                            "operation_id": operation,
                        },
                    )
    counterpart = owned.get(decision.matched_document_id)
    matching = decision.action == "match" and counterpart is not None
    event = {"reason": decision.reason, "document_id": decision.matched_document_id}
    if counterpart:
        event.update(
            zip(
                ("source_epoch", "source_key_hash", "generation", "activation"),
                counterpart[1:5],
                strict=True,
            )
        )
    q.execute(
        f"INSERT INTO {CACHE_EVENTS} VALUES(%s,%s,%s,%s,%s,%s::jsonb) ON CONFLICT DO NOTHING",
        (
            source,
            key,
            generation,
            operation,
            "promoted" if matching else "conflict_retained",
            canonical_json(event),
        ),
    )
    return matching


def cache_readback(q, spec, projected):
    from medqc_ingest.domain import normalize

    require(
        primary_store._target(q, spec, projected)
        == {k: normalize(v) for k, v in projected.items()},
        "daily_dual_cache_readback",
    )
