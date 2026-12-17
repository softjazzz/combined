"""隔离 PG16：已落地出院记录补入同日四类 Clinical，原 MR 病例保持原行。"""

import csv
import json
import os
import subprocess
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import psycopg2
import pytest
from test_clinical_daily_postgres import read, write
from test_daily_dual_postgres import CASE, ready
from test_delivery_postgres import databases, synthetic_pg  # noqa: F401
from test_full_cache_schedule_postgres import (
    OWNERS,
    DaySource,
    control_database,
    prepare_sources,
    run_next,
    schedule_runner,
)
from test_primary_metadata_postgres import baseline_environment  # noqa: F401
from test_primary_metadata_postgres import environment as dual_environment  # noqa: F401

from medqc_ingest.config import source_zone
from medqc_ingest.control.accepted import DISCHARGE_TIME_REVISION, PROFILE
from medqc_ingest.control.admission import AdmissionService
from medqc_ingest.control.daily_followup import DailyFiles, DailyFollowups
from medqc_ingest.control.models import Actor
from medqc_ingest.control.profiles import FOUR_DOCUMENT_SCHEDULE_INTERFACES, ProfileCatalog
from medqc_ingest.control.runner import UnitFailure
from medqc_ingest.control.scheduler import Scheduler

DAY = "2026-11-23"
NOW = datetime(2026, 11, 24, 1, tzinfo=source_zone("Asia/Shanghai"))
FIELDS = ("institute_id", "patient_id", "visit_id")
EXTRA = (CASE[0], CASE[1], "0902")
WRONG_DATE = (CASE[0], CASE[1], "0903")
UNBOUND = (CASE[0], CASE[1], "0904")
CONFLICT = (CASE[0], CASE[1], "0905")
DISCHARGE = "web.discharge_record"


class DischargeSource(DaySource):
    def query(self, spec, arguments):
        cursor = super().query(spec, arguments)
        if spec.name == DISCHARGE:
            template = self.rows[0]
            yesterday = (date.fromisoformat(DAY) - timedelta(days=1)).isoformat()
            dates = [
                (CASE, DAY),
                (EXTRA, DAY),
                (WRONG_DATE, yesterday),
                (UNBOUND, DAY),
                (CONFLICT, DAY),
            ]
            self.rows = [
                template
                | dict(zip(FIELDS, case, strict=True))
                | {"document_id": "OUT-" + case[2], "discharge_date": day}
                for case, day in dates
            ]
        return cursor


def add_clinical_cases(binding):
    for case in (EXTRA, WRONG_DATE, UNBOUND, CONFLICT):
        if case != UNBOUND:
            write(
                binding.source,
                "INSERT INTO cache.clinical_patient_visit_cache_data VALUES(%s,%s,%s)",
                case,
            )
        for kind in OWNERS:
            body_column = "surgery_process" if kind == "surgery_record" else "record_content"
            patch = dict(zip(FIELDS, case, strict=True)) | {
                "document_id": "DOC-" + case[2],
                body_column: kind + "\n住院 " + case[2],
            }
            write(
                binding.source,
                f"INSERT INTO public.{kind} SELECT (jsonb_populate_record("
                f"NULL::public.{kind},to_jsonb(s)||%s::jsonb)).* FROM public.{kind} s "
                "WHERE document_id='D1'",
                (json.dumps(patch),),
            )
    write(
        binding.cdm,
        "INSERT INTO sync_material.daily_dual_binding VALUES(%s,%s,%s,%s,%s,%s)",
        (*CONFLICT, CONFLICT[0], CONFLICT[1], "OTHER-VISIT"),
    )


def document_state(binding, case):
    state = {}
    reader = replace(binding.cdm, user="full_cache_test_reader")
    for kind, owner in OWNERS.items():
        body = "surgery_process" if kind == "surgery_record" else "record_content"
        state[kind] = read(
            reader,
            f"SELECT s.document_id,s.{body},s.xmin::text,o.row_stamp,o.xmin::text,"
            f"r.generation,r.xmin::text FROM cdm.{kind} s LEFT JOIN sync_material.{owner} o "
            "USING(institute_id,patient_id,visit_id,document_id) "
            "LEFT JOIN sync_delivery.receipt r ON r.interface_name=%s AND "
            "(r.source_epoch,r.source_key_hash,r.generation)="
            "(o.source_epoch,o.source_key_hash,o.generation) "
            "WHERE (s.institute_id,s.patient_id,s.visit_id)=(%s,%s,%s) ORDER BY s.document_id",
            (binding.contracts[kind].spec.name, *case),
        )
    return state


