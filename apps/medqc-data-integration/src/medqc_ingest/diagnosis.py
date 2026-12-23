"""诊断四键不变。整批分组后，在原抽取事务及接口锁内裁决。"""

from collections import Counter, defaultdict

from .domain import (
    ErrorKind,
    IngestError,
    _project_value,
    build_records,
    canonical_json,
    normalize,
    project_record,
    sha256_hex,
)

NAME = "web.diagnosis"
CLOCKS = ("diagnosis_updatetime", "last_modified_datetime", "update_time")
COUNTS = (
    "diag_unique",
    "diag_repeat",
    "diag_duplicate_keys",
    "diag_invalid",
    "diag_older",
    "diag_tie",
    "diag_unknown",
    "diag_clock_only",
    "diag_changed",
    "diag_related",
    "diag_target",
    "diag_insert",
    "diag_update",
    "diag_visits",
    "diag_added_visits",
    "diag_changed_visits",
    "diag_ms",
)


def visit(payload):
    return canonical_json([payload[k] for k in ("institute_id", "patient_id", "visit_id")])


def clocks(payload):
    return tuple(_project_value(payload[k], "datetime") for k in CLOCKS)


def conflict(previous, incoming):
    """两项源修改证据须同时推进，第三项只作反证。"""
    if previous == incoming:
        return None
    a, b = clocks(previous), clocks(incoming)
    if None in a[:2] or None in b[:2] or (a[2] is None) != (b[2] is None):
        return "diag_unknown"
    if a == b:
        return "diag_tie"
    if all(x < y for x, y in zip(a[:2], b[:2], strict=True)) and (a[2] is None or a[2] <= b[2]):
        return None
    if all(x > y for x, y in zip(a[:2], b[:2], strict=True)) and (a[2] is None or a[2] >= b[2]):
        return "diag_older"
    return "diag_unknown"


def relation(p):
    return p["diagnosis_type"], p["MainDiag_Flag"]


def changes_group(old, new):
    if old is None:
        return new["MainDiag_Flag"] not in (None, "N")
    return relation(old) != relation(new)


def affected(old, incoming):
    return {
        tuple(p[f] for f in ("institute_id", "patient_id", "visit_id"))
        for k, p in incoming.items()
        if changes_group(old.get(k), p)
    }


def related_holds(old, incoming, blocked):
    """仅比较同次住院、相同原始类别。绝不按住院强制唯一，也不替源端修复历史异常。"""
    changes = defaultdict(dict)
    for k, p in incoming.items():
        if changes_group(old.get(k), p):
            changes[visit(p)][k] = p
    previous = defaultdict(Counter)
    for p in old.values():
        if p["MainDiag_Flag"] == "Y":
            previous[visit(p)][p["diagnosis_type"]] += 1
    held = set()
    for v, entries in changes.items():
        counts = previous[v].copy()
        moved = set()
        invalid = v in blocked
        touched = set()
        for k, p in entries.items():
            before = old.get(k)
            kind, flag = relation(p)
            if before:
                group, was = relation(before)
                if was == "Y":
                    counts[group] -= 1
                    touched.add(group)
                if flag == "Y" and was != "Y" and kind == group and not previous[v][kind]:
                    # 已有非主单独升主，不能假定历史主诊断已消失。
                    invalid = True
                if was == "Y" and flag == "N" and group != kind:
                    moved.add((group, kind))
            if flag == "Y":
                counts[kind] += 1
                touched.add(kind)
        # 两条同组文书一起转类并交换主次，目标必须只有一个主键标志。
        transferred = {
            old[k]["diagnosis_type"]
            for k, p in entries.items()
            if k in old
            and old[k]["MainDiag_Flag"] == "N"
            and p["MainDiag_Flag"] == "Y"
            and (old[k]["diagnosis_type"], p["diagnosis_type"]) in moved
            and counts[p["diagnosis_type"]] == 1
        }
        for kind in touched:
            if (
                counts[kind] > 1
                or previous[v][kind] > 1
                or (previous[v][kind] == 1 and not counts[kind] and kind not in transferred)
            ):
                invalid = True
        if invalid:
            held.update(entries)
    return held


