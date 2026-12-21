"""MEDQC-BIZ-ADAPT-01 客户医院真实格式适配与质控业务效果永久回归测试。

全程仅使用脱敏结构骨架、合成病历与确定性模型替身：
- 零真实患者数据、零生产库连接、零真实大模型调用；
- 覆盖 P0-1（9 篇真实脱敏骨架 + 18 类排版与防误分节场景）、P0-2（12-01-01 7 组正反例）、
  P0-3（01-01-02 单行主诉与入院诊断边界）、P0-4（06-03-02 12 组单变量实验）、
  P1（06-01-03 / 06-01-01 / 06-03-06 / 04-02-06 / 08-01-02）与双角色 SQLite 持久化读回。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace as dc_replace
from datetime import datetime, timedelta
import json
import re
from typing import Any, Mapping, Sequence

import pytest
from sqlalchemy import MetaData, create_engine
from sqlalchemy.orm import Session

from app.services import automatic_material_scope as auto_scope
from app.services import case_material_snapshot as snapshot_ctx
from app.services import custom_qc_workspace_service as workspace
from app.services.luxian_0609 import source_evidence_reader as reader
from app.services.luxian_0609.cache_document_source_adapter import (
    document_diagnoses,
    enrich_discharge_document,
    explicit_sections,
    matches_document_diagnoses,
)
from app.services.luxian_0609.canonical_result_finalizer import (
    luxian_0609_customer_result_contract_holds,
)
from app.services.luxian_0609.course_quality.rule_018 import _lx018_complaint_text
from app.services.luxian_0609.course_quality.rules_016_017 import (
    _RULE_016_ADMISSION_HEADINGS,
    _RULE_016_UNRESOLVED_HEADING,
)
from app.services.luxian_0609.decision_binding import (
    bind_and_reduce_luxian_0609_rule_decisions,
)
from app.services.luxian_0609.evidence_snapshot_provider import (
    build_luxian_0609_evidence_read_session,
)
from app.services.luxian_0609.exam_report_identity import (
    is_formal_audited_report_status,
    report_status_blocks_release,
)
from app.services.luxian_0609.native_course_quality_execution import (
    execute_luxian_0609_native_course_quality_rules,
)
from app.services.luxian_0609.native_exam_lab_execution import (
    execute_luxian_0609_native_exam_lab_rules,
)
from app.services.luxian_0609.native_extended_document_execution import (
    execute_luxian_0609_native_extended_document_rules,
)
from app.services.luxian_0609_result_aggregator import (
    CANONICAL_RESULT_DELIVERY_MODE,
    aggregate_luxian_0609_results,
)
from app.services.luxian_0609_rule_catalog import get_luxian_0609_rule
from app.services.material_review import material_review
from app.services.qc_workspace.canonical_result_store import (
    CanonicalResultStore,
    envelope_item_from_rule_result,
)

# ---------------------------------------------------------------------------
# 1. PROD-QC-1216-EXPORT-02 固定 6 篇入院/首次病程 + 3 篇出院真实脱敏骨架
# ---------------------------------------------------------------------------

REAL_SKELETONS = {
    "A_admission": (
        "<TEXT>     ：:<TEXT>，<TEXT>   现病史：:<TEXT>，、，<TEXT>，，，。   "
        "既往史：:。。。 ，<TEXT>，，。。   个人史：:， ，，，<TEXT>   ：:，，<TEXT>，。   "
        "家族史：:，。   :<TEXT>，-。<TEXT>-<TEXT>/。   :辅助检查：<TEXT> (、、、) <TEXT>-<TEXT> (、、) 。 "
        "辅助检查：:：<TEXT>、<TEXT>、<TEXT>(、、) 。 ：入院诊断:：<TEXT>、<TEXT>、<TEXT>、、) 。 "
        "：:初步诊断：<TEXT>、<TEXT>、：<TEXT>:：<TEXT>、<TEXT>、医师签名：                           <TEXT>"
    ),
    "A_first_course": (
        "<TEXT>，，<TEXT>，<TEXT>，<TEXT>主诉<TEXT> <TEXT>。：:<TEXT>.<TEXT><TEXT><TEXT> <TEXT>。"
        "病例特点：:<TEXT>.<TEXT>，，。<TEXT>.<TEXT>，<TEXT>，，-。<TEXT>-<TEXT>/。<TEXT>.辅助检查：<TEXT> (、、、) <TEXT>-<TEXT>-<TEXT> (、、) 。"
        "初步诊断：:<TEXT>、<TEXT>、<TEXT>：:<TEXT>、<TEXT>、诊断依据：:<TEXT>、<TEXT>、<TEXT>：:<TEXT>、<TEXT>、诊断依据： "
        "<TEXT>、，，<TEXT>，<TEXT>，<TEXT>，，-。<TEXT>-<TEXT>/。辅助检查：<TEXT> (、、、) <TEXT>、、，，。、、辅助检查，。<TEXT>：，<TEXT>，，。。"
        "诊疗计划：:：；，<TEXT>，。。：:诊疗计划：；，<TEXT>、、、，，辅助检查。：<TEXT>，。辅助检查：、、<TEXT>"
    ),
    "A_discharge": (
        "<TEXT>，，-。<TEXT>-<TEXT>/。<TEXT>.辅助检查：<TEXT> (、、、) <TEXT>-<TEXT>-<TEXT> (、、) 。"
        "入院诊断：:<TEXT>、<TEXT>、<TEXT>：:<TEXT>、<TEXT>、诊疗经过：:，<TEXT> <TEXT>：:<TEXT>、<TEXT>、"
        "出院情况：:。，。<TEXT>，，，。出院医嘱：:<TEXT>.，；<TEXT>.：<TEXT>。：:<TEXT>.，；<TEXT>."
        "出院带药：<TEXT>，<TEXT>，<TEXT>：：<TEXT>：<TEXT>。医师签名：:：<TEXT>"
    ),
    "B_admission": (
        "<TEXT><TEXT>     ：:<TEXT>，   现病史：:<TEXT>，，，<TEXT>。，，，。   "
        "既往史：:。，<TEXT>，，，。。   个人史：:， ，，，<TEXT>。   ：:，，。   "
        "家族史：:，，，，<TEXT>，，。   :辅助检查：<TEXT> () ，<TEXT>、<TEXT>/<TEXT>、<TEXT>/<TEXT>、<TEXT>/<TEXT>，。 "
        "辅助检查：。:：<TEXT>、,<TEXT>、,<TEXT><TEXT><TEXT>/<TEXT>、<TEXT>/<TEXT>，。 "
        "：。入院诊断:：<TEXT>、,<TEXT>、,<TEXT>、<TEXT><TEXT>/<TEXT>，。 "
        "：。:初步诊断：<TEXT>、,<TEXT>、,<TEXT>、：<TEXT>:：<TEXT>、,<TEXT>、,<TEXT>、医师签名：                          <TEXT>"
    ),
    "B_first_course": (
        "<TEXT>，，<TEXT>，<TEXT>，主诉<TEXT> <TEXT>。：:<TEXT>.<TEXT><TEXT> <TEXT>。"
        "病例特点：:<TEXT>. <TEXT>，，<TEXT>.<TEXT>，<TEXT>，，，。<TEXT>.辅助检查：<TEXT> () ，<TEXT>、<TEXT>/<TEXT>、<TEXT>/<TEXT>、<TEXT>/<TEXT>，。 "
        "辅助检查：。：:<TEXT>、,<TEXT>、,<TEXT>、<TEXT><TEXT>/<TEXT>、<TEXT>/<TEXT>，。 "
        "：。初步诊断：:<TEXT>、,<TEXT>、,<TEXT>、：:<TEXT>、,<TEXT>、,<TEXT>、"
        "诊断依据：:<TEXT>.<TEXT>，<TEXT>.，<TEXT>，。 <TEXT>.。。诊断依据<TEXT>：:：，、，<TEXT>：:：，、，。诊疗计划：:、、、<TEXT>"
    ),
    "B_discharge": (
        "<TEXT>，，，。<TEXT>.辅助检查：<TEXT> () ，<TEXT>、<TEXT>/<TEXT>、<TEXT>/<TEXT>、<TEXT>/<TEXT>，。 "
        "辅助检查：。：:<TEXT>、,<TEXT>、,<TEXT>、<TEXT><TEXT>/<TEXT>、<TEXT>/<TEXT>，。 "
        "：。入院诊断：:<TEXT>、,<TEXT>、,<TEXT>、：:<TEXT>、,<TEXT>、,<TEXT>、"
        "诊疗经过：:，<TEXT> <TEXT><TEXT>、，<TEXT>、，<TEXT>、，<TEXT>."
        "出院情况：:，，，<TEXT>，。：:：:出院医嘱：:<TEXT>.<TEXT>，<TEXT>，<TEXT>：：<TEXT>：<TEXT>。医师签名：:                         <TEXT>"
    ),
    "C_admission": (
        "<TEXT>    ：:、 <TEXT>，<TEXT>-   现病史：:<TEXT>，，，<TEXT>，，，，。   "
        "既往史：:。<TEXT>，<TEXT>，，。。   个人史：:， ，，，<TEXT><TEXT>。   ：:，，。   "
        "家族史：:，。   :<TEXT>。：:。   :辅助检查：<TEXT> 、()<TEXT> <TEXT>.<TEXT>/,- <TEXT>.<TEXT>/。"
        "入院诊断:：<TEXT>、,<TEXT>、 <TEXT>、<TEXT><TEXT>/,- <TEXT>.<TEXT>/。"
        ":初步诊断：<TEXT>、,<TEXT>、 <TEXT>、：<TEXT>？？<TEXT>、 <TEXT>、 <TEXT>、"
        "医师签名：                           <TEXT>                              医师签名：                          <TEXT>"
    ),
    "C_first_course": (
        "<TEXT>，<TEXT>，、 <TEXT>，<TEXT>-主诉<TEXT> <TEXT>。：:<TEXT>.<TEXT><TEXT>-<TEXT> <TEXT>。"
        "病例特点：:<TEXT>. <TEXT>，，<TEXT>.<TEXT>，<TEXT> <TEXT>.<TEXT>/,- <TEXT>.<TEXT>/。"
        "初步诊断：:<TEXT>、,<TEXT>、 <TEXT>、：<TEXT>？？<TEXT>、 <TEXT>、 <TEXT>、"
        "诊断依据：:<TEXT>、    ：、，，<TEXT>，，，。辅助检查：<TEXT> () <TEXT>，，，。诊疗计划：:<TEXT>"
    ),
    "C_discharge": (
        "<TEXT>，，，。入院诊断：:<TEXT>、,<TEXT>、 <TEXT>、：<TEXT>：？？？<TEXT>、 <TEXT>、"
        "诊疗经过：:：<TEXT> 、<TEXT><TEXT>.；<TEXT>.；<TEXT>.。"
        "出院情况：: <TEXT>.<TEXT>， <TEXT>/， <TEXT>/，<TEXT>。：:：:出院医嘱：:      ： ：<TEXT><TEXT>： ：<TEXT>：<TEXT>。"
        "医师签名：:                         <TEXT>"
    ),
}


# ---------------------------------------------------------------------------
# 2. 共用合成 CDM 与执行器辅助函数（严格走真实取材/执行/归约/定稿链路）
# ---------------------------------------------------------------------------

T0 = datetime(2026, 12, 1, 8, 0, 0)


def _ts(offset_seconds: int) -> str:
    return (T0 + timedelta(seconds=offset_seconds)).strftime("%Y-%m-%d %H:%M:%S")


def _date(offset_seconds: int) -> str:
    return (T0 + timedelta(seconds=offset_seconds)).strftime("%Y-%m-%d")


def _unknown_scope(status: str, row_count: int) -> dict[str, Any]:
    return {
        "protocol": auto_scope.PROTOCOL,
        "status": status,
        "coverage": "unknown",
        "can_judge_clinical_absence": False,
        "row_count": row_count,
        "publication": "receipt_unverified",
    }


class _RowsResult:
    def __init__(self, values: list[dict[str, Any]]) -> None:
        self._values = values

    def mappings(self) -> "_RowsResult":
        return self

    def all(self) -> list[dict[str, Any]]:
        return self._values


class _SyntheticCdmDb:
    def __init__(
        self,
        *,
        identity: Mapping[str, str],
        tables: Mapping[str, Sequence[Mapping[str, Any]]],
        table_columns: Mapping[str, Sequence[str]] | None = None,
        missing_tables: frozenset[str] = frozenset(),
    ) -> None:
        self.identity = dict(identity)
        self.missing_tables = set(missing_tables)
        self.tables: dict[str, list[dict[str, Any]]] = {}
        self.table_columns: dict[str, list[str]] = {}
        extra_cols = table_columns or {}
        for name, rows in tables.items():
            if name in self.missing_tables:
                continue
            self.tables[name] = [
                {**self.identity, **dict(r)} if "visit_id" not in r else dict(r)
                for r in rows
            ]
            cols = set(self.identity) | set(
                extra_cols.get(name, reader._SNAPSHOT_SOURCE_FIELDS.get(name, ()))
            )
            for r in self.tables[name]:
                cols.update(r.keys())
            self.table_columns[name] = sorted(cols)

    def get_columns(self, _schema: str, table: str) -> list[str]:
        if table in self.missing_tables or table not in self.table_columns:
            return []
        return list(self.table_columns[table])

    @contextmanager
    def connect(self):
        yield self

    def execute(self, statement: Any, params: Mapping[str, Any]) -> _RowsResult:
        sql = str(statement)
        match = re.search(r'FROM "cdm"\."([a-z_]+)"', sql)
        assert match is not None, f"Unexpected SQL: {sql}"
        table = match.group(1)
        if table in self.missing_tables or table not in self.tables:
            err = Exception(f'relation "cdm.{table}" does not exist')
            err.pgcode = "42P01"  # type: ignore[attr-defined]
            raise err
        rows = [
            row
            for row in self.tables[table]
            if all(row.get(k) == params[k] for k in ("institute_id", "patient_id", "visit_id"))
        ]
        if "LIKE :ct_name" in sql:
            rows = [
                r
                for r in rows
                if any(tok in str(r.get("order_name") or "").upper() for tok in ("CT", "MRI"))
                or any(tok in str(r.get("order_name") or "") for tok in ("磁共振", "核磁", "培养", "药敏"))
            ]
        select_part = sql.split("FROM", 1)[0]
        cols: list[tuple[str, str]] = []
        for token in select_part.replace("SELECT", "", 1).split(","):
            token = token.strip()
            as_match = re.search(r'"([a-z_]+)"\s+AS\s+"([a-z_]+)"', token, re.I)
            if as_match:
                cols.append((as_match.group(1), as_match.group(2)))
            else:
                col_match = re.search(r'"([a-z_]+)"', token)
                if col_match:
                    cols.append((col_match.group(1), col_match.group(1)))
        limit = int(params.get("limit_rows", len(rows) + 1))
        return _RowsResult([{alias: r.get(src) for src, alias in cols} for r in rows[:limit]])


class _StubModelDouble:
    """确定性模型替身：严禁真实调用外部模型。"""

    def __init__(self, relation: str = "supports") -> None:
        self.relation = relation
        self.calls: list[str] = []

    def supports_strict_json_schema(self) -> bool:
        return True

    async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(prompt)
        fmt = kwargs.get("response_format") or {}
        schema_name = ((fmt.get("json_schema") or {}).get("name")) if isinstance(fmt, dict) else ""
        if "discharge_medication" in str(schema_name) or "出院带药" in prompt:
            payload: dict[str, Any] = {
                "schema_version": "lx0609_discharge_medication_v2",
                "state": "no_medications",
                "items": [],
            }
        elif "routine_lab" in str(schema_name) or "门诊转抄" in prompt:
            payload = {
                "schema_version": "lx0609_routine_lab_transcription_v1",
                "state": "absent",
                "matched_slot_id": "",
                "report_date": "",
                "quote": "",
                "matched_item_count": 0,
            }
        elif "section_locator" in str(schema_name):
            payload = {
                "status": "missing",
                "heading_text": "",
                "section_text": "",
                "next_heading_text": "",
            }
        else:
            payload = {
                "chief_signal_kind": "localized_symptom_or_sign",
                "chief_complaint_signals": ["腹痛"],
                "anatomic_relation": self.relation,
                "laterality_relation": "not_applicable",
                "symptom_relation": "not_applicable",
                "disease_course_relation": "not_applicable",
                "disease_direction_relation": "not_applicable",
            }
        return {
            "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 16, "completion_tokens": 8, "total_tokens": 24},
        }


async def _run_rules(
    monkeypatch: pytest.MonkeyPatch,
    *,
    rule_ids: Sequence[str],
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
    scopes: Mapping[str, Mapping[str, Any]] | None = None,
    missing_tables: frozenset[str] = frozenset(),
    table_columns: Mapping[str, Sequence[str]] | None = None,
    identity: Mapping[str, str] | None = None,
    created_at: str = "2026-12-10 12:00:00",
    evaluation_as_of_date: str = "2026-12-10",
    horizon_policy: str = "authoritative_discharge",
    llm_client: Any = None,
    use_material_review: bool = True,
) -> dict[str, dict[str, Any]]:
    ident = dict(
        identity
        or {"institute_id": "SYN-CUST", "patient_id": "SYN-PAT", "visit_id": "SYN-VIS"}
    )
    db = _SyntheticCdmDb(
        identity=ident,
        tables=tables,
        table_columns=table_columns,
        missing_tables=missing_tables,
    )
    monkeypatch.setattr(reader.bundle_assembly, "engine", db)
    monkeypatch.setattr(reader.bundle_assembly, "_source_engine", lambda _schema=None: db)
    monkeypatch.setattr(reader.bundle_assembly, "_get_table_columns", db.get_columns)
    monkeypatch.setattr(reader, "_case_source_schema", lambda **_: "cdm")
    monkeypatch.setattr(snapshot_ctx, "source_binding", lambda _id: "syn-binding")

    scope_map = dict(scopes or {})

    def _row_reader(**kwargs: Any):
        res = reader.read_luxian_0609_snapshot_source_rows(**kwargs)
        sc = scope_map.get(kwargs["source_key"])
        if sc is not None:
            res = dc_replace(res, material_scope=dict(sc))
        return res

    session = build_luxian_0609_evidence_read_session(
        selected_rule_ids=tuple(rule_ids),
        **ident,
        source_schema="cdm",
        created_at=created_at,
        evaluation_as_of_date=evaluation_as_of_date,
        evaluation_horizon_policy=horizon_policy,
        row_reader=_row_reader,
    )

    material_state = {
        "schema": "cdm",
        "identity": [ident["institute_id"], ident["patient_id"], ident["visit_id"]],
        "binding": "syn-binding",
        "columns": dict(db.table_columns),
        "read_contract": {
            "table_identity_columns": {
                t: ["institute_id", "patient_id", "visit_id"] for t in db.table_columns
            }
        },
        "tables": dict(db.tables),
        "automatic_material": {"protocol": auto_scope.PROTOCOL, "sources": scope_map},
    }
    client = llm_client if llm_client is not None else _StubModelDouble()
    course_ids = tuple(r for r in rule_ids if r in {"LX0609-12-01-01", "LX0609-01-01-02"})
    exam_ids = tuple(
        r
        for r in rule_ids
        if r in {"LX0609-06-03-02", "LX0609-06-01-03", "LX0609-06-01-01", "LX0609-06-03-06"}
    )
    ext_ids = tuple(r for r in rule_ids if r in {"LX0609-04-02-06", "LX0609-08-01-02"})

    results: dict[str, dict[str, Any]] = {}
    ctx = material_review() if use_material_review else contextmanager(lambda: (yield))()
    with snapshot_ctx.activate(material_state), ctx:
        for fam_rules, executor in (
            (course_ids, execute_luxian_0609_native_course_quality_rules),
            (exam_ids, execute_luxian_0609_native_exam_lab_rules),
            (ext_ids, execute_luxian_0609_native_extended_document_rules),
        ):
            if not fam_rules:
                continue
            wrappers = [get_luxian_0609_rule(rid) for rid in fam_rules]
            execution = await executor(
                rule_ids=fam_rules,
                decision_rule_ids=fam_rules,
                wrapper_rules=wrappers,
                evidence_payload={},
                llm_client=client,
                evidence_snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
            reduced = bind_and_reduce_luxian_0609_rule_decisions(
                decisions=execution.decisions,
                expected_rule_ids=fam_rules,
                snapshot=session.snapshot,
                evidence_materials=session.materials,
            )
            canonicals = aggregate_luxian_0609_results(
                wrapper_rules=wrappers,
                execution_results=list(execution.results),
                reduced_decisions=reduced,
                delivery_mode=CANONICAL_RESULT_DELIVERY_MODE,
                customer_display_facts=execution.customer_display_facts,
                audit_context={
                    "visit_id": ident["visit_id"],
                    "model_name": "synthetic-stub",
                    "evidence_snapshot": session.snapshot,
                    "evidence_materials": session.materials,
                },
            )
            for item in canonicals:
                assert luxian_0609_customer_result_contract_holds(item)
                results[item["rule_id"]] = item
    return results


# ===========================================================================
# 一、P0-1：9 篇真实脱敏骨架 + 18 类单行/排版/防误判场景
# ===========================================================================


@pytest.mark.parametrize("case_key", ["A", "B", "C"])
def test_p0_1_real_export02_admission_and_first_course_skeletons_extract_cleanly(case_key: str) -> None:
    """固定 PROD-QC-1216-EXPORT-02 全部 6 篇入院/首程脱敏骨架作为永久回归输入。"""
    adm_secs = explicit_sections(
        REAL_SKELETONS[f"{case_key}_admission"],
        additional_headings=_RULE_016_ADMISSION_HEADINGS,
    )
    hpi = [body for label, body in adm_secs if label == "现病史"]
    assert len(hpi) == 1
    assert not hpi[0].startswith((":", "："))
    assert "既往史" not in hpi[0]

    fc_secs = explicit_sections(REAL_SKELETONS[f"{case_key}_first_course"])
    cc = [body for label, body in fc_secs if label == "病例特点"]
    assert len(cc) == 1
    assert not cc[0].startswith((":", "："))
    assert not _RULE_016_UNRESOLVED_HEADING.search(cc[0])

    # 入院诊断/初步诊断不再漏读，且不吞入医师签名
    diags = document_diagnoses(
        "admission_record_diagnosis",
        ({"document_id": f"{case_key}_ADM", "record_content": REAL_SKELETONS[f"{case_key}_admission"]},),
        (),
    )
    assert len(diags) >= 1
    assert all("医师签名" not in d["diagnosis_name"] for d in diags)

    # 出院记录均能识别出院医嘱/出院带药
    enriched = enrich_discharge_document({"document_id": f"{case_key}_DIS", "record_content": REAL_SKELETONS[f"{case_key}_discharge"]})
    assert enriched.get("discharge_order")
    assert "医师签名" not in enriched["discharge_order"]


def test_p0_1_all_18_synthetic_layout_and_guard_scenarios() -> None:
    """覆盖任务书第五节全部 18 类排版与防误分节合成场景。"""
    # 1. 标准多行文书
    s1 = dict(explicit_sections("主诉：腹痛3天。\n现病史：3天前腹痛。\n既往史：否认高血压。", additional_headings=_RULE_016_ADMISSION_HEADINGS))
    assert s1["现病史"] == "3天前腹痛。" and s1["既往史"] == "否认高血压。"

    # 2. 全文单行、栏目之间以空格分隔
    s2 = dict(explicit_sections("可靠程度：可靠   现病史：3天前出现腹痛   既往史：否认糖尿病   个人史：无烟酒嗜好", additional_headings=_RULE_016_ADMISSION_HEADINGS))
    assert s2["现病史"] == "3天前出现腹痛" and s2["既往史"] == "否认糖尿病" and s2["个人史"] == "无烟酒嗜好"

    # 3. 全文单行、栏目之间无空格（有明确标点或方括号边界可稳定提取；无任何分隔符的纯中文粘连按 R2 纪律收窄防误切）
    s3 = dict(explicit_sections("一般情况可靠。现病史：患者3天前无明显诱因腹痛。既往史：否认高血压。个人史：无烟酒嗜好", additional_headings=_RULE_016_ADMISSION_HEADINGS))
    assert s3["现病史"] == "患者3天前无明显诱因腹痛。" and s3["既往史"] == "否认高血压。" and s3["个人史"] == "无烟酒嗜好"
    s3_bracket = dict(explicit_sections("一般情况可靠【现病史】患者3天前腹痛【既往史】否认高血压"))
    assert s3_bracket["现病史"] == "患者3天前腹痛" and s3_bracket["既往史"] == "否认高血压"
    assert explicit_sections("一般情况可靠现病史：患者3天前腹痛") == ()

    # 4. 中文冒号与“：:”连续分隔符
    s4 = dict(explicit_sections("一般信息   现病史：:患者发热2天   既往史:：否认肝炎"))
    assert s4["现病史"] == "患者发热2天" and s4["既往史"] == "否认肝炎"

    # 5. 英文冒号
    s5 = dict(explicit_sections("可靠 现病史:患者咳嗽3天 既往史:无特殊"))
    assert s5["现病史"] == "患者咳嗽3天" and s5["既往史"] == "无特殊"

    # 6. 全角空格
    s6 = dict(explicit_sections("可靠\u3000\u3000现病史：\u3000患者胸闷1天\u3000\u3000既往史：无"))
    assert s6["现病史"] == "患者胸闷1天" and s6["既往史"] == "无"

    # 7. Tab 分隔
    s7 = dict(explicit_sections("可靠\t现病史：\t患者头痛2天\t既往史：\t无"))
    assert s7["现病史"] == "患者头痛2天" and s7["既往史"] == "无"

    # 8. 中文序号及数字编号栏目
    s8 = dict(explicit_sections("一、现病史：患者腹泻2天。 二、既往史：无特殊。 3.辅助检查：血常规正常。"))
    assert s8["现病史"] == "患者腹泻2天。" and s8["既往史"] == "无特殊。" and s8["辅助检查"] == "血常规正常。"

    # 9. HTML 标签和富文本
    s9 = dict(explicit_sections("<div><p>现病史：患者乏力5天</p><br/><p>既往史：无</p><style>现病史：假内容</style></div>"))
    assert s9["现病史"] == "患者乏力5天" and s9["既往史"] == "无"

    # 10. 栏目标题后接换行
    s10 = dict(explicit_sections("现病史：\n患者气促2天。\n既往史\n无高血压。"))
    assert s10["现病史"] == "患者气促2天。" and s10["既往史"] == "无高血压。"

    # 11. 同一栏目重复出现 -> 全部保留交上层判歧义，绝不静默丢弃
    s11 = [t for h, t in explicit_sections("现病史：第一段内容。 现病史：第二段内容。 既往史：无。") if h == "现病史"]
    assert len(s11) == 2

    # 12. 正文中自然提到“现病史”“病例特点”“辅助检查”等词 -> 不得误分节
    s12 = explicit_sections("现病史：结合现病史可知患者起病急，追问既往史无特殊，门诊拟完善辅助检查：血常规未见异常，详见病例特点分析。   既往史：否认高血压。")
    assert [h for h, _ in s12] == ["现病史", "既往史"]
    assert "结合现病史可知" in s12[0][1] and "门诊拟完善辅助检查：血常规未见异常" in s12[0][1]

    # 13. 上级医师引用其他文书栏目 -> 引号内与显式引述不得误分节
    s13_quote = explicit_sections('上级医师查房：参考原记录“现病史：患者3天前腹痛”，继续观察。')
    assert s13_quote == ()
    s13_ref = explicit_sections("上级医师查房：引用入院记录：现病史：患者3天前腹痛，同意治疗。")
    assert s13_ref == ()

    # 14. 栏目为空或只有模板占位（含连续冒号后直接接下一栏目）
    s14 = dict(explicit_sections("现病史：:   既往史：:否认高血压"))
    assert s14["现病史"] == "" and s14["既往史"] == "否认高血压"

    # 15 & 16 & 17 & 18 见下方 P0-2 端到端规则测试（截断、新旧字段共存、结构化为空+正文完整、未识别栏目歧义）
    # 嵌套连续标题“入院诊断:初步诊断：1、合成诊断”在 matches_document_diagnoses 下保持唯一有效诊断栏目
    nested_doc = {"document_id": "D_NESTED", "record_content": "。 ：入院诊断:初步诊断：1、急性阑尾炎 医师签名：合成甲"}
    diags = document_diagnoses("admission_record_diagnosis", (nested_doc,))
    assert len(diags) == 1 and diags[0]["diagnosis_name"] == "急性阑尾炎"
    assert matches_document_diagnoses("admission_record_diagnosis", nested_doc, diags) is True


# ===========================================================================
# 二、P0-2：LX0609-12-01-01 不合理复制病历 7 组正反例
# ===========================================================================


@pytest.mark.asyncio
async def test_p0_2_copy_rule_seven_positive_negative_and_layout_invariance(monkeypatch: pytest.MonkeyPatch) -> None:
    """覆盖任务书第六节 7 组正反例，严格保持“完全相同（1.0）”标准，仅改换行方式不得改变临床结论。"""
    hpi = "患者3天前无明显诱因出现右下腹持续性隐痛，伴恶心纳差，无发热寒战，今门诊拟急性阑尾炎收入院。"
    diff_cc = "1.中年男性，急性起病，右下腹痛3天。2.查体麦氏点压痛，无反跳痛。3.血常规白细胞升高。"

    async def _eval_copy(adm_row: dict[str, Any], fc_row: dict[str, Any]) -> tuple[str, str]:
        res = await _run_rules(
            monkeypatch,
            rule_ids=("LX0609-12-01-01",),
            tables={"admission_record": [adm_row], "first_course_record": [fc_row]},
            scopes={
                "admission_record": _unknown_scope("available", 1),
                "first_course_record": _unknown_scope("available", 1),
            },
        )
        item = res["LX0609-12-01-01"]
        return item["status"], item["reason_code"]

    # 1. 单行无换行现病史与病例特点完全相同 -> non_compliant
    adm_single = {"document_id": "A1", "history_of_present_illness": None, "record_content": f"一般信息   现病史：:{hpi}   既往史：:否认高血压。"}
    fc_same = {"document_id": "F1", "case_characteristic": None, "record_content": f"主诉腹痛3天。病例特点：:{hpi}   初步诊断：:急性阑尾炎"}
    assert await _eval_copy(adm_single, fc_same) == ("non_compliant", "requirement_violated")

    # 2. 正文明显不同（以及仅 1 处临床实质差异）-> compliant，绝不改宽为相似度规则
    fc_diff = {"document_id": "F2", "case_characteristic": None, "record_content": f"主诉腹痛3天。病例特点：:{diff_cc}   初步诊断：:急性阑尾炎"}
    assert await _eval_copy(adm_single, fc_diff) == ("compliant", "requirement_satisfied")
    fc_one_diff = {"document_id": "F2B", "case_characteristic": None, "record_content": f"主诉腹痛3天。病例特点：:{hpi.replace('3天', '5天')}   初步诊断：:急性阑尾炎"}
    assert await _eval_copy(adm_single, fc_one_diff) == ("compliant", "requirement_satisfied")

    # 3. 结构化字段为空但正文栏目唯一完整（含与结构化并存时结构化优先）
    adm_struct = {"document_id": "A3", "history_of_present_illness": hpi, "record_content": "一般信息   现病史：:不同正文   既往史：:无"}
    assert await _eval_copy(adm_struct, fc_same) == ("non_compliant", "requirement_violated")

    # 4. 栏目为空或仅模板占位 -> data_gap
    adm_empty = {"document_id": "A4", "history_of_present_illness": None, "record_content": "一般信息   现病史：:   既往史：:无"}
    assert await _eval_copy(adm_empty, fc_same) == ("data_gap", "required_field_missing")

    # 5. 栏目边界不可靠（重复现病史 / 内含未识别栏目）-> data_gap
    adm_dup = {"document_id": "A5", "history_of_present_illness": None, "record_content": f"现病史：:{hpi} 现病史：:{hpi} 既往史：:无"}
    assert await _eval_copy(adm_dup, fc_same) == ("data_gap", "required_field_missing")
    adm_ambig = {"document_id": "A5B", "history_of_present_illness": None, "record_content": f"现病史：:{hpi}   流行病学史：无疫区接触。   既往史：:无"}
    assert await _eval_copy(adm_ambig, fc_same) == ("data_gap", "required_field_missing")

    # 6. 文书作废或截断 -> data_gap
    adm_void = {"document_id": "A6", "document_status": "作废", "history_of_present_illness": None, "record_content": f"现病史：:{hpi}   既往史：:无"}
    assert await _eval_copy(adm_void, fc_same) == ("data_gap", "required_field_missing")
    adm_trunc = {"document_id": "A6B", "history_of_present_illness": None, "record_content": f"现病史：:{hpi}[内容截断]   既往史：:无"}
    assert await _eval_copy(adm_trunc, fc_same) == ("data_gap", "required_field_missing")

    # 7. 同一份正文仅修改换行方式（多行 vs 单行空格+双冒号），临床结果必须完全一致
    adm_multiline = {"document_id": "A7", "history_of_present_illness": None, "record_content": f"一般信息\n现病史：\n{hpi}\n既往史：\n否认高血压。"}
    fc_multiline = {"document_id": "F7", "case_characteristic": None, "record_content": f"主诉：腹痛3天。\n病例特点：\n{hpi}\n初步诊断：\n急性阑尾炎"}
    assert await _eval_copy(adm_multiline, fc_multiline) == await _eval_copy(adm_single, fc_same) == ("non_compliant", "requirement_violated")
    fc_diff_multiline = {"document_id": "F7B", "case_characteristic": None, "record_content": f"主诉：腹痛3天。\n病例特点：\n{diff_cc}\n初步诊断：\n急性阑尾炎"}
    assert await _eval_copy(adm_multiline, fc_diff_multiline) == await _eval_copy(adm_single, fc_diff) == ("compliant", "requirement_satisfied")


# ===========================================================================
# 三、P0-3：LX0609-01-01-02 主诉与第一诊断（模型替身验证）
# ===========================================================================


@pytest.mark.asyncio
async def test_p0_3_chief_complaint_single_line_and_strict_source_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证单行主诉不越界吞并现病史、单行入院诊断恢复可进入模型替身、绝不借用首程主诉或出院诊断。"""
    # 1. 单行入院记录含明确“主诉：:”与“现病史：:” -> 主诉提取长度准确（不吞并现病史）
    adm_with_cc = {
        "document_id": "ADM_CC_1",
        "chief_complaint": None,
        "record_content": (
            "一般信息   主诉：:右下腹痛3天   "
            "现病史：:患者3天前无明显诱因出现右下腹持续性隐痛，伴恶心纳差，无发热寒战。   "
            "入院诊断:：1、急性单纯性阑尾炎 医师签名：合成甲"
        ),
    }
    assert _lx018_complaint_text({"admission_record": [adm_with_cc]}) == "右下腹痛3天"
    stub = _StubModelDouble(relation="supports")
    res = await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-01-01-02",),
        tables={"admission_record": [adm_with_cc], "diagnosis": []},
        missing_tables=frozenset({"admission_record_diagnosis"}),
        scopes={"admission_record": _unknown_scope("available", 1), "diagnosis": _unknown_scope("empty_unconfirmed", 0)},
        llm_client=stub,
    )
    assert res["LX0609-01-01-02"]["status"] == "compliant"
    assert len(stub.calls) == 1

    # 2. 入院记录无主诉，即使首次病程有主诉，也绝不借用首次病程主诉替代入院记录主诉
    adm_no_cc = {
        "document_id": "ADM_NO_CC",
        "chief_complaint": None,
        "record_content": "一般信息   现病史：:患者腹痛3天。   入院诊断:：1、急性阑尾炎 医师签名：合成甲",
    }
    fc_has_cc = {
        "document_id": "FC_HAS_CC",
        "record_content": "主诉：右下腹痛3天。病例特点：:中年男性。",
    }
    stub2 = _StubModelDouble(relation="supports")
    res2 = await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-01-01-02",),
        tables={"admission_record": [adm_no_cc], "first_course_record": [fc_has_cc], "diagnosis": []},
        missing_tables=frozenset({"admission_record_diagnosis"}),
        scopes={
            "admission_record": _unknown_scope("available", 1),
            "first_course_record": _unknown_scope("available", 1),
            "diagnosis": _unknown_scope("empty_unconfirmed", 0),
        },
        llm_client=stub2,
    )
    assert (res2["LX0609-01-01-02"]["status"], res2["LX0609-01-01-02"]["reason_code"]) == ("data_gap", "required_field_missing")
    assert len(stub2.calls) == 0

    # 3. 仅有出院诊断（无入院诊断/初步诊断）时，绝不拿“出院诊断”替代入院第一诊断
    adm_only_dis_diag = {
        "document_id": "ADM_DIS_ONLY",
        "chief_complaint": "右下腹痛3天",
        "record_content": "主诉：右下腹痛3天   现病史：:患者腹痛3天。   出院诊断：1、急性阑尾炎",
    }
    res3 = await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-01-01-02",),
        tables={
            "admission_record": [adm_only_dis_diag],
            "diagnosis": [{"document_id": "ADM_DIS_ONLY", "diagnosis_type": "出院诊断", "diagnosis_name": "急性阑尾炎", "diagnosis_no": "1"}],
        },
        missing_tables=frozenset({"admission_record_diagnosis"}),
        scopes={"admission_record": _unknown_scope("available", 1), "diagnosis": _unknown_scope("available", 1)},
    )
    assert res3["LX0609-01-01-02"]["status"] == "data_gap"


