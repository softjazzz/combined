from datetime import timedelta
from pathlib import Path

from test_discharge_roster_schedule_postgres import (
    CASE,
    DAY,
    DISCHARGE_TIME_REVISION,
    EXTRA,
    FOUR_DOCUMENT_SCHEDULE_INTERFACES,
    NOW,
    PROFILE,
    Actor,
    AdmissionService,
    DailyFiles,
    DailyFollowups,
    DischargeSource,
    ProfileCatalog,
    Scheduler,
    add_clinical_cases,
    baseline_environment,  # noqa: F401
    control_database,
    databases,  # noqa: F401
    dual_environment,  # noqa: F401
    prepare_sources,
    read,
    ready,
    run_next,
    schedule_runner,
    synthetic_pg,  # noqa: F401
    write,
)

from medqc_ingest.clinical_rx import COLUMNS
from medqc_ingest.control.daily_followup import RX_INTERFACE


def test_rx(dual_environment, tmp_path):  # noqa: F811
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
        dual_environment,  # noqa: F401
        binding,
        {name: specs[name] for name in [*interfaces, "web.senior_course_record"]},
    )
    add_clinical_cases(binding)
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
    config.update(
        discharge_roster=True,
        scan_from_day=DAY,
        discharge_prescriptions={"from_day": DAY, "approval_ref": "TEST-RX"},
    )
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

    sql = (Path(__file__).resolve().parents[1] / "candidate_setup/clinical-rx.sql").read_text(
        "utf8"
    )
    write(binding.cdm, sql)
    for table, fields in COLUMNS.items():
        cols = []
        for token in fields.split(","):
            name = token.strip().split()[0].split(":")[0]
            kind = (
                "bit"
                if name == "is_deleted"
                else "timestamptz"
                if name.endswith("_time")
                else "text"
            )
            cols.append(name + " " + kind)
        write(binding.source, f"CREATE TABLE public.{table} (" + ",".join(cols) + ")")
    for n in range(8):
        write(
            binding.source,
            "INSERT INTO public.inpat_prescription(institute_id,patient_id,visit_id,"
            "prescription_id,is_deleted,order_status,order_type,prescribed_time) "
            "VALUES(%s,%s,%s,%s,B'0','新开','出院带药','2026-11-22 23:00+00')",
            (*EXTRA, "00" + str(n)),
        )
    for n in range(9):
        write(
            binding.source,
            "INSERT INTO public.inpat_prescription_item(institute_id,patient_id,visit_id,"
            "prescription_id,prescription_item_id,is_deleted,generic_name) "
            "VALUES(%s,%s,%s,%s,'01',B'0','合成')",
            (*EXTRA, "00" + str(n)),
        )

    def cycle(n):
        clock = NOW + timedelta(days=n)
        DailyFollowups(scheduler, queue, files).tick(clock)
        DailyFollowups(scheduler, queue, files).tick(clock)
        results = []
        while job := queue.claim("test-rx"):
            result = runner.run(job)
            units = queue.units(job["job_id"])
            if job["request"]["interfaces"] == [RX_INTERFACE]:
                assert result["status"] == "completed_with_source_limitations", units[0]["result"]
                results.append(units[0]["result"]["counts"])
            else:
                assert result["status"] == "succeeded", units[0]["result"]
        assert len(results) == 1
        return results[0]

    counts = cycle(0)
    assert counts["rx_items"] == counts["inserted"] == 8
    assert counts["rx_pending"] == 1 and counts["rx_missing_binding"] == 2
    assert read(
        binding.cdm,
        "SELECT count(*) FROM cdm.inpat_prescription WHERE prescribed_datetime='2026-11-23 07:00'",
    ) == [(8,)]
    assert cycle(1)["unchanged"] == 8
    write(
        binding.source,
        "UPDATE public.inpat_prescription SET order_status='撤销' WHERE prescription_id='000'",
    )
    write(
        binding.source,
        "UPDATE public.inpat_prescription_item SET generic_name='变更' WHERE prescription_id='001'",
    )
    write(
        binding.source,
        "UPDATE public.inpat_prescription_item SET is_deleted=B'1' WHERE prescription_id='002'",
    )
    counts = cycle(2)
    assert counts["rx_withdrawn"] == 1 and counts["rx_pending"] == 3 and counts["unchanged"] == 5
    assert read(
        binding.cdm,
        "SELECT count(*) FROM cdm.inpat_prescription_item "
        "WHERE is_deleted='0' AND generic_name='合成'",
    ) == [(6,)]
    assert read(binding.cdm, "SELECT count(*) FROM sync_material.rx_run") == [(3,)]
    # 人工改动不可被源覆盖。多明细必须整组入库。
    write(
        binding.cdm,
        "UPDATE cdm.inpat_prescription_item SET generic_name='人工' WHERE prescription_id='003'",
    )
    write(
        binding.source,
        "INSERT INTO public.inpat_prescription(institute_id,patient_id,visit_id,"
        "prescription_id,is_deleted,order_status,order_type) "
        "VALUES(%s,%s,%s,'008',B'0','新开','出院带药')",
        EXTRA,
    )
    write(
        binding.source,
        "INSERT INTO public.inpat_prescription_item(institute_id,patient_id,visit_id,"
        "prescription_id,prescription_item_id,is_deleted,generic_name) "
        "VALUES(%s,%s,%s,'008','02',B'0','合成')",
        EXTRA,
    )
    counts = cycle(3)
    assert counts["rx_items"] == 2 and counts["inserted"] == 1
    assert read(
        binding.cdm, "SELECT count(*) FROM sync_material.rx_action WHERE reason='owner_drift'"
    ) == [(1,)]
    assert read(
        binding.cdm, "SELECT count(*) FROM cdm.inpat_prescription_item WHERE generic_name='人工'"
    ) == [(1,)]