def visit_arrays(cases):
    return tuple(list(v) for v in zip(*cases, strict=True))


class DiagnosisBatch:
    def __init__(self):
        self.groups = defaultdict(dict)
        self.freq = Counter()
        self.errors = {}
        self.invalid_visits = set()

    def add(self, spec, columns, rows):
        for row in rows:
            try:
                (record,) = build_records(columns, [row], spec.key_fields)
            except IngestError as exc:
                if exc.kind != ErrorKind.KEY or not exc.location.startswith("missing_key:"):
                    raise
                payload = dict(zip(columns, map(normalize, row), strict=True))
                digest = sha256_hex(canonical_json(payload))
                key = sha256_hex("invalid:" + digest)
                self.freq[key, digest] += 1
                self.errors[key] = "diag_invalid"
                self.invalid_visits.add(visit(payload))
                continue
            key = record.source_key_hash
            self.freq[key, record.row_hash] += 1
            self.groups[key][record.row_hash] = record

    def choose(self, spec, repo, batch, schema, counts, now):
        old = {}
        if repo and self.groups:
            with repo._data.cursor() as q:
                q.execute(
                    "SELECT source_key_hash,payload,schema_hash FROM cache_raw.source_record "
                    "WHERE interface_name=%s AND source_key_hash=ANY(%s) FOR UPDATE",
                    (NAME, list(self.groups)),
                )
                for key, payload, previous_schema in q:
                    if previous_schema != schema:
                        raise IngestError(ErrorKind.SCHEMA, "diagnosis_schema")
                    old[key] = payload
                # 旧键的归属缺失或篡改不能借 Raw 更新触发器自动修复。
                if old:
                    q.execute(
                        "SELECT DISTINCT r.source_key_hash FROM cache_raw.source_record r "
                        "JOIN sync_delivery.route t ON t.interface_name=r.interface_name "
                        "AND t.active "
                        "LEFT JOIN sync_delivery.key_owner a ON a.interface_name=t.interface_name "
                        "AND a.mapping_hash=t.mapping_hash AND a.source_key_hash=r.source_key_hash "
                        "WHERE r.interface_name=%s AND r.source_key_hash=ANY(%s) "
                        "AND a.key_hash IS DISTINCT FROM "
                        "sync_delivery.target_key_hash(r.payload,%s)",
                        (NAME, list(old), list(spec.key_fields)),
                    )
                    self.errors.update({k: "diag_target" for (k,) in q.fetchall()})
        counts["diag_unique"] = len(self.groups)
        counts["diag_repeat"] = sum(v - 1 for v in self.freq.values())
        counts["diag_duplicate_keys"] = len(self.groups) - sum(
            count == 1 and key in self.groups and len(self.groups[key]) == 1
            for (key, _), count in self.freq.items()
        )
        chosen = {}
        for key, group in self.groups.items():
            candidates = list(group.values())
            try:
                for r in candidates:
                    project_record(spec, r.payload, now)
                if len(candidates) > 1:
                    if any(None in clocks(r.payload)[:2] for r in candidates):
                        self.errors[key] = "diag_unknown"
                        continue
                    candidates.sort(key=lambda r: clocks(r.payload)[0])
                chain = [r.payload for r in candidates]
                for first, second in zip(chain, chain[1:], strict=False):
                    reason = conflict(first, second)
                    if reason:
                        self.errors[key] = reason
                        break
                if key not in self.errors and key in old:
                    reason = conflict(old[key], chain[-1])
                    if reason:
                        self.errors[key] = reason
            except IngestError as exc:
                if exc.location not in {
                    "invalid_datetime",
                    "datetime_precision_missing",
                    "invalid_date",
                    "abnormal_clinical_date",
                }:
                    raise
                self.errors[key] = "diag_invalid"
            if key not in self.errors:
                chosen[key] = candidates[-1]
        blocked = self.invalid_visits | {
            visit(next(iter(group.values())).payload)
            for k, group in self.groups.items()
            if k in self.errors
        }
        incoming = {k: r.payload for k, r in chosen.items()}
        cases = affected(old, incoming)
        if repo and cases:
            # 接口抽取锁仍持有。只需补齐未返回的原主诊断，按住院集合一次查询。
            with repo._data.cursor() as q:
                q.execute(
                    "SELECT r.source_key_hash,r.payload FROM cache_raw.source_record r "
                    "JOIN unnest(%s::text[],%s::text[],%s::text[]) v(i,p,d) ON "
                    "(r.payload->>'institute_id',r.payload->>'patient_id',r.payload->>'visit_id')"
                    "=(v.i,v.p,v.d) WHERE r.interface_name='web.diagnosis' "
                    "AND r.payload->>'MainDiag_Flag'='Y' FOR UPDATE OF r",
                    visit_arrays(cases),
                )
                old.update(q.fetchall())
        self.errors.update(dict.fromkeys(related_holds(old, incoming, blocked), "diag_related"))
        added, edited, accepted = set(), set(), []
        for key, r in chosen.items():
            p = r.payload
            case = visit(p)
            before = old.get(key)
            if key in self.errors:
                continue
            if before is None:
                added.add(case)
            elif before != p:
                changed = any(before[k] != p[k] for k in p if k not in CLOCKS)
                metric = "diag_changed" if changed else "diag_clock_only"
                counts[metric] = counts.get(metric, 0) + 1
                if changed:
                    edited.add(case)
            accepted.append(r)
        counts.update(
            diag_added_visits=len(added),
            diag_changed_visits=len(edited),
            diag_visits=len({visit(r.payload) for r in accepted}),
        )
        if self.errors:
            counts.update(Counter(self.errors.values()))
            counts["review_keys"] = len(self.errors)
            counts["review_rows"] = 0
            for (key, digest), n in self.freq.items():
                if key in self.errors:
                    counts["review_rows"] += n
                    if repo:
                        repo.record_review(batch, NAME, key, digest, self.errors[key], n)
        return accepted