# ===========================================================================
# 四、P0-4：LX0609-06-03-02 微生物培养报告完整性 12 组单变量实验
# ===========================================================================


def _culture_base_case(
    *,
    masters: Sequence[Mapping[str, Any]],
    items: Sequence[Mapping[str, Any]],
    orders: Sequence[Mapping[str, Any]] = (),
    include_report_id_col: bool = False,
    identity: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, list[str]]]:
    item_cols = [
        "document_id", "test_id", "test_no", "item_id", "item_code", "item_name",
        "result", "report_time", "report_status", "document_status", "record_content",
    ]
    if include_report_id_col:
        item_cols.append("report_id")
    tables = {
        "inpat_nondrug_order": list(orders),
        "labtest_master": list(masters),
        "labtest_item_report": list(items),
        "discharge_record": [{"document_id": "DIS1", "discharge_time": _ts(351155), "record_content": "出院记录"}],
    }
    scopes = {
        "inpat_nondrug_order": _unknown_scope("body_empty" if orders else "empty_unconfirmed", len(orders)),
        "inpat_nondrug_order.exam_lab_order": _unknown_scope("body_empty" if orders else "empty_unconfirmed", len(orders)),
        "labtest_master": _unknown_scope("body_empty" if masters else "empty_unconfirmed", len(masters)),
        "labtest_item_report": _unknown_scope("body_empty" if items else "empty_unconfirmed", len(items)),
        "discharge_record": _unknown_scope("available", 1),
    }
    cols = {
        "inpat_nondrug_order": ["order_id", "order_name", "order_type", "order_status", "prescribed_datetime", "carried_datetime"],
        "labtest_master": ["test_id", "test_no", "labtest_subject", "specimen", "request_datetime", "report_datetime", "verifier", "order_id", "labtest_result_status"],
        "labtest_item_report": item_cols,
    }
    return tables, scopes, cols