def validate_evidence_recovery(binding, control, previous, tmp_path, monkeypatch):
    from medqc_ingest import discharge_recover as recover

    proofs = previous["request"]["daily_dual_evidence"]["dependencies"]
    monkeypatch.setattr(recover, "DAY", DAY)
    monkeypatch.setattr(recover, "JOB", previous["job_id"])
    monkeypatch.setattr(
        recover,
        "BATCHES",
        {name: (proof["batch"], proof["selected"]) for name, proof in proofs.items()},
    )
    binary = os.environ.get("MEDQC_TEST_PG_BIN", r"D:\Program Files\PostgreSQL\18\bin")
    monkeypatch.setenv("PATH", binary + os.pathsep + os.environ["PATH"])
    for role, source, restore in (
        ("control", control, recover.restore_control),
        ("ingest", binding.ingest, recover.restore_ingest),
        ("cdm", binding.cdm, recover.restore_cdm),
    ):
        config = source.connection_kwargs()
        config.pop("password", None)  # PG 验收专用实例使用 trust
        target = config | {"dbname": config["dbname"] + "_restore"}
        with closing(psycopg2.connect(**config)) as conn:
            conn.autocommit = True
            with conn.cursor() as q:
                from psycopg2 import sql

                q.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target["dbname"])))
        try:
            recover.export_schema(config, target, role, tmp_path)
        except subprocess.CalledProcessError as error:
            pytest.fail(error.stderr.decode("utf-8", errors="replace"))
        with (
            recover.readonly(config) as src,
            src.cursor() as q,
            closing(psycopg2.connect(**target)) as dest,
            dest,
            dest.cursor() as t,
        ):
            if role == "control":
                assert recover.evidence(q) == proofs
            result = restore(q, t, proofs)
            assert result
            if role == "control":
                assert recover.evidence(t) == proofs


