"""合成病例的结构化行与临床来源隔离，不连接业务库。"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import ProgrammingError

from app.services import case_material_snapshot as material
from app.services.mdt_material import sources


CASE = dict(institute_id="SYN-I01", patient_id="SYN-P01", visit_id="MDT-S01")
CUTOFF = datetime(2026, 8, 4, 9, tzinfo=timezone(timedelta(hours=8)))
LAB = "labtest_item_report"
EXAM = "exam_item_report"
PATH = "pathology_exam_report"
ORDER = "inpat_drug_order"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(material, "source_binding", lambda identity: "synthetic-binding")
    monkeypatch.setattr(sources.assembly, "default_source_schema", lambda: "cdm")
    monkeypatch.setattr(sources.assembly, "resolve_source_engine", lambda schema: pytest.fail("越界查源"))


def _load():
    return sources.load_sources(**CASE, cutoff_time=CUTOFF)


def _capture(tables):
    rows = {table: [{**CASE, **row} for row in data] for table, data in tables.items()}
    names = (LAB, EXAM, PATH, ORDER, "inpat_registration")
    return {
        "binding": "synthetic-binding",
        "identity": list(CASE.values()),
        "schema": "cdm",
        "tables": {table: rows.get(table, []) for table in names},
        "columns": {
            table: tuple(set(CASE).union(*rows[table])) if table in tables else () for table in names
        },
    }


def _frozen(tables):
    with material.activate(_capture(tables)):
        return _load()


def _lab(record_id, **changes):
    return {
        **dict(
            document_id=record_id,
            item_code="CREA",
            item_name="肌酐",
            item_no="1",
            report_time="2026-08-03 08:00:00",
            result="142",
            unit="μmol/L",
            reference_range="41-81",
            abnormal_indicator="H",
        ),
        **changes,
    }


def test_admission_lower_bound_excludes_earlier_reports():
    with material.activate(_capture({LAB: [_lab("old", report_time="2026-07-31 08:00:00"), _lab("new")]})):
        result = sources.load_sources(**CASE, cutoff_time=CUTOFF, admission_time=CUTOFF - timedelta(days=3))
    assert [r["record_id"] for r in result.labs] == ["new"]


def test_all_lab_rows_maintain_full_times_units_normal_baseline_and_reference_values():
    records = [_lab(f"L{i}", item_code=f"SYN-{i}") for i in range(15)]
    records += [
        _lab("normal", report_time="2025-08-03 08:00:00", result=0, abnormal_indicator="N"),
        _lab("again", report_time="2026-08-03 16:00:00", result="<0.1", unit="mg/L"),
        _lab(
            "base",
            item_code="",
            item_name="PCT",
            result="0.1",
            unit="%",
            reference_range=None,
            referencevalue_min=0,
            referencevalue_max="0.2",
        ),
    ]
    result = _frozen({LAB: records})
    assert len(result.labs) == 18
    assert result.labs[0]["record_id"] == "normal" and result.labs[0]["value"] == "0"
    assert result.labs[-1]["value"] == "<0.1" and result.labs[-1]["unit"] == "mg/L"
    assert result.labs[-1]["available_at"] == CUTOFF - timedelta(hours=17)
    assert sum(row["abnormal_indicator"] == "H" for row in result.labs) == 17
    assert result.labs == _frozen({LAB: list(reversed(records))}).labs
    row = next(row for row in result.labs if row["record_id"] == "base")
    assert row["item_name"] == "PCT" and row["reference_range"] == "0-0.2"
    assert not set(CASE).intersection(row)


def test_report_cutoff_uses_latest_of_publication_review_and_correction_without_time_guess():
    replacements = [
        {"report_time": CUTOFF},
        {"report_time": None},
        {"report_time": "2026-08-03"},
        {"report_time": "2026-08-04T01:00:00Z"},
        {"submit_datetime": CUTOFF},
        {"last_modified_datetime": CUTOFF},
        {"review_datetime": CUTOFF},
        {"available_at": CUTOFF},
        {"report_status": "待审核"},
        {"document_status": "已撤销"},
    ]
    reports = [_lab(str(i), **item) for i, item in enumerate(replacements)]
    result = _frozen({LAB: reports, EXAM: []})
    assert not result.labs and result.availability == {
        "lab": "empty",
        "exam": "empty",
        "drug_order": "missing",
    }
    assert set(result.missing_tables) == {PATH, ORDER}


def test_full_exam_and_pathology_conclusions_keep_source_and_ids():
    earlier = CUTOFF - timedelta(days=1)
    conclusion = "合成结论" * 512 + "末尾"
    result = _frozen(
        {
            EXAM: [
                dict(
                    document_id="E1",
                    exam_id="X01",
                    exam_name="心脏超声",
                    exam_conclusion=conclusion,
                    report_time=earlier,
                )
            ],
            PATH: [
                dict(
                    pathology_exam_id="P1",
                    pathology_id="PX",
                    diagnosis="合成病理",
                    report_datetime=earlier,
                    review_datetime=earlier + timedelta(hours=1),
                ),
                dict(
                    pathology_exam_id="P2", diagnosis="禁入", report_datetime=earlier, review_datetime=CUTOFF
                ),
            ],
        }
    )
    assert result.availability["exam"] == "available"
    assert [(row["source_table"], row["record_id"], row["conclusion"]) for row in result.exams] == [
        (EXAM, "E1", conclusion),
        (PATH, "P1", "合成病理"),
    ]
    assert result.exams[0]["exam_id"] == "X01"
    assert result.exams[1]["available_at"] == earlier + timedelta(hours=1)
    assert result.exams[1]["report_time"] == earlier


def _order(record_id, **changes):
    return {
        **dict(
            order_id=record_id,
            prescribed_datetime="2026-05-01 09:00:00",
            generic_name="合成药" + record_id,
            repeat_indicator="1",
            single_dose="5",
            single_dose_unit="mg",
        ),
        **changes,
    }


def test_orders_use_latest_active_long_term_row_without_leaking_future_cancellation():
    rows = [
        _order("early", drug_code="X"),
        _order(
            "latest",
            drug_code="X",
            prescribed_datetime="2026-08-02 10:00:00",
            repeat_indicator="长期",
            order_status="已撤销",
            canceled_datetime="2026-08-05 08:00:00",
            last_modified_datetime="2026-08-05 08:00:00",
        ),
        _order(
            "stopped",
            drug_code="X",
            prescribed_datetime="2026-08-02 11:00:00",
            canceled_datetime="2026-08-03 08:00:00",
        ),
        _order("chronic"),
        _order("temporary", repeat_indicator="0"),
        _order("late", prescribed_datetime=CUTOFF),
        _order("planned", planned_start_datetime=CUTOFF),
        _order("ended", planned_end_datetime=CUTOFF - timedelta(minutes=1)),
        _order("invalid", canceled_datetime="时间不明"),
        _order("revoked", order_status="已撤销"),
        _order("actual-stop", stop_datetime=CUTOFF - timedelta(seconds=1)),
        _order("not-yet-visible", available_at=CUTOFF),
        _order("changed-dose", last_modified_datetime=CUTOFF),
    ]
    result = _frozen({ORDER: rows})
    assert [row["record_id"] for row in result.orders] == ["chronic", "latest"]
    assert result.orders[-1]["dose"] == "5" and result.orders[-1]["unit"] == "mg"
    assert "撤销" not in str(result.orders) and "2026-08-05" not in str(result.orders)


@pytest.mark.parametrize("bad_key", [*CASE, "binding", "schema"])
def test_frozen_identity_mismatch_cannot_fall_back_to_live(bad_key):
    capture = _capture({LAB: [_lab("other")]})
    if bad_key in CASE:
        capture["tables"][LAB][0][bad_key] = "SYN-OTHER"
    else:
        capture[bad_key] = "SYN-OTHER"
    with material.activate(capture), pytest.raises(HTTPException) as exc:
        _load()
    assert exc.value.status_code == 403


def _live(monkeypatch):
    engine = MagicMock()
    conn = engine.connect.return_value.__enter__.return_value
    conn.engine = engine
    conn.execution_options.return_value = conn
    monkeypatch.setattr(
        sources.assembly, "resolve_source_engine", lambda schema: engine if schema == "cdm" else None
    )
    inspector = MagicMock()
    inspector.has_table.side_effect = lambda table, schema: table == LAB and schema == "cdm"
    inspector.get_columns.return_value = [
        {"name": key} for key in {**CASE, **_lab("L"), "document_status": ""}
    ]
    monkeypatch.setattr(sources, "inspect", lambda connection: inspector)
    return conn


def test_request_scope_holds_one_readonly_transaction_and_resets_on_error(monkeypatch):
    from app.services.bundles import current_view

    conn = _live(monkeypatch)

    def assemble(**kw):
        assert kw == {**CASE, "require_case_keys": True}
        assert material.context()["connection"] is conn
        return {"documents": []}

    monkeypatch.setattr(current_view, "_assemble_current_documents", assemble)
    with pytest.raises(RuntimeError, match="synthetic"):
        with sources.read_scope(tuple(CASE.values())):
            assert current_view.load_current_documents(**CASE, require_case_keys=True)["documents"] == []
            _load()
            _load()
            raise RuntimeError("synthetic")
    assert material.context() is None
    conn.engine.connect.assert_called_once()
    conn.begin.assert_called_once()
    assert conn.begin_nested.call_count == 2


def test_live_read_uses_bound_schema_readonly_transaction_three_keys_and_document_filter(monkeypatch):
    conn = _live(monkeypatch)
    conn.execute.return_value.mappings.return_value.all.return_value = [{**CASE, **_lab("L")}]
    result = _load()
    assert result.binding_key == "synthetic-binding"
    assert [row["record_id"] for row in result.labs] == ["L"]
    conn.exec_driver_sql.assert_any_call("SET TRANSACTION READ ONLY")
    statement, params = conn.execute.call_args.args
    sql = str(statement).replace('"', "")
    assert "FROM cdm.labtest_item_report" in sql and "document_status" in sql and "NOT IN" in sql
    for key, value in CASE.items():
        assert f"{key} = :{key}" in sql and params[key] == value and value not in sql


@pytest.mark.parametrize("pgcode, expected", [("42501", 403), ("08006", 503)])
def test_live_read_failure_is_never_reported_as_missing_or_exposes_data(monkeypatch, pgcode, expected):
    conn = _live(monkeypatch)
    error = RuntimeError("SYN-PRIVATE")
    error.pgcode = pgcode
    conn.execute.side_effect = ProgrammingError("SYN-PRIVATE", {}, error)
    with pytest.raises(HTTPException) as exc:
        _load()
    assert exc.value.status_code == expected and "SYN-PRIVATE" not in str(exc.value.detail)


@pytest.mark.parametrize("count, expected", [(None, 503), (0, 404), (2, 503)])
def test_registration_needs_exactly_one_verified_row(count, expected):
    capture = _capture({} if count is None else {"inpat_registration": [{}] * count})
    with material.activate(capture), pytest.raises(HTTPException) as exc:
        sources.load_registration(**CASE)
    assert exc.value.status_code == expected


def test_registration_limits_projection():
    dates = dict(admission_datetime=CUTOFF, discharge_datetime=None, admission_dept_name="合成科")
    capture = _capture({"inpat_registration": [{**dates, "name": "SYN-PRIVATE"}]})
    with material.activate(capture):
        assert sources.load_registration(**CASE) == {**CASE, **dates}
        assert sources.load_registration(**CASE, for_model=True)["name"] == "SYN-PRIVATE"


def test_stop_is_visible_only_with_confirmed_historical_stop_time():
    rows = [
        _order("stopped", stop_datetime="2026-08-02 18:00:00"),
        _order("canceled", canceled_datetime="2026-08-02 18:00:00"),
        _order("planned", planned_end_datetime="2026-08-02 18:00:00"),
        _order("later", stop_datetime=CUTOFF),
    ]
    source = _frozen({ORDER: rows})
    assert [r["record_id"] for r in source.stopped_orders] == ["stopped"]
    assert [r["record_id"] for r in source.orders] == ["later"]
    assert "stopped_at" not in source.orders[0]


def test_frozen_table_not_captured_is_a_technical_failure():
    capture = _capture({LAB: [_lab("L")]})
    del capture["tables"][LAB]
    with material.activate(capture), pytest.raises(HTTPException) as exc:
        _load()
    assert exc.value.status_code == 503


def test_switching_live_source_during_read_discards_every_row(monkeypatch):
    conn = _live(monkeypatch)
    conn.execute.return_value.mappings.return_value.all.return_value = [{**CASE, **_lab("L")}]
    binding = iter(["synthetic-a", "synthetic-b"])
    monkeypatch.setattr(material, "source_binding", lambda identity: next(binding))
    with pytest.raises(HTTPException) as exc:
        _load()
    assert exc.value.status_code == 403