def _case_c_group(group_idx: int, *, test_id: str, specimen: str, item_label: str, result_val: str | None, report_time: str | None, report_status: str = "审核", with_report_id: bool = False) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    master = {
        "test_id": test_id,
        "test_no": None,
        "labtest_subject": "微生物室",
        "specimen": specimen,
        "request_datetime": _ts(10000 * group_idx),
        "report_datetime": report_time,
        "verifier": "审核员丙",
        "order_id": None,
        "labtest_result_status": None,
    }
    names = [
        item_label,
        "*真菌培养及鉴定MS4：",
        "*真菌培养及鉴定MS5：",
        "*细菌培养及鉴定MS法1：",
        "*细菌培养及鉴定MS法2：",
        "*细菌培养及鉴定MS法3：",
    ]
    rows: list[dict[str, Any]] = []
    for idx, nm in enumerate(names, 1):
        row: dict[str, Any] = {
            "document_id": f"C_CUL_{group_idx}_{idx}",
            "test_id": test_id,
            "test_no": None,
            "item_id": f"CI_{group_idx}_{idx}",
            "item_code": f"M{group_idx}{idx:02d}",
            "item_name": nm,
            "result": result_val if idx == 1 else None,
            "report_time": report_time,
            "report_status": report_status,
            "document_status": None,
            "record_content": None,
        }
        if with_report_id:
            row["report_id"] = f"REP_{group_idx}"
        rows.append(row)
    return master, rows