@pytest.mark.parametrize(
    "prior_mr", [True, False, None], ids=["same-day-correction", "new-day", "serial"]
)
def test_scheduled_discharge_roster_admits_only_receipted_bound_visits(
    dual_environment,  # noqa: F811
    tmp_path,
    prior_mr,
    monkeypatch,
):
    interfaces = sorted(FOUR_DOCUMENT_SCHEDULE_INTERFACES)
    catalog = ProfileCatalog(
        {
            PROFILE: {
                "enabled": True,
                "ready": True,
                "projection_revision": DISCHARGE_TIME_REVISION,
                "scheduled_interfaces": interfaces,
            }
        }
    )
    binding = ready(dual_environment)
    specs = catalog.get(PROFILE).specs
    prepare_sources(
        dual_environment,
        binding,
        {name: specs[name] for name in [*interfaces, "web.senior_course_record"]},
    )
    add_clinical_cases(binding)
    if prior_mr is None:
        from test_surgery_recovery import seed

        seed(binding)
    if prior_mr:
        from medqc_ingest.discharge_sample import _restore_script, _source_schema, export_scope

        folder = tmp_path / "clinical-sample"
        manifest = export_scope(binding, (EXTRA,), folder)
        for kind in OWNERS:
            assert manifest["tables"][kind]["rows"] == 1
            with (folder / f"{kind}.csv").open(encoding="utf-8", newline="") as stream:
                (row,) = csv.DictReader(stream)
            assert row["visit_id"] == EXTRA[2]
            body = "surgery_process" if kind == "surgery_record" else "record_content"
            assert row[body] == kind + "\n住院 " + EXTRA[2]
        # 在合成源中移除已封存的单例，再用交付给现场的 psql 脚本恢复。
        for kind, entry in manifest["tables"].items():
            write(
                binding.source,
                f"DELETE FROM {entry['schema']}.{kind} WHERE visit_id=%s",
                (EXTRA[2],),
            )
        binary = Path(os.environ.get("MEDQC_TEST_PG_BIN", r"D:\Program Files\PostgreSQL\18\bin"))
        psql = [
            str(binary / ("psql.exe" if os.name == "nt" else "psql")),
            "-X",
            "-w",
            "-h",
            "127.0.0.1",
            "-p",
            str(binding.source.port),
            "-U",
            binding.source.user,
        ]
        sample_db = "medqc_sync_control_acceptance_20991101000018"
        subprocess.run(
            [*psql, "-d", binding.source.database, "-c", f"CREATE DATABASE {sample_db}"],
            check=True,
        )
        script = folder / "load-clinical.psql"
        script.write_text(
            _restore_script(manifest["tables"], schema=_source_schema(binding.contracts)),
            encoding="utf-8",
        )
        subprocess.run([*psql, "-d", sample_db, "-f", str(script)], cwd=folder, check=True)
        imported = replace(binding.source, database=sample_db)
        restored = SimpleNamespace(source=imported, contracts=binding.contracts)
        exported_again = export_scope(restored, (EXTRA,), tmp_path / "check")
        assert exported_again["tables"] == manifest["tables"]
        script.write_text(_restore_script(manifest["tables"]), encoding="utf-8")
        assert (
            subprocess.run(
                [*psql, "-d", binding.source.database, "-f", str(script)],
                cwd=folder,
                check=False,
            ).returncode
            == 0
        )
    queue, control = control_database(binding, tmp_path)
    admission = AdmissionService(catalog, queue, clock=lambda: NOW)
    actor = Actor("synthetic-replay", frozenset({"schedule"}))
    config = {
        "state_directory": str(tmp_path),
        "four_documents": True,
        "visit_index": {
            "business_institute": CASE[0],
            "clinical_institute": CASE[0],
            "first_discharge_day": DAY,
            "target": "isolated",
            "approval_ref": "TEST",
        },
    }
    files = DailyFiles.load(config)
    source = DischargeSource([])
    runner = schedule_runner(queue, catalog, binding, files, lambda _: source)
    scheduler = Scheduler(queue, admission, clock=lambda: NOW)

    admission.submit(
        {
            "profile": PROFILE,
            "interfaces": interfaces,
            "mode": "replay",
            "plan_version": 2,
            "publish": True,
            "start_date": DAY,
            "end_date": DAY,
        },
        actor,
        "synthetic-upstream",
        origin="schedule",
    )
    run_next(queue, runner)

    def scan():
        DailyFollowups(scheduler, queue, files).tick(NOW)

    if prior_mr:
        scan()
        previous, (initial,) = run_next(queue, runner)
        assert initial["result"]["counts"]["inserted"] == 4
        original = document_state(binding, CASE)
        assert all(len(rows) == 1 and all(rows[0]) for rows in original.values())

        validate_evidence_recovery(binding, control, previous, tmp_path, monkeypatch)

        assert not any(document_state(binding, EXTRA).values())
        # 若补缺再次捕获旧 MR，它会读到新正文或产生新 Clinical 版本。
        for kind in OWNERS:
            body = "surgery_process" if kind == "surgery_record" else "record_content"
            write(
                binding.source, f"UPDATE public.{kind} SET {body}='随后修订' WHERE document_id='D1'"
            )
    if prior_mr is None:
        config.update(
            scan_from_day=DAY,
            late_four_from_day=DAY,
            surgery_serial={"from_day": DAY, "approval_ref": "TEST-SERIAL"},
        )
        from medqc_ingest.control.models import ControlError

        with pytest.raises(ControlError) as blocked:
            DailyFiles.load(
                config
                | {
                    "discharge_roster": True,
                    "visit_index": config["visit_index"] | {"target": "formal"},
                }
            )
        assert blocked.value.location == "serial_release_locked"
    files = DailyFiles.load(config | {"discharge_roster": True})
    runner = schedule_runner(queue, catalog, binding, files, lambda _: source)
    scan()
    (pending,) = [j for j in queue.list_jobs() if j["status"] == "queued"]
    (unit,) = queue.units(pending["job_id"])
    [(received_key,)] = read(
        binding.ingest,
        "SELECT source_key_hash FROM sync_delivery.revision WHERE interface_name=%s "
        "AND payload->>'document_id'=%s",
        (DISCHARGE, "OUT-" + EXTRA[2]),
    )
    # 模拟本批某成员的回执失效；标准表在快照核对失败时必须保持原状。
    receipt = " WHERE interface_name=%s AND source_key_hash=%s"
    write(
        binding.cdm,
        "UPDATE sync_delivery.receipt SET activation=activation+1" + receipt,
        (DISCHARGE, received_key),
    )
    with pytest.raises(UnitFailure, match="daily_dual_cache_member_receipt"):
        runner.executor.execute(pending, unit)
    if prior_mr:
        failed = queue.claim("synthetic-isolated")
        assert failed["job_id"] == pending["job_id"]
        assert runner.run(failed)["status"] == "failed"
    assert not any(document_state(binding, EXTRA).values())
    write(
        binding.cdm,
        "UPDATE sync_delivery.receipt SET activation=activation-1" + receipt,
        (DISCHARGE, received_key),
    )

    if prior_mr:
        from medqc_ingest.control import bootstrap

        services = SimpleNamespace(repository=queue, catalog=catalog)
        monkeypatch.setattr(bootstrap, "build_control", lambda *a, **kw: services)
        monkeypatch.setattr(
            bootstrap, "_actor", lambda *a: Actor("isolated-runner", frozenset({"run"}))
        )
        args = SimpleNamespace(
            command="job",
            action="retry",
            config="iso.json",
            token_file=None,
            job_id=pending["job_id"],
        )
        assert bootstrap.dispatch(args) == 0
    upgraded, (correction,) = run_next(queue, runner)
    assert upgraded["job_id"] == pending["job_id"] and upgraded["request"] == pending["request"]
    plan = upgraded["request"]["daily_dual_evidence"]
    if prior_mr:
        assert plan["dependencies"] == previous["request"]["daily_dual_evidence"]["dependencies"]
    assert plan["roster_mode"] == ("discharge_only" if prior_mr else "mr_and_discharge")
    counts = correction["result"]["counts"]
    assert (counts["mr_roster"], counts["discharge_supplement_roster"]) == (1, 3)
    assert (counts["daily_binding_missing"], counts["daily_binding_conflicts"]) == (1, 1)
    if prior_mr is None:
        from test_surgery_recovery import exercise

        assert counts["inserted"] == 9, correction
        exercise(binding, EXTRA, tmp_path, upgraded["job_id"])
        # 模拟两个自然回访窗口，在同一住院新增更小的流水号并修订原文。
        query = ("SELECT document_id,surgery_process FROM cdm.surgery_record "
                 "WHERE visit_id=%s ORDER BY 1")
        prior = read(binding.cdm, query, (EXTRA[2],))
        assert len(prior) == 2
        write(
            binding.source,
            "INSERT INTO public.surgery_record SELECT (jsonb_populate_record("
            "NULL::public.surgery_record,to_jsonb(s)||%s::jsonb)).* "
                "FROM public.surgery_record s "
            "WHERE document_id='MULTI||01'",
            (
                json.dumps(
                    {
                        "document_id": "MULTI||00",
                        "surgery_process": "late third",
                        "surgery_begin_time": "2026-11-09T01:00:00+00:00",
                        "surgery_end_time": "2026-11-09T02:00:00+00:00",
                    }
                ),
            ),
        )
        DailyFollowups(scheduler, queue, files).tick(NOW + timedelta(days=9))
        ten, (step,) = run_next(queue, runner)
        assert ten["request"]["daily_dual_evidence"]["late_four"]
        assert step["result"]["counts"]["inserted"] == 1
        assert read(binding.cdm, query, (EXTRA[2],)) == [("MULTI||00", "late third"), *prior]
        write(
            binding.source,
            "UPDATE public.surgery_record SET surgery_process='revised same key', "
            "last_modified_time='2026-12-07 00:00:00+00' WHERE document_id='MULTI||00'",
        )
        DailyFollowups(scheduler, queue, files).tick(NOW + timedelta(days=13))
        fourteen, (step,) = run_next(queue, runner)
        assert fourteen["request"]["daily_dual_evidence"]["late_four"]
        assert read(binding.cdm, query, (EXTRA[2],)) == [("MULTI||00", "revised same key"), *prior]
        print("serial roster + D10 + D14 passed")
        return
    assert counts["inserted"] == (4 if prior_mr else 8), correction["result"]
    extra = document_state(binding, EXTRA)
    for kind, rows in extra.items():
        [(document, body, *evidence)] = rows
        assert (document, body) == ("DOC-" + EXTRA[2], kind + "\n住院 " + EXTRA[2])
        assert all(evidence)
    assert read(binding.cdm, "SELECT institute_id,patient_id,visit_id FROM cdm.mr") == [CASE]
    mr_state = document_state(binding, CASE)
    if prior_mr:
        assert mr_state == original
    else:
        for kind, rows in mr_state.items():
            [(document, body, *evidence)] = rows
            assert document == "D1" and all(evidence)
            assert body == ("甲\n" * 1000 if kind == "surgery_record" else "合成正文\n" + kind)
    for excluded in (WRONG_DATE, UNBOUND, CONFLICT):
        assert not any(document_state(binding, excluded).values())
    jobs = {job["job_id"] for job in queue.list_jobs()}
    scan()
    assert {job["job_id"] for job in queue.list_jobs()} == jobs and queue.claim("again") is None
    assert document_state(binding, EXTRA) == extra
    assert document_state(binding, CASE) == mr_state

    if not prior_mr:
        # D+2 才到达的四份文书，原版本及原回执不得被重复改写。
        for kind in OWNERS:
            col = "surgery_process" if kind == "surgery_record" else "record_content"
            write(
                binding.source,
                f"INSERT INTO public.{kind} SELECT (jsonb_populate_record("
                f"NULL::public.{kind},to_jsonb(s)||%s::jsonb)).* FROM public.{kind} s "
                "WHERE document_id=%s",
                (json.dumps({"document_id": "LATE2", col: kind + " late2"}), "DOC-" + EXTRA[2]),
            )
        tomorrow = NOW + timedelta(days=1)
        DailyFollowups(scheduler, queue, files).tick(tomorrow)
        later, (u,) = run_next(queue, runner)
        assert u["result"]["counts"]["inserted"] == 4
        assert later["request"]["daily_dual_evidence"]["observation"] == tomorrow.date().isoformat()
        after = document_state(binding, EXTRA)
        for kind in OWNERS:
            assert after[kind][0] == extra[kind][0]
            assert after[kind][1][0] == "LATE2" and all(after[kind][1])
        DailyFollowups(scheduler, queue, files).tick(tomorrow)
        assert queue.claim("second") is None
        # 模拟回执仍有效、手术标准行及其归属均缺失，验证同版本也会重新补位。
        write(
            binding.cdm,
            f"DELETE FROM sync_material.{OWNERS['surgery_record']} "
            "WHERE visit_id=%s AND document_id='LATE2'",
            (EXTRA[2],),
        )
        write(
            binding.cdm,
            "DELETE FROM cdm.surgery_record WHERE visit_id=%s AND document_id='LATE2'",
            (EXTRA[2],),
        )
        # 回执存在而标准行尚缺时，诊断只能预测判定，不得写回或推断历史动作。
        from medqc_ingest.four_gap_probe import inspect_one, ledger

        versions = {}
        scope = []
        from medqc_ingest import surgery_standard as surgery

        def probe(kind, doc):
            [(key,)] = read(
                binding.ingest,
                "SELECT source_key_hash FROM cache_raw.source_record WHERE interface_name=%s "
                "AND payload->>'document_id'=%s",
                (binding.contracts[kind].spec.name, doc),
            )
            scope.append((kind, (*EXTRA, doc), key))
            return inspect_one(binding, kind, (*EXTRA, doc), key, versions=versions)

        before = probe(surgery.KIND, "LATE2")
        assert before["receipt_current"] and before["standard_rows"] == 0
        assert before["decision"] == "would_insert"
        assert len(document_state(binding, EXTRA)[surgery.KIND]) == 1
        for other_kind in ("daily_course_record", "presurg_summary", "postsurg_firstcourse_record"):
            assert probe(other_kind, "LATE2")["decision"] == "unchanged"
        history = [{} for _ in scope]
        ledger(tmp_path / ("daily-" + later["job_id"] + ".sqlite3"), scope, history, versions, 1)
        for item in history:
            [seen] = item["job_history"]
            assert seen["same_version"] is True and seen["readback"] is True
            assert seen["document"][0] == "inserted"
        late = NOW + timedelta(days=13)
        DailyFollowups(scheduler, queue, files).tick(late)
        assert queue.claim("disabled") is None
        config.update(discharge_roster=True, scan_from_day=DAY, late_four_from_day=DAY)
        extended = DailyFiles.load(config)
        runner = schedule_runner(queue, catalog, binding, extended, lambda _: source)
        write(
            binding.source,
            "INSERT INTO public.surgery_record SELECT (jsonb_populate_record("
            "NULL::public.surgery_record,to_jsonb(s)||%s::jsonb)).* "
                "FROM public.surgery_record s "
            "WHERE document_id=%s",
            (
                json.dumps({"document_id": "Z14", "surgery_process": "day fourteen"}),
                "DOC-" + EXTRA[2],
            ),
        )
        # 手术经过为空时，待核不能在作业计数中消失。
        write(
            binding.source,
            "INSERT INTO public.surgery_record SELECT (jsonb_populate_record("
            "NULL::public.surgery_record,to_jsonb(s)||%s::jsonb)).* "
                "FROM public.surgery_record s "
            "WHERE document_id=%s",
            (json.dumps({"document_id": "EMPTY", "surgery_process": "  "}), "DOC-" + EXTRA[2]),
        )
        # 同前缀异正文只提供关系待证线索，不能擅自取其中一个版本。
        for doc in ("PEER||01", "PEER||02"):
            write(
                binding.source,
                "INSERT INTO public.surgery_record SELECT (jsonb_populate_record("
                "NULL::public.surgery_record,to_jsonb(s)||%s::jsonb)).* "
                "FROM public.surgery_record s "
                "WHERE document_id=%s",
                (
                    json.dumps({"document_id": doc, "surgery_process": "body" + doc}),
                    "DOC-" + EXTRA[2],
                ),
            )
        DailyFollowups(scheduler, queue, extended).tick(late)
        last, (end,) = run_next(queue, runner)
        assert end["result"]["counts"]["inserted"] == 2
        assert document_state(binding, EXTRA)["surgery_record"][1][1] == "surgery_record late2"
        assert end["result"]["counts"]["four_accounted"] == 16
        assert end["result"]["counts"]["periop_pending_review"] == 3
        for doc in ("PEER||01", "PEER||02"):
            check = probe(surgery.KIND, doc)
            assert check["receipt_current"] and check["standard_rows"] == 0
            assert check["decision"] == "review" and check["reason"] == "ambiguous_revision"
            assert check["additional_check"] == "no_other_row_block"
            assert check["family_peers"][0]["body"] == "different"
            assert "PEER" not in json.dumps(check)
        assert probe(surgery.KIND, "EMPTY")["reason"] == "empty"
        assert probe(surgery.KIND, "LATE2")["decision"] == "unchanged"
        assert document_state(binding, EXTRA)["surgery_record"][-1][:2] == ("Z14", "day fourteen")
        DailyFollowups(scheduler, queue, extended).tick(late)
        assert queue.claim("done") is None
        assert u["result"]["counts"]["four_revisited"] == 1
        import sqlite3

        with closing(sqlite3.connect(tmp_path / ("daily-" + later["job_id"] + ".sqlite3"))) as db:
            assert db.execute(
                "SELECT count(*) FROM document_outcome WHERE action='inserted'"
            ).fetchone() == (4,)

    if prior_mr:
        from hashlib import sha256

        from medqc_ingest import surgery_discharge_locked as locked
        from medqc_ingest import surgery_standard as std
        from medqc_ingest.domain import IngestError

        path = tmp_path / f"daily-{upgraded['job_id']}.sqlite3"
        keys = (*EXTRA, "DOC-" + EXTRA[2])
        [(epoch, source_key, generation, stamp)] = read(
            binding.cdm,
            f"SELECT source_epoch::text,source_key_hash,generation,row_stamp "
            f"FROM {std.OWNER} WHERE {std.WHERE_KEY}",
            keys,
        )
        [(activation,)] = read(
            binding.cdm,
            "SELECT activation FROM sync_delivery.receipt "
            "WHERE source_key_hash=%s AND source_epoch=%s AND interface_name=%s",
            (source_key, epoch, binding.contracts[std.KIND].spec.name),
        )
        body = extra[std.KIND][0][1]
        item = locked.Item(
            keys,
            epoch,
            source_key,
            generation,
            activation,
            len(body),
            sha256(body.encode()).hexdigest(),
            stamp,
        )
        with closing(locked.pending._readonly_sqlite(path)) as db:
            [(payload,)] = db.execute(
                "SELECT payload FROM units WHERE phase='publish' AND unit_key=?",
                (std.KIND + ":" + source_key,),
            )
            native = tuple(json.loads(payload)["keys"][:3])
            member = locked.frozen(db, item, native, date.fromisoformat(DAY))
        resolved = {EXTRA: native}
        write(binding.cdm, f"DELETE FROM {std.OWNER} WHERE {std.WHERE_KEY}", keys)
        write(binding.cdm, f"DELETE FROM cdm.surgery_record WHERE {std.WHERE_KEY}", keys)
        assert locked.reconcile(binding, [(item, member)], resolved, None) == {"would_insert": 1}
        with pytest.raises(IngestError, match="surgery_scope_owner_stamp"):
            locked.reconcile(
                binding, [(replace(item, stamp="x" * 64), member)], resolved, "isolated"
            )
        assert not read(
            binding.cdm, f"SELECT 1 FROM cdm.surgery_record WHERE {std.WHERE_KEY}", keys
        )
        assert locked.reconcile(binding, [(item, member)], resolved, "isolated") == {"inserted": 1}
        inserted_state = document_state(binding, EXTRA)
        assert locked.reconcile(binding, [(item, member)], resolved, "isolated") == {"unchanged": 1}
        assert document_state(binding, EXTRA) == inserted_state
        assert document_state(binding, CASE) == original
        assert inserted_state[std.KIND][0][:2] == extra[std.KIND][0][:2]
        assert inserted_state[std.KIND][0][3] == stamp
        assert inserted_state[std.KIND][0][5:] == extra[std.KIND][0][5:]

        # Same anchor, new exact source key. The target allocates its own generation.
        new_doc, new_body = "NEW-LOCKED", "new synthetic operative narrative"
        new_keys = (*EXTRA, new_doc)
        write(
            binding.source,
            "INSERT INTO public.surgery_record SELECT "
            "(jsonb_populate_record(NULL::public.surgery_record,to_jsonb(s)||%s::jsonb)).* "
            "FROM public.surgery_record s WHERE document_id=%s",
            (json.dumps({"document_id": new_doc, "surgery_process": new_body}), keys[-1]),
        )
        _, snapshot = locked.roster.capture_worker(binding, date.fromisoformat(DAY))(
            None, {"kind": std.KIND, "cases": [native]}
        )
        fresh = next(e for e in snapshot["members"] if e["keys"][-1] == new_doc)
        [(new_stamp,)] = read(
            binding.cdm,
            "SET LOCAL TIME ZONE 'UTC'; "
            "SELECT encode(sha256(convert_to((to_jsonb(s)||%s::jsonb)::text,'UTF8')),'hex') "
            f"FROM cdm.surgery_record s WHERE {std.WHERE_KEY}",
            (json.dumps({"document_id": new_doc, "surgery_process": new_body}), *keys),
        )
        new_item = replace(
            item,
            keys=new_keys,
            key=fresh["source_key"],
            generation=999999999,
            length=len(new_body),
            body_sha=sha256(new_body.encode()).hexdigest(),
            stamp=new_stamp,
        )
        work = [(new_item, (fresh, "succeeded", {"generation": new_item.generation}, member[3]))]

        def collect(ref=None):
            return locked.collect_and_reconcile(
                binding, work, resolved, ref, date.fromisoformat(DAY)
            )

        assert collect() == {"would_publish": 1}
        with pytest.raises(IngestError):
            locked.collect_and_reconcile(
                binding,
                work + [(replace(new_item, length=1), work[0][1])],
                resolved,
                "isolated",
                date.fromisoformat(DAY),
            )
        assert collect() == {"would_publish": 1}
        assert collect("isolated") == {"inserted": 1}
        assert collect() == collect("isolated") == {"unchanged": 1}
        [(target_gen,)] = read(
            binding.cdm, f"SELECT generation FROM {std.OWNER} WHERE {std.WHERE_KEY}", new_keys
        )
        assert target_gen != new_item.generation

        # Inspect all ordinals, including rows following a missing member.
        day = date.fromisoformat(DAY)
        assert locked.diagnose_source(binding, work, day)[0]["status"] == "matched"
        write(
            binding.source,
            "UPDATE public.surgery_record SET surgery_process='amended' WHERE document_id=%s",
            (new_doc,),
        )
        changed = locked.diagnose_source(binding, work + [(item, member)], day)
        assert [r["status"] for r in changed] == ["member_version_mismatch", "matched"]
        assert changed[0]["changed_columns"] == ["surgery_process"]
        assert "surgery_process" in changed[0]["changed_projection_fields"]
        assert changed[0]["keys_match"] and not changed[0]["body_match"]
        assert "amended" not in json.dumps(changed)
        write(binding.source, "DELETE FROM public.surgery_record WHERE document_id=%s", (new_doc,))
        missing = locked.diagnose_source(binding, work + [(item, member)], day)
        assert [r["status"] for r in missing] == ["member_source_missing", "matched"]
        assert all(r["frozen_pin_verified"] for r in missing)