def target_checks(read, target, audit, spec, rows, source, mapping, activation, queue):
    """同一目标事务锁定已有行。以原回执对应的不可变投影核实归属。"""
    if not rows:
        return {}, set()
    keys = [r[1] for r in rows]
    pk = spec.publish.primary_key
    columns = spec.publish.target_columns
    if tuple(pk) != ("institute_id", "patient_id", "visit_id", "diagnosis_id"):
        raise IngestError(ErrorKind.PUBLISH_CONTRACT, "diagnosis_identity")
    index = {}
    for _, key, payload, done, *_ in rows:
        p = project_record(spec, payload, done)
        identity = tuple(p[k] for k in pk)
        index[identity] = key
    invalid = set()
    receipts, existing, prior = {}, {}, {}
    with target.cursor() as c, read.cursor() as q:
        c.execute(
            "SELECT source_key_hash,generation,mapping_hash,activation,target_key_hash "
            "FROM sync_delivery.receipt WHERE source_epoch=%s AND interface_name=%s "
            "AND source_key_hash=ANY(%s) FOR UPDATE",
            (source, NAME, keys),
        )
        for key, gen, digest, version, dest in c.fetchall():
            receipts[key] = gen
            if (digest, version, dest) != (mapping, activation, key):
                invalid.add(key)
        if receipts:
            c.execute(
                "SELECT DISTINCT i.source_key_hash,i.generation "
                "FROM sync_delivery.operation_item i "
                "JOIN sync_delivery.operation o USING(operation_id) "
                "WHERE o.source_epoch=%s AND o.interface_name=%s AND o.mapping_hash=%s "
                "AND i.generation=ANY(%s)",
                (source, NAME, mapping, list(receipts.values())),
            )
            proven = set(c.fetchall())
            invalid.update(k for k, g in receipts.items() if (k, g) not in proven)
        q.execute(
            "SELECT source_key_hash,generation,payload,completed_at FROM sync_delivery.revision "
            "WHERE interface_name=%s AND generation=ANY(%s)",
            (NAME, list(receipts.values())),
        )
        for key, gen, payload, done in q.fetchall():
            if receipts.get(key) == gen:
                prior[key] = (payload, project_record(spec, payload, done))
        q.execute(
            "SELECT a.source_key_hash FROM sync_delivery.key_owner a "
            "JOIN sync_delivery.current_revision v USING(interface_name,source_key_hash) "
            "JOIN sync_delivery.revision r ON r.generation=v.generation "
            "JOIN sync_delivery.key_contract k ON k.interface_name=a.interface_name "
            "AND k.mapping_hash=a.mapping_hash "
            "WHERE a.interface_name=%s AND a.mapping_hash=%s AND a.source_key_hash=ANY(%s) "
            "AND a.key_hash=sync_delivery.target_key_hash(r.payload,k.source_fields) "
            "AND NOT EXISTS (SELECT 1 FROM sync_delivery.key_owner b WHERE "
            "b.interface_name=a.interface_name AND b.mapping_hash=a.mapping_hash AND "
            "b.key_hash=a.key_hash AND b.source_key_hash<>a.source_key_hash)",
            (NAME, queue, keys),
        )
        invalid.update(set(keys) - {x[0] for x in q.fetchall()})
        # 投影列来自已验证合同。按键批量加锁，避免逐条回查。
        names = ",".join('d."' + k + '"' for k in columns)
        c.execute(
            f"SELECT {names} FROM cdm.diagnosis d JOIN "
            "unnest(%s::text[],%s::text[],%s::text[],%s::text[]) "
            "AS k(institute_id,patient_id,visit_id,diagnosis_id) "
            "USING(institute_id,patient_id,visit_id,diagnosis_id) FOR UPDATE OF d",
            tuple(list(v) for v in zip(*index, strict=True)),
        )
        for row in c.fetchall():
            values = dict(zip(columns, row, strict=True))
            existing[index[tuple(values[k] for k in pk)]] = values
    for gen, key, payload, *_ in rows:
        if key not in receipts:
            if key in existing:
                invalid.add(key)
        elif (
            key not in prior
            or existing.get(key) != prior[key][1]
            or gen < receipts[key]
            or conflict(prior[key][0], payload)
        ):
            invalid.add(key)
    blocked = {visit(r[2]) for r in rows if r[1] in invalid}
    old = {k: v[0] for k, v in prior.items()}
    incoming = {r[1]: r[2] for r in rows if r[1] not in invalid}
    cases = affected(old, incoming)
    if cases:
        with target.cursor() as c:
            c.execute(
                "SELECT d.institute_id,d.patient_id,d.visit_id,d.diagnosis_id,d.diagnosis_type "
                "FROM cdm.diagnosis d JOIN unnest(%s::text[],%s::text[],%s::text[]) "
                "v(institute_id,patient_id,visit_id) USING(institute_id,patient_id,visit_id) "
                "WHERE d.main_diag_flag='Y' FOR UPDATE OF d",
                visit_arrays(cases),
            )
            for i, p, v, k, kind in c.fetchall():
                identity = (i, p, v, k)
                if identity not in index:
                    old[identity] = dict(
                        zip(pk, identity, strict=True), diagnosis_type=kind, MainDiag_Flag="Y"
                    )
    related = related_holds(old, incoming, blocked)
    held = {}
    for _, key, _, _, batch, digest, _ in rows:
        if key in invalid:
            reason = "diag_target"
        elif key in related:
            reason = "diag_related"
        else:
            continue
        held[key] = reason
        with audit._publish_data.cursor() as q:
            q.execute(
                "INSERT INTO cache_raw.replay_review VALUES (%s,%s,%s,%s,%s,1) "
                "ON CONFLICT DO NOTHING",
                (batch, NAME, key, digest, reason),
            )
    return held, set(existing)