def test_p0_4_audited_status_guard_distinguishes_formal_vs_pending() -> None:
    """确认东华 LIS 正式“审核”态仅在含有效时间且无待审/作废信号时放行。"""
    ok_row = {"report_status": "审核", "report_time": "2026-12-03 10:00:00", "result": "铜绿假单胞菌"}
    assert is_formal_audited_report_status(ok_row, key="report_status") is True
    assert report_status_blocks_release(ok_row) is False

    # 无报告时间 -> 必须拦截
    no_time = {"report_status": "审核", "report_time": None, "result": "铜绿假单胞菌"}
    assert is_formal_audited_report_status(no_time, key="report_status") is False
    assert report_status_blocks_release(no_time) is True

    # 待审核 / 未审核 / 审核中 / 正文含培养中 -> 必须拦截
    for bad_state in ("待审核", "未审核", "审核中", "初步报告", "作废"):
        bad = {"report_status": bad_state, "report_time": "2026-12-03 10:00:00", "result": "铜绿假单胞菌"}
        assert report_status_blocks_release(bad) is True
    pending_body = {"report_status": "审核", "report_time": "2026-12-03 10:00:00", "result": "培养中，待最终报告"}
    assert report_status_blocks_release(pending_body) is True


@pytest.mark.asyncio
async def test_p0_4_culture_all_12_single_variable_experiments(monkeypatch: pytest.MonkeyPatch) -> None:
    """完整执行任务书第八节 12 项微生物培养单变量实验。"""
    # 实验 1：主表与明细具备可靠 test_id 关联，缺少 report_id 字段（病例 C 2×6 真实结构：每组仅 1 条非空，均“审核”）
    m1, r1 = _case_c_group(1, test_id="C308_TEST_1", specimen="痰", item_label="*痰一般细菌培养及鉴定", result_val="铜绿假单胞菌", report_time=_ts(140000), with_report_id=False)
    m2, r2 = _case_c_group(2, test_id="C308_TEST_2", specimen="灌洗液", item_label="*灌洗液一般细菌培养及鉴定", result_val="无致病菌生长", report_time=_ts(210000), with_report_id=False)
    t1, s1, c1 = _culture_base_case(masters=[m1, m2], items=[*r1, *r2], include_report_id_col=False)
    res1 = (await _run_rules(monkeypatch, rule_ids=("LX0609-06-03-02",), tables=t1, scopes=s1, table_columns=c1))["LX0609-06-03-02"]
    assert (res1["status"], res1["reason_code"]) == ("compliant", "requirement_satisfied")
    assert [e["issue_kind"] for e in res1["customer_display_facts"]["event_results"]] == ["report_present", "report_present"]

    # 实验 2：保持其余条件完全一致，仅增加 report_id -> 结论一致
    m1b, r1b = _case_c_group(1, test_id="C308_TEST_1", specimen="痰", item_label="*痰一般细菌培养及鉴定", result_val="铜绿假单胞菌", report_time=_ts(140000), with_report_id=True)
    m2b, r2b = _case_c_group(2, test_id="C308_TEST_2", specimen="灌洗液", item_label="*灌洗液一般细菌培养及鉴定", result_val="无致病菌生长", report_time=_ts(210000), with_report_id=True)
    t2, s2, c2 = _culture_base_case(masters=[m1b, m2b], items=[*r1b, *r2b], include_report_id_col=True)
    res2 = (await _run_rules(monkeypatch, rule_ids=("LX0609-06-03-02",), tables=t2, scopes=s2, table_columns=c2))["LX0609-06-03-02"]
    assert (res2["status"], res2["reason_code"]) == (res1["status"], res1["reason_code"])

    # 实验 3（R2 命名空间隔离合同）：
    # 3a) 同字段合法唯一替代：主表有 test_id=X/test_no=TNO_001，明细缺 test_id 但 test_no=TNO_001 唯一匹配 -> compliant
    m3_same = {**m1, "test_id": "X_3A", "test_no": "TNO_001"}
    r3_same = [{**row, "test_id": None, "test_no": "TNO_001"} for row in r1]
    t3a, s3a, c3a = _culture_base_case(masters=[m3_same], items=r3_same)
    res3a = (await _run_rules(monkeypatch, rule_ids=("LX0609-06-03-02",), tables=t3a, scopes=s3a, table_columns=c3a))["LX0609-06-03-02"]
    assert (res3a["status"], res3a["reason_code"]) == ("compliant", "requirement_satisfied")
    assert res3a["customer_display_facts"]["event_count"] == 1
    # 3b) 跨字段无合同仅凭字符串相等（主表仅 test_no=TNO_001、明细仅 test_id=TNO_001）-> 严格分命名空间保持待核
    m3_cross = {**m1, "test_id": None, "test_no": "TNO_001"}
    r3_cross = [{**row, "test_id": "TNO_001", "test_no": None} for row in r1]
    t3b, s3b, c3b = _culture_base_case(masters=[m3_cross], items=r3_cross)
    res3b = (await _run_rules(monkeypatch, rule_ids=("LX0609-06-03-02",), tables=t3b, scopes=s3b, table_columns=c3b))["LX0609-06-03-02"]
    assert (res3b["status"], res3b["reason_code"]) == ("data_gap", "association_failed")

    # 实验 4：同一检验申请包含培养、鉴定、药敏等多条项目 -> 合并计为 1 次事件
    r4 = [
        *r1,
        {"document_id": "C_AST_1", "test_id": "C308_TEST_1", "test_no": None, "item_id": "AST1", "item_code": "A01", "item_name": "头孢他啶(药敏)", "result": "敏感(S)", "report_time": _ts(140000), "report_status": "审核"},
        {"document_id": "C_AST_2", "test_id": "C308_TEST_1", "test_no": None, "item_id": "AST2", "item_code": "A02", "item_name": "美罗培南(药敏)", "result": "敏感(S)", "report_time": _ts(140000), "report_status": "审核"},
    ]
    t4, s4, c4 = _culture_base_case(masters=[m1], items=r4)
    res4 = (await _run_rules(monkeypatch, rule_ids=("LX0609-06-03-02",), tables=t4, scopes=s4, table_columns=c4))["LX0609-06-03-02"]
    assert res4["status"] == "compliant" and res4["customer_display_facts"]["event_count"] == 1

    # 实验 5：同一申请对应多份不同时间报告（均正式审核 -> 1事件合规；若含未审核初步报告 -> data_gap）
    r5_ok = [r1[0], {**r1[1], "result": "未见真菌生长", "report_time": _ts(260000), "report_status": "审核"}]
    t5a, s5a, c5a = _culture_base_case(masters=[m1], items=r5_ok)
    res5a = (await _run_rules(monkeypatch, rule_ids=("LX0609-06-03-02",), tables=t5a, scopes=s5a, table_columns=c5a))["LX0609-06-03-02"]
    assert res5a["status"] == "compliant" and res5a["customer_display_facts"]["event_count"] == 1
    r5_pending = [r1[0], {**r1[1], "result": "培养中，待最终报告", "report_time": _ts(260000), "report_status": "初步报告"}]
    t5b, s5b, c5b = _culture_base_case(masters=[m1], items=r5_pending)
    res5b = (await _run_rules(monkeypatch, rule_ids=("LX0609-06-03-02",), tables=t5b, scopes=s5b, table_columns=c5b))["LX0609-06-03-02"]
    assert res5b["status"] == "data_gap"

    # 实验 6：同一病例有多次独立培养，其中 1 次无结果（全空）-> 绝不因另 1 次有报告而判整例合规
    m6_empty, r6_empty = _case_c_group(2, test_id="C308_TEST_2", specimen="灌洗液", item_label="*灌洗液一般细菌培养及鉴定", result_val=None, report_time=_ts(210000))
    t6, s6, c6 = _culture_base_case(masters=[m1, m6_empty], items=[*r1, *r6_empty])
    res6 = (await _run_rules(monkeypatch, rule_ids=("LX0609-06-03-02",), tables=t6, scopes=s6, table_columns=c6))["LX0609-06-03-02"]
    assert res6["status"] == "data_gap"
    assert [e["event_status"] for e in res6["customer_display_facts"]["event_results"]] == ["compliant", "data_gap"]

    # 实验 7：跨申请同局部编号（同住院不同 order_id 碰撞）-> association_failed；跨病例同局部编号严格隔离
    m7_a = {**m1, "test_id": "LOCAL_1", "order_id": "ORD_A"}
    m7_b = {**m2, "test_id": "LOCAL_1", "order_id": "ORD_B"}
    r7_a = [{**r1[0], "test_id": "LOCAL_1"}]
    t7, s7, c7 = _culture_base_case(
        masters=[m7_a, m7_b],
        items=r7_a,
        orders=[
            {"order_id": "ORD_A", "order_name": "痰培养", "order_type": "检验", "order_status": "已执行", "prescribed_datetime": _ts(1000)},
            {"order_id": "ORD_B", "order_name": "灌洗液培养", "order_type": "检验", "order_status": "已执行", "prescribed_datetime": _ts(2000)},
        ],
    )
    res7 = (await _run_rules(monkeypatch, rule_ids=("LX0609-06-03-02",), tables=t7, scopes=s7, table_columns=c7))["LX0609-06-03-02"]
    assert (res7["status"], res7["reason_code"]) == ("data_gap", "association_failed")

    # 跨病例同局部编号：VIS-2 无自身报告，不得借用 VIS-1 的 LOCAL_1
    t7_cross, s7_cross, c7_cross = _culture_base_case(
        masters=[{**m1, "institute_id": "SYN-CUST", "patient_id": "P1", "visit_id": "VIS-1", "test_id": "LOCAL_1"}],
        items=[{**r1[0], "institute_id": "SYN-CUST", "patient_id": "P1", "visit_id": "VIS-1", "test_id": "LOCAL_1"}],
        orders=[{"institute_id": "SYN-CUST", "patient_id": "P2", "visit_id": "VIS-2", "order_id": "ORD_2", "order_name": "痰细菌培养", "order_type": "检验", "order_status": "已执行", "prescribed_datetime": _ts(1000)}],
    )
    res7_cross = (await _run_rules(
        monkeypatch, rule_ids=("LX0609-06-03-02",), tables=t7_cross, scopes=s7_cross, table_columns=c7_cross,
        identity={"institute_id": "SYN-CUST", "patient_id": "P2", "visit_id": "VIS-2"},
    ))["LX0609-06-03-02"]
    assert res7_cross["status"] == "data_gap"

    # 实验 8：缺少报告时间（即使 report_status="审核" 且 result 非空）-> data_gap
    m8, r8 = _case_c_group(1, test_id="C308_TEST_8", specimen="痰", item_label="*痰一般细菌培养及鉴定", result_val="铜绿假单胞菌", report_time=None)
    t8, s8, c8 = _culture_base_case(masters=[m8], items=r8)
    res8 = (await _run_rules(monkeypatch, rule_ids=("LX0609-06-03-02",), tables=t8, scopes=s8, table_columns=c8))["LX0609-06-03-02"]
    assert (res8["status"], res8["reason_code"]) == ("data_gap", "required_field_missing")

    # 实验 9：有培养医嘱但没有可用培养报告 -> data_gap
    t9, s9, c9 = _culture_base_case(
        masters=[], items=[],
        orders=[{"order_id": "ORD_9", "order_name": "痰一般细菌培养及药敏", "order_type": "检验", "order_status": "已执行", "prescribed_datetime": _ts(1000)}],
    )
    res9 = (await _run_rules(monkeypatch, rule_ids=("LX0609-06-03-02",), tables=t9, scopes=s9, table_columns=c9))["LX0609-06-03-02"]
    assert (res9["status"], res9["reason_code"]) == ("data_gap", "target_report_missing")

    # 实验 10 & 11：无培养证据 + 名称相近的非培养普通项目 -> 0 培养事件（绝不误识别为培养）
    t10, s10, c10 = _culture_base_case(
        masters=[{"test_id": "NC1", "test_no": None, "labtest_subject": "临检实验室", "specimen": "血清", "request_datetime": _ts(1000), "report_datetime": _ts(4000), "order_id": None, "labtest_result_status": None}],
        items=[
            {"document_id": "NC_1", "test_id": "NC1", "test_no": None, "item_id": "N1", "item_code": "X1", "item_name": "*肺炎支原体抗体检测", "result": "阴性", "report_time": _ts(4000), "report_status": "审核"},
            {"document_id": "NC_2", "test_id": "NC1", "test_no": None, "item_id": "N2", "item_code": "X2", "item_name": "*病毒核酸PCR检测", "result": "阴性", "report_time": _ts(4000), "report_status": "审核"},
            {"document_id": "NC_3", "test_id": "NC1", "test_no": None, "item_id": "N3", "item_code": "X3", "item_name": "*尿素测定", "result": "5.1", "report_time": _ts(4000), "report_status": "审核"},
        ],
    )
    res10 = (await _run_rules(monkeypatch, rule_ids=("LX0609-06-03-02",), tables=t10, scopes=s10, table_columns=c10))["LX0609-06-03-02"]
    assert res10["customer_display_facts"]["event_count"] == 0

    # 实验 12：项目输入顺序反转 -> 结果完全一致
    t12, s12, c12 = _culture_base_case(masters=[m2, m1], items=list(reversed([*r1, *r2])))
    res12 = (await _run_rules(monkeypatch, rule_ids=("LX0609-06-03-02",), tables=t12, scopes=s12, table_columns=c12))["LX0609-06-03-02"]
    assert (res12["status"], res12["reason_code"]) == (res1["status"], res1["reason_code"])
    assert res12["customer_display_facts"]["event_results"] == res1["customer_display_facts"]["event_results"]


# ===========================================================================
# 五、P1：尿常规（06-03-06）、死亡（04-02-06）、出院带药（08-01-02）与双角色读回
# ===========================================================================


@pytest.mark.asyncio
async def test_p1_urine_routine_48h_boundary_panel_and_no_cross_report_stitching(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 06-03-06：48h 精确边界、生化尿素/尿酸隔离、同报告 10 项“审核”合规、禁跨报告拼凑。"""
    urine_10 = [
        ("AA081", "*白细胞", "阴性"), ("AA082", "*酮体定性", "阴性"), ("AA083", "*亚硝酸盐", "阴性"),
        ("AA084", "*尿胆原定性", "Normal"), ("AA085", "*尿胆红素定性", "阴性"), ("AA086", "*尿葡萄糖", "阴性"),
        ("AA087", "*尿比重", "1.020"), ("AA088", "*隐血", "阴性"), ("AA089", "*尿蛋白定性", "阴性"), ("AA090", "*酸碱度", "6.0"),
    ]

    def _urine_tables(stay_sec: int, masters: list[dict[str, Any]], items: list[dict[str, Any]]):
        return (
            {
                "inpat_registration": [],
                "admission_record": [{"document_id": "A1", "document_status": "正常", "admission_datetime": _ts(0), "record_content": "入院记录"}],
                "discharge_record": [{"document_id": "D1", "document_status": "正常", "discharge_time": _ts(stay_sec), "record_content": "出院记录"}],
                "first_course_record": [], "daily_course_record": [], "senior_course_record": [],
                "labtest_master": masters, "labtest_item_report": items,
            },
            {
                "inpat_registration": _unknown_scope("empty_unconfirmed", 0),
                "admission_record": _unknown_scope("available", 1),
                "discharge_record": _unknown_scope("available", 1),
                "first_course_record": _unknown_scope("empty_unconfirmed", 0),
                "daily_course_record": _unknown_scope("empty_unconfirmed", 0),
                "senior_course_record": _unknown_scope("empty_unconfirmed", 0),
                "labtest_master": _unknown_scope("body_empty", len(masters)),
                "labtest_item_report": _unknown_scope("body_empty", len(items)),
                "labtest_item_report.routine_panel": _unknown_scope("body_empty", len(items)),
            },
        )

    # 1. 恰好 48 小时（172800s）-> not_applicable；超过 48 小时（病例 A = 190237s）仅尿素/尿酸 -> data_gap
    t_48h, s_48h = _urine_tables(172800, [], [])
    r_48h = (await _run_rules(monkeypatch, rule_ids=("LX0609-06-03-06",), tables=t_48h, scopes=s_48h, created_at=_ts(176400), evaluation_as_of_date=_date(176400)))["LX0609-06-03-06"]
    assert r_48h["status"] == "not_applicable"

    t_bio, s_bio = _urine_tables(
        190237,
        [{"test_id": "A_T1", "labtest_subject": "生化实验室", "report_datetime": _ts(7200), "labtest_result_status": None}],
        [
            {"document_id": "B1", "test_id": "A_T1", "item_code": "BC001", "item_name": "*尿素测定", "result": "5.2", "report_time": _ts(7200), "report_status": "审核"},
            {"document_id": "B2", "test_id": "A_T1", "item_code": "BC002", "item_name": "*尿酸测定", "result": "312", "report_time": _ts(7200), "report_status": "审核"},
        ],
    )
    r_bio = (await _run_rules(monkeypatch, rule_ids=("LX0609-06-03-06",), tables=t_bio, scopes=s_bio, created_at=_ts(194000), evaluation_as_of_date=_date(194000)))["LX0609-06-03-06"]
    assert (r_bio["status"], r_bio["reason_code"]) == ("data_gap", "required_field_missing")

    # 2. 同报告完整 10 项且 report_status="审核" -> compliant
    full_items = [
        {"document_id": f"U_{c}", "test_id": "B_U1", "item_code": c, "item_name": n, "result": v, "report_time": _ts(8000), "report_status": "审核"}
        for c, n, v in urine_10
    ]
    t_full, s_full = _urine_tables(
        190237,
        [{"test_id": "B_U1", "labtest_subject": "临检实验室", "report_datetime": _ts(8000), "labtest_result_status": None}],
        full_items,
    )
    r_full = (await _run_rules(monkeypatch, rule_ids=("LX0609-06-03-06",), tables=t_full, scopes=s_full, created_at=_ts(194000), evaluation_as_of_date=_date(194000)))["LX0609-06-03-06"]
    assert (r_full["status"], r_full["reason_code"]) == ("compliant", "requirement_satisfied")

    # 3. 10 项拆散在两份不同报告（5项 + 5项）-> 严禁拼凑为完整报告，必须保持 data_gap
    split_items = [
        {**item, "test_id": "B_U1" if idx < 5 else "B_U2", "report_time": _ts(8000 if idx < 5 else 9000)}
        for idx, item in enumerate(full_items)
    ]
    t_split, s_split = _urine_tables(
        190237,
        [
            {"test_id": "B_U1", "labtest_subject": "临检实验室", "report_datetime": _ts(8000), "labtest_result_status": None},
            {"test_id": "B_U2", "labtest_subject": "临检实验室", "report_datetime": _ts(9000), "labtest_result_status": None},
        ],
        split_items,
    )
    r_split = (await _run_rules(monkeypatch, rule_ids=("LX0609-06-03-06",), tables=t_split, scopes=s_split, created_at=_ts(194000), evaluation_as_of_date=_date(194000)))["LX0609-06-03-06"]
    assert r_split["status"] == "data_gap"


@pytest.mark.asyncio
async def test_p1_death_fail_closed_discharge_med_rx01_and_dual_role_readback(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 04-02-06 不凭空死亡表判存活、08-01-02 正向对照与 RX01 兼容、以及管理员/医生双角色 SQLite 读回一致。"""
    # 1. 04-02-06：cdm-auto-v1 下登记 0 行且死亡表 empty_unconfirmed：
    #    1a) 缺少明确存活转归（转归未知）-> 仍 fail-closed 保留 source_readiness_unproven（绝不凭空死亡表判存活）
    res_death = (await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-04-02-06",),
        tables={
            "inpat_registration": [],
            "death_record": [],
            "death_discussion": [],
            "admission_record": [{"document_id": "A1", "document_status": "正常", "admission_datetime": _ts(0), "record_content": "入院记录"}],
            "discharge_record": [{"document_id": "D1", "document_status": "正常", "document_title": "出院记录", "discharge_time": _ts(190237), "record_content": "出院情况：:转归未知，今日出院。出院医嘱：:定期复查。"}],
        },
        scopes={
            "inpat_registration": _unknown_scope("empty_unconfirmed", 0),
            "death_record": _unknown_scope("empty_unconfirmed", 0),
            "death_discussion": _unknown_scope("empty_unconfirmed", 0),
            "admission_record": _unknown_scope("available", 1),
            "discharge_record": _unknown_scope("available", 1),
        },
    ))["LX0609-04-02-06"]
    assert (res_death["status"], res_death["reason_code"]) == ("data_gap", "source_readiness_unproven")

    #    1b) 仅自由文本出院情况且无模型时仍 fail-closed 保留 source_readiness_unproven（严禁自由文本正则快放行）
    res_death_free_text = (await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-04-02-06",),
        tables={
            "inpat_registration": [],
            "death_record": [],
            "death_discussion": [],
            "admission_record": [{"document_id": "A1", "document_status": "正常", "admission_datetime": _ts(0), "record_content": "入院记录"}],
            "discharge_record": [{"document_id": "D1", "document_status": "正常", "document_title": "出院记录", "discharge_time": _ts(190237), "record_content": "出院情况：:患者好转。出院医嘱：:定期复查。"}],
        },
        scopes={
            "inpat_registration": _unknown_scope("empty_unconfirmed", 0),
            "death_record": _unknown_scope("empty_unconfirmed", 0),
            "death_discussion": _unknown_scope("empty_unconfirmed", 0),
            "admission_record": _unknown_scope("available", 1),
            "discharge_record": _unknown_scope("available", 1),
        },
    ))["LX0609-04-02-06"]
    assert (res_death_free_text["status"], res_death_free_text["reason_code"]) == ("data_gap", "source_readiness_unproven")

    #    1c) 权威结构化转归列明确为「好转」且同次住院入/出院记录完整一致 -> 允许安全判 not_applicable
    res_death_alive = (await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-04-02-06",),
        tables={
            "inpat_registration": [],
            "death_record": [],
            "death_discussion": [],
            "admission_record": [{"document_id": "A1", "document_status": "正常", "admission_datetime": _ts(0), "record_content": "入院记录"}],
            "discharge_record": [{"document_id": "D1", "document_status": "正常", "document_title": "出院记录", "discharge_time": _ts(190237), "condition_transform": "好转", "record_content": "出院情况：:患者好转。出院医嘱：:定期复查。"}],
        },
        scopes={
            "inpat_registration": _unknown_scope("empty_unconfirmed", 0),
            "death_record": _unknown_scope("empty_unconfirmed", 0),
            "death_discussion": _unknown_scope("empty_unconfirmed", 0),
            "admission_record": _unknown_scope("available", 1),
            "discharge_record": _unknown_scope("available", 1),
        },
    ))["LX0609-04-02-06"]
    assert (res_death_alive["status"], res_death_alive["reason_code"]) == ("not_applicable", "trigger_absent_complete")

    # 2. 08-01-02：RX01 正式处方接入后，漏写处方药物应明确指出药名；无正式处方时不得凭空判无需带药
    rx_tables = {
        "discharge_record": [{
            "document_id": "DIS_RX",
            "document_status": "正常",
            "document_title": "出院记录",
            "discharge_time": _ts(190237),
            "discharge_order": None,
            "record_content": (
                "出院情况：:好转。：:：:出院医嘱：:1.定期复查。2.出院带药："
                "药品名称：阿莫西林胶囊；用药剂量：0.5g；给药途径：口服；用药时间：每日三次共5天。医师签名：:合成甲"
            ),
        }],
        "inpat_prescription": [{"prescription_id": "RX01", "order_type": "出院带药", "order_status": "执行", "is_deleted": 0}],
        "inpat_prescription_item": [
            {"prescription_id": "RX01", "prescription_item_id": "RXI1", "generic_name": "阿莫西林胶囊", "brand_name": "", "drug_apply_method": "口服", "dose_form": "胶囊", "is_deleted": 0},
            {"prescription_id": "RX01", "prescription_item_id": "RXI2", "generic_name": "奥美拉唑肠溶胶囊", "brand_name": "", "drug_apply_method": "口服", "dose_form": "胶囊", "is_deleted": 0},
        ],
    }
    res_rx = (await _run_rules(
        monkeypatch,
        rule_ids=("LX0609-08-01-02",),
        tables=rx_tables,
        scopes={
            "discharge_record": _unknown_scope("available", 1),
            "inpat_prescription": _unknown_scope("available", 1),
            "inpat_prescription_item": _unknown_scope("available", 2),
        },
    ))["LX0609-08-01-02"]
    assert res_rx["status"] == "non_compliant"
    assert "奥美拉唑肠溶胶囊" in (res_rx["customer_display_facts"].get("missing_drug_names") or [])

    # 3. 管理员与医生双角色 SQLite CanonicalResultStore 持久化 + 安全投影读回
    table = workspace._record_result_envelopes_table().to_metadata(MetaData(), schema=None)
    engine = create_engine("sqlite://")
    table.metadata.create_all(engine)
    store = CanonicalResultStore(table)
    try:
        with Session(engine) as db:
            store.replace_for_job(
                db,
                job_row={
                    "id": "JOB-ADAPT-01",
                    "created_by": "auditor",
                    "filters_json": json.dumps({"rule_set_key": "luxian_0609_qc_v1", "rule_set_version": "2026-06-09"}),
                },
                items=[
                    {**res_rx, "record_id": "SYN-VIS", "visit_id": "SYN-VIS", "institute_id": "SYN-CUST", "patient_id": "SYN-PAT"},
                    {**res_death, "record_id": "SYN-VIS", "visit_id": "SYN-VIS", "institute_id": "SYN-CUST", "patient_id": "SYN-PAT"},
                ],
                now=datetime(2026, 12, 17, 8, 0, 0),
                projection_key="synthetic-hmac-key",
                projector=lambda raw: envelope_item_from_rule_result(raw, hmac_key="synthetic-hmac-key"),
            )
            db.commit()
        with Session(engine) as db:
            loaded = store.load_selected(
                db,
                root_job_id="JOB-ADAPT-01",
                institute_id="SYN-CUST",
                patient_id="SYN-PAT",
                visit_id="SYN-VIS",
                rule_set_key="luxian_0609_qc_v1",
                rule_set_version="2026-06-09",
            )["items"]
        by_rule = {item["rule_id"]: item for item in loaded}
        assert by_rule["LX0609-08-01-02"]["status"] == "non_compliant"
        assert by_rule["LX0609-04-02-06"]["status"] == "data_gap"
        # 医生端安全投影验证（无内部词泄露、确定性问题可交付、data_gap 与管理员视角区分）
        doc_rx = workspace.project_customer_safe_result_item(
            {**by_rule["LX0609-08-01-02"], "institute_id": "SYN-CUST", "patient_id": "SYN-PAT", "visit_id": "SYN-VIS"},
            hmac_key="synthetic-hmac-key",
        )
        assert doc_rx is not None and doc_rx["status"] == "non_compliant"
        doc_gap = workspace.project_customer_safe_result_item(
            {**by_rule["LX0609-04-02-06"], "institute_id": "SYN-CUST", "patient_id": "SYN-PAT", "visit_id": "SYN-VIS"},
            hmac_key="synthetic-hmac-key",
        )
        assert doc_gap is not None and doc_gap["status"] == "data_gap"
    finally:
        engine.dispose()


# ===========================================================================
# 六、MEDQC-BIZ-ADAPT-01-R2：Codex 独立复审三类反例与完整边界永久回归矩阵
# ===========================================================================


@pytest.mark.asyncio
async def test_r2_p0_1_culture_namespace_and_conflict_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    """R2 P0-1：覆盖任务书 4.3 全部 10 组键值矩阵、“审核/已审核”对照、作废/待审冲突与独立报告保留。"""
    m_base, items_base = _case_c_group(
        1,
        test_id="X",
        specimen="痰",
        item_label="*痰一般细菌培养及鉴定",
        result_val="铜绿假单胞菌",
        report_time=_ts(140000),
    )

    async def _eval(masters: Sequence[Mapping[str, Any]], items: Sequence[Mapping[str, Any]], *, include_report_id: bool = False):
        t, s, c = _culture_base_case(masters=masters, items=items, include_report_id_col=include_report_id)
        return (await _run_rules(monkeypatch, rule_ids=("LX0609-06-03-02",), tables=t, scopes=s, table_columns=c))["LX0609-06-03-02"]

    # 1. X/Y vs X/Y -> 合规正对照（审核 & 已审核）
    for st in ("审核", "已审核"):
        r = await _eval([dict(m_base, test_id="X", test_no="Y")], [dict(x, test_id="X", test_no="Y", report_status=st) for x in items_base])
        assert (r["status"], r["reason_code"]) == ("compliant", "requirement_satisfied")

    # 2. X/Y vs 空/Y -> 同字段唯一合法回退，合规
    r_fb = await _eval([dict(m_base, test_id="X", test_no="Y")], [dict(x, test_id=None, test_no="Y") for x in items_base])
    assert (r_fb["status"], r_fb["reason_code"]) == ("compliant", "requirement_satisfied")

    # 3. Codex 反例一 & 反例三：X/Y vs 空/X（审核 & 已审核）-> 严禁命名空间碰撞，必须 association_failed
    for st in ("审核", "已审核"):
        r_col = await _eval([dict(m_base, test_id="X", test_no="Y")], [dict(x, test_id=None, test_no="X", report_status=st) for x in items_base])
        assert (r_col["status"], r_col["reason_code"]) == ("data_gap", "association_failed")
        assert all(e["event_status"] == "data_gap" for e in r_col["customer_display_facts"]["event_results"])

    # 4. Codex 反例二：X/Y vs X/Z -> 同名非空 test_no 显式矛盾，必须 association_failed
    r_tno_conflict = await _eval([dict(m_base, test_id="X", test_no="Y")], [dict(x, test_id="X", test_no="Z") for x in items_base])
    assert (r_tno_conflict["status"], r_tno_conflict["reason_code"]) == ("data_gap", "association_failed")

    # 5. X/Y vs Z/Y -> 同名非空 test_id 显式矛盾，绝不判合规
    r_tid_conflict = await _eval([dict(m_base, test_id="X", test_no="Y")], [dict(x, test_id="Z", test_no="Y") for x in items_base])
    assert r_tid_conflict["status"] == "data_gap"

    # 6. X/Y vs 空/空 -> 待核
    r_empty_keys = await _eval([dict(m_base, test_id="X", test_no="Y")], [dict(x, test_id=None, test_no=None) for x in items_base])
    assert r_empty_keys["status"] == "data_gap"

    # 7. X/Y、Z/Y vs 空/Y -> 多主表共享同一 test_no，关联歧义待核
    r_ambig = await _eval(
        [dict(m_base, test_id="X", test_no="Y"), dict(m_base, test_id="Z", test_no="Y")],
        [dict(x, test_id=None, test_no="Y") for x in items_base],
    )
    assert (r_ambig["status"], r_ambig["reason_code"]) == ("data_gap", "association_failed")

    # 8. X/空 vs X/空 -> 正常关联
    r_only_tid = await _eval([dict(m_base, test_id="X", test_no=None)], [dict(x, test_id="X", test_no=None) for x in items_base])
    assert (r_only_tid["status"], r_only_tid["reason_code"]) == ("compliant", "requirement_satisfied")

    # 9. 独立事件隔离：事件1有效（X/Y vs X/Y）+ 事件2冲突（A/B vs A/C）-> 整例待核但保留事件1的已确认合规事实
    m2, items2 = _case_c_group(2, test_id="A", specimen="灌洗液", item_label="*灌洗液一般细菌培养及鉴定", result_val="无致病菌生长", report_time=_ts(210000))
    r_mixed = await _eval(
        [dict(m_base, test_id="X", test_no="Y"), dict(m2, test_id="A", test_no="B")],
        [*(dict(x, test_id="X", test_no="Y") for x in items_base), *(dict(x, test_id="A", test_no="C") for x in items2)],
    )
    assert (r_mixed["status"], r_mixed["reason_code"]) == ("data_gap", "association_failed")
    ev_states = sorted(e["event_status"] for e in r_mixed["customer_display_facts"]["event_results"])
    assert ev_states == ["compliant", "data_gap"]

    # 10. 重复记录、不同 report_id/不同报告时间、作废报告与审核/待审核冲突
    r_dup = await _eval(
        [dict(m_base, test_id="X", test_no="Y"), dict(m_base, test_id="X", test_no="Y")],
        [*(dict(x, test_id="X", test_no="Y", report_id="R1") for x in items_base), dict(items_base[0], test_id="X", test_no="Y", report_id="R2", report_time=_ts(150000))],
        include_report_id=True,
    )
    assert (r_dup["status"], r_dup["reason_code"]) == ("compliant", "requirement_satisfied")

    r_void = await _eval([dict(m_base, test_id="X", test_no="Y")], [dict(x, test_id="X", test_no="Y", report_status="作废") for x in items_base])
    assert r_void["status"] != "compliant"

    r_pending_mix = await _eval(
        [dict(m_base, test_id="X", test_no="Y")],
        [dict(items_base[0], test_id="X", test_no="Y", report_status="审核"), dict(items_base[1], test_id="X", test_no="Y", report_status="待审核")],
    )
    assert r_pending_mix["status"] == "data_gap"


@pytest.mark.asyncio
async def test_r2_p0_2_external_excerpt_quotes_and_pure_structure_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """R2 P0-2：纯文书结构边界防外院摘录/任意外层标签嵌套/跨行引号误判，且确认零关键词黑名单。"""
    from app.services.luxian_0609 import cache_document_source_adapter as adapter

    # 确认已彻底删除关键词黑名单
    assert not hasattr(adapter, "_PROSE_LEADIN_PREFIXES")

    hpi = "患者3天前无明显诱因出现右下腹持续性隐痛，伴恶心纳差，无发热寒战，今门诊拟急性阑尾炎收入院。"

    async def _eval_copy(adm_content: str, *, adm_status: str = "正常", fc_content: str | None = None, fc_struct: str | None = hpi):
        res = await _run_rules(
            monkeypatch,
            rule_ids=("LX0609-12-01-01",),
            tables={
                "admission_record": [{"document_id": "A", "document_status": adm_status, "history_of_present_illness": None, "record_content": adm_content}],
                "first_course_record": [{"document_id": "F", "document_status": "正常", "case_characteristic": fc_struct, "record_content": fc_content or f"病例特点：{hpi}"}],
            },
            scopes={
                "admission_record": _unknown_scope("available", 1),
                "first_course_record": _unknown_scope("available", 1),
            },
        )
        item = res["LX0609-12-01-01"]
        return item["status"], item["reason_code"]

    # 1. Codex 原始反例：外院病历摘录：现病史：<相同内容> -> 必须 data_gap，绝不产生复制指控
    assert await _eval_copy(f"外院病历摘录：现病史：{hpi}") == ("data_gap", "required_field_missing")
    # 2. 任意未识别外层标签嵌套（零黑名单通用性验证）：其他病史摘要：现病史： / 某科室记录：   现病史：
    assert await _eval_copy(f"其他病史摘要：现病史：{hpi}") == ("data_gap", "required_field_missing")
    assert await _eval_copy(f"某科室记录：   现病史：{hpi}") == ("data_gap", "required_field_missing")
    # 3. 普通带引号历史文书片段 & 多行引号内部独立标题 -> 绝不误提取
    assert await _eval_copy(f'外院记录“现病史：{hpi}”') == ("data_gap", "required_field_missing")
    assert await _eval_copy(f"外院记录：\n“\n现病史：{hpi}\n”") == ("data_gap", "required_field_missing")
    # 4. 正文自然描述出现栏目名（无分隔或无冒号）-> 不误分节
    assert await _eval_copy(f"结合现病史：{hpi}") == ("data_gap", "required_field_missing")
    assert await _eval_copy(f"患者现病史较长，{hpi}") == ("data_gap", "required_field_missing")
    # 5. 当前文书同时存在真实顶层栏目与引号内引用栏目 -> 正确提取真实栏目，不因引号内词重复而崩溃
    both_text = f'一般信息   现病史：:患者本次因发热入院，参考外院记录“现病史：{hpi}”，今来院。   既往史：:否认高血压。'
    assert await _eval_copy(both_text) == ("compliant", "requirement_satisfied")
    # 6. 客户医院单行空格+连用冒号与标准独立成行完全复制 -> 仍准确判 non_compliant
    assert await _eval_copy(f"一般信息   现病史：:{hpi}   既往史：:否认高血压。") == ("non_compliant", "requirement_violated")
    assert await _eval_copy(f"现病史：{hpi}") == ("non_compliant", "requirement_violated")
    assert await _eval_copy(f"一般信息，   现病史：:{hpi}   既往史：:无") == ("non_compliant", "requirement_violated")
    assert await _eval_copy(f"一般信息-   现病史：:{hpi}   既往史：:无") == ("non_compliant", "requirement_violated")
    # 7. 仅 1 处实质差异 -> compliant（严禁降级为相似度）
    assert await _eval_copy(f"一般信息   现病史：:{hpi.replace('3天', '4天')}   既往史：:无") == ("compliant", "requirement_satisfied")


@pytest.mark.asyncio
async def test_r2_p1_1_unified_chief_complaint_zero_llm_on_invalid(monkeypatch: pytest.MonkeyPatch) -> None:
    """R2 P1-1：统一主诉提取入口、删除旧正则回退，缺/空/引用/重复主诉严格 0 次模型调用且不触发 technical_error。"""
    from app.services.luxian_0609.course_quality import rule_018

    # 确认旧宽松正则已彻底删除
    assert not hasattr(rule_018, "_COMPLAINT_VALUE_PATTERN")

    async def _eval_cc(adm_row: dict[str, Any], *, first_course_rows: list[dict[str, Any]] | None = None, diag_rows: list[dict[str, Any]] | None = None):
        stub = _StubModelDouble(relation="supports")
        tables: dict[str, Any] = {"admission_record": [adm_row], "diagnosis": diag_rows or []}
        scopes: dict[str, Any] = {
            "admission_record": _unknown_scope("available", 1),
            "diagnosis": _unknown_scope("available" if diag_rows else "empty_unconfirmed", len(diag_rows or ())),
        }
        if first_course_rows is not None:
            tables["first_course_record"] = first_course_rows
            scopes["first_course_record"] = _unknown_scope("available", len(first_course_rows))
        res = await _run_rules(
            monkeypatch,
            rule_ids=("LX0609-01-01-02",),
            tables=tables,
            missing_tables=frozenset({"admission_record_diagnosis"}),
            scopes=scopes,
            llm_client=stub,
        )
        return res["LX0609-01-01-02"], len(stub.calls)

    diag_tail = "\n入院诊断：1、急性单纯性阑尾炎 医师签名：合成甲"

    # A. 合法场景（结构化、标准多行、单行空格紧邻、单行句号紧邻）-> 1 次模型替身调用且合规
    for row in (
        {"document_id": "A1", "chief_complaint": "右下腹痛3天", "record_content": f"现病史：3天前腹痛。{diag_tail}"},
        {"document_id": "A2", "record_content": f"主诉：右下腹痛3天。\n现病史：3天前腹痛。{diag_tail}"},
        {"document_id": "A3", "record_content": f"一般信息   主诉：:右下腹痛3天   现病史：:3天前腹痛。{diag_tail}"},
        {"document_id": "A4", "record_content": f"主诉：右下腹痛3天。现病史：3天前腹痛。{diag_tail}"},
    ):
        item, calls = await _eval_cc(row)
        assert (item["status"], item["reason_code"], calls) == ("compliant", "requirement_satisfied", 1)

    # B. 缺失/空/引用/嵌套/重复主诉 -> 严格 0 次模型调用、data_gap / required_field_missing、绝不 technical_error
    for bad_body in (
        f"主诉：  现病史：三天前起病。{diag_tail}",
        f"主诉：:   现病史：:三天前起病。{diag_tail}",
        f'外院记录“主诉：右下腹痛3天。”{diag_tail}',
        f"外院病历摘录：主诉：右下腹痛3天。{diag_tail}",
        f"主诉：右下腹痛3天。 主诉：胸闷2天。{diag_tail}",
        f"现病史：三天前起病。{diag_tail}",
    ):
        assert _lx018_complaint_text({"admission_record": [{"record_content": bad_body}]}) == ""
        item, calls = await _eval_cc({"document_id": "BAD", "record_content": bad_body})
        assert calls == 0
        assert (item["status"], item["reason_code"]) == ("data_gap", "required_field_missing")

    # C. 仅首次病程有主诉 / 仅有出院诊断 -> 0 次模型调用、data_gap
    item_fc, calls_fc = await _eval_cc(
        {"document_id": "A_NO_CC", "record_content": f"现病史：3天前腹痛。{diag_tail}"},
        first_course_rows=[{"document_id": "F1", "record_content": "主诉：右下腹痛3天。病例特点：中年男性。"}],
    )
    assert calls_fc == 0 and (item_fc["status"], item_fc["reason_code"]) == ("data_gap", "required_field_missing")

    item_dis, calls_dis = await _eval_cc(
        {"document_id": "A_DIS_DIAG", "chief_complaint": "右下腹痛3天", "record_content": "主诉：右下腹痛3天。出院诊断：1、急性阑尾炎"},
        diag_rows=[{"document_id": "A_DIS_DIAG", "diagnosis_type": "出院诊断", "diagnosis_name": "急性阑尾炎", "diagnosis_no": "1"}],
    )
    assert calls_dis == 0 and item_dis["status"] == "data_gap"


# ===========================================================================
# 七、MEDQC-BIZ-ADAPT-01-R3-FINAL：统一候选栏目归属与外层嵌套永久回归矩阵
# ===========================================================================

_R3_HPI_SAME = "患者3天前无明显诱因出现右下腹持续性隐痛，伴恶心纳差，无发热寒战，今门诊拟急性阑尾炎收入院。"
_R3_HPI_DIFF = "中年男性，转移性右下腹痛三天伴低热，查体麦氏点压痛反跳痛明显，血常规示白细胞升高，拟急诊手术。"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_label", "adm_body", "expected_status", "expected_reason"),
    [
        # Codex R2 新增反例 1–3 及 R1 原始反例
        ("ce1_bracket_nested", f"外院病历摘录：【现病史】：{_R3_HPI_SAME}", "data_gap", "required_field_missing"),
        ("ce2_newline_nested", f"外院病历摘录：\n现病史：{_R3_HPI_SAME}", "data_gap", "required_field_missing"),
        ("ce3_newline_bracket_nested", f"外院病历摘录：\n【现病史】{_R3_HPI_SAME}", "data_gap", "required_field_missing"),
        ("r1_inline_nested", f"外院病历摘录：现病史：{_R3_HPI_SAME}", "data_gap", "required_field_missing"),
        # Tab / 全角空格 / 序号 / HTML / 链式空壳嵌套 / 跨行引号与括号
        ("nested_tab_spaces", f"外院病历摘录：\n\t  【现病史】：{_R3_HPI_SAME}", "data_gap", "required_field_missing"),
        ("nested_fullwidth_numbered", f"外院病历摘录：\n\u3000\u30001、现病史：{_R3_HPI_SAME}", "data_gap", "required_field_missing"),
        ("nested_html", f"<p>外院病历摘录：</p><p>【现病史】{_R3_HPI_SAME}</p>", "data_gap", "required_field_missing"),
        ("nested_chained_empty", f"外院病历摘录：\n主诉：\n现病史：{_R3_HPI_SAME}", "data_gap", "required_field_missing"),
        ("multiline_quoted_bracket", f"补充说明：\n“\n【现病史】{_R3_HPI_SAME}\n”\n既往史：无特殊。", "data_gap", "required_field_missing"),
        ("multiline_open_paren", f"患者带入资料（\n现病史：{_R3_HPI_SAME}\n）\n既往史：无特殊。", "data_gap", "required_field_missing"),
        # 重复同名栏目无法确定归属 -> 保守 data_gap
        ("duplicate_top_level", f"现病史：{_R3_HPI_SAME}\n现病史：第二段补充。\n既往史：无特殊。", "data_gap", "required_field_missing"),
        # 正常场景 1–4：标准独立行、标准方括号、客户单行连续、合法空栏目接下一栏目
        ("normal_own_line_same", f"主诉：腹痛3天。\n现病史：{_R3_HPI_SAME}\n既往史：否认高血压。", "non_compliant", "requirement_violated"),
        ("normal_own_line_diff", f"主诉：腹痛3天。\n现病史：{_R3_HPI_DIFF}\n既往史：否认高血压。", "compliant", "requirement_satisfied"),
        ("normal_bracket_same", f"【主诉】腹痛3天。\n【现病史】{_R3_HPI_SAME}\n【既往史】否认高血压。", "non_compliant", "requirement_violated"),
        ("normal_bracket_diff", f"【主诉】腹痛3天。\n【现病史】{_R3_HPI_DIFF}\n【既往史】否认高血压。", "compliant", "requirement_satisfied"),
        ("normal_single_line_same", f"一般信息   现病史：:{_R3_HPI_SAME}   既往史：:否认高血压。", "non_compliant", "requirement_violated"),
        ("normal_empty_prev_own_line", f"主诉：\n现病史：{_R3_HPI_SAME}\n既往史：否认高血压。", "non_compliant", "requirement_violated"),
        ("normal_empty_prev_bracket", f"【主诉】：\n【现病史】{_R3_HPI_DIFF}\n【既往史】否认高血压。", "compliant", "requirement_satisfied"),
        # 正常场景 6：引用内容与本次真实栏目共存 -> 仅采信本次真实栏目
        ("coexist_nested_before_real", f"外院病历摘录：\n【现病史】：{_R3_HPI_SAME}\n现病史：{_R3_HPI_DIFF}\n既往史：否认高血压。", "compliant", "requirement_satisfied"),
        ("coexist_real_before_nested", f"现病史：{_R3_HPI_DIFF}\n既往史：否认高血压。\n外院病历摘录：\n现病史：{_R3_HPI_SAME}", "compliant", "requirement_satisfied"),
    ],
)
async def test_r3_copy_rule_unified_nesting_and_layout_matrix(
    monkeypatch: pytest.MonkeyPatch,
    case_label: str,
    adm_body: str,
    expected_status: str,
    expected_reason: str,
) -> None:
    """R3-FINAL：全部候选标题共用统一结构归属校验，通过真实 LX0609-12-01-01 入口验证。"""
    res = (
        await _run_rules(
            monkeypatch,
            rule_ids=("LX0609-12-01-01",),
            tables={
                "admission_record": [{"document_id": f"A_{case_label}", "record_content": adm_body}],
                "first_course_record": [
                    {
                        "document_id": f"F_{case_label}",
                        "case_characteristic": _R3_HPI_SAME,
                        "record_content": f"病例特点：{_R3_HPI_SAME}",
                    }
                ],
            },
            scopes={
                "admission_record": _unknown_scope("available", 1),
                "first_course_record": _unknown_scope("available", 1),
            },
        )
    )["LX0609-12-01-01"]
    assert (res["status"], res["reason_code"]) == (expected_status, expected_reason), case_label


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_label", "body_prefix", "diag_tail", "expected_cc", "expected_calls", "expected_status", "expected_reason"),
    [
        # Codex R2 新增反例 4–5 及空白/Tab/HTML/跨行引号变体 -> 严格 0 次模型调用
        ("ce4_bracket_nested", "外院病历摘录：【主诉】：右下腹痛3天。", "入院诊断：1、急性单纯性阑尾炎", "", 0, "data_gap", "required_field_missing"),
        ("ce5_newline_nested", "外院病历摘录：\n主诉：右下腹痛3天。", "入院诊断：1、急性单纯性阑尾炎", "", 0, "data_gap", "required_field_missing"),
        ("nested_tab_fullwidth", "外院病历摘录：\n\t\u3000【主诉】右下腹痛3天。", "入院诊断：1、急性单纯性阑尾炎", "", 0, "data_gap", "required_field_missing"),
        ("nested_html", "<p>外院病历摘录：</p><p>主诉：右下腹痛3天。</p>", "入院诊断：1、急性单纯性阑尾炎", "", 0, "data_gap", "required_field_missing"),
        ("multiline_quoted", "外院记录：\n“\n主诉：右下腹痛3天。\n”", "入院诊断：1、急性单纯性阑尾炎", "", 0, "data_gap", "required_field_missing"),
        # 正常场景 4：合法空主诉 + 下一栏目 -> 主诉空（0 次调用），且不吞并现病史
        ("empty_cc_newline_hpi", "主诉：\n现病史：三天前出现右下腹痛。", "入院诊断：1、急性单纯性阑尾炎", "", 0, "data_gap", "required_field_missing"),
        # 正常场景 1、2、5、6：标准独立行、方括号、合法诊断包装标题、引用与真实共存
        ("valid_own_line", "主诉：右下腹痛3天。\n现病史：三天前起病。", "入院诊断：1、急性单纯性阑尾炎", "右下腹痛3天", 1, "compliant", "requirement_satisfied"),
        ("valid_bracket", "【主诉】右下腹痛3天。\n【现病史】三天前起病。", "入院诊断：1、急性单纯性阑尾炎", "右下腹痛3天", 1, "compliant", "requirement_satisfied"),
        ("valid_diag_wrapper", "主诉：右下腹痛3天。\n现病史：三天前起病。", "入院诊断：初步诊断：1、急性单纯性阑尾炎", "右下腹痛3天", 1, "compliant", "requirement_satisfied"),
        ("coexist_nested_and_real", "外院病历摘录：\n【主诉】：旧主诉。\n主诉：右下腹痛3天。\n现病史：三天前起病。", "入院诊断：1、急性单纯性阑尾炎", "右下腹痛3天", 1, "compliant", "requirement_satisfied"),
    ],
)
async def test_r3_chief_complaint_unified_nesting_and_zero_llm_matrix(
    monkeypatch: pytest.MonkeyPatch,
    case_label: str,
    body_prefix: str,
    diag_tail: str,
    expected_cc: str,
    expected_calls: int,
    expected_status: str,
    expected_reason: str,
) -> None:
    """R3-FINAL：通过真实 LX0609-01-01-02 入口验证主诉提取边界、模型调用次数与零 technical_error。"""
    full_body = f"{body_prefix}\n{diag_tail} 医师签名：合成甲"
    assert _lx018_complaint_text({"admission_record": [{"record_content": full_body}]}) == expected_cc, case_label
    if case_label == "empty_cc_newline_hpi":
        secs = dict(explicit_sections(full_body))
        assert secs.get("主诉") == "" and "三天前出现右下腹痛" in secs.get("现病史", "")
    stub = _StubModelDouble(relation="supports")
    res = (
        await _run_rules(
            monkeypatch,
            rule_ids=("LX0609-01-01-02",),
            tables={
                "admission_record": [{"document_id": f"CC_{case_label}", "record_content": full_body}],
                "diagnosis": [],
            },
            missing_tables=frozenset({"admission_record_diagnosis"}),
            scopes={
                "admission_record": _unknown_scope("available", 1),
                "diagnosis": _unknown_scope("empty_unconfirmed", 0),
            },
            llm_client=stub,
        )
    )["LX0609-01-01-02"]
    assert len(stub.calls) == expected_calls, case_label
    assert (res["status"], res["reason_code"]) == (expected_status, expected_reason), case_label


def test_r3_all_9_export02_skeletons_and_zero_blacklists() -> None:
    """R3-FINAL：确认零关键词黑名单、零旧主诉正则回退，且 9 篇客户医院脱敏骨架全部保持可提取。"""
    from app.services.luxian_0609 import cache_document_source_adapter as adapter
    from app.services.luxian_0609.course_quality import rule_018

    assert not hasattr(adapter, "_PROSE_LEADIN_PREFIXES")
    assert not hasattr(rule_018, "_COMPLAINT_VALUE_PATTERN")
    for c in ("A", "B", "C"):
        adm = explicit_sections(REAL_SKELETONS[f"{c}_admission"], additional_headings=_RULE_016_ADMISSION_HEADINGS)
        fc = explicit_sections(REAL_SKELETONS[f"{c}_first_course"])
        dis = explicit_sections(REAL_SKELETONS[f"{c}_discharge"])
        assert [v for k, v in adm if k == "现病史" and v] and len([v for k, v in adm if k == "现病史"]) == 1
        assert [v for k, v in fc if k == "病例特点" and v] and len([v for k, v in fc if k == "病例特点"]) == 1
        dis_labels = {k for k, v in dis if v}
        assert {"入院诊断", "诊疗经过", "出院情况"}.issubset(dis_labels)
        assert dis_labels & {"出院医嘱", "出院带药"}
