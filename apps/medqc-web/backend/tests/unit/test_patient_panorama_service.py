"""患者诊疗全景时间轴：两级缓存、确定性骨架、脱敏门禁与单次 LLM 提炼单元测试。"""
from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any

import pytest

from app.services.luxian_0609.llm_prompt_privacy import PrivacyIdentityContextError
from app.services.patient_panorama_cache import (
    PatientPanoramaCache,
    build_panorama_cache_key,
)
from app.services.patient_panorama_service import (
    PANORAMA_SCHEMA_VERSION,
    _normalize_documents,
    _select_budgeted_prompt_documents,
    build_panorama_skeleton,
    collect_case_identity_values,
    compute_panorama_content_hash,
    generate_panorama_summary,
    validate_and_sanitize_ai_summary,
)


def _sample_documents() -> list[dict[str, Any]]:
    return [
        {
            "document_id": "doc-adm-1",
            "document_type": "admission_record",
            "document_title": "入院记录",
            "record_time": "2026-03-01 09:30:00",
            "content": (
                "患者合成测试甲，住院号 IP-990011，联系电话 13800138000，因反复咳嗽发热 5 天入院。"
                "入院初步诊断：社区获得性肺炎（拟诊）；2型糖尿病。"
            ),
        },
        {
            "document_id": "doc-course-2",
            "document_type": "daily_course_record",
            "document_title": "日常病程记录",
            "record_time": "2026-03-03 10:15:00",
            "content": "住院第3天复查胸部CT提示右肺下叶实变，予头孢哌酮舒巴坦抗感染治疗，体温较前下降。",
        },
        {
            "document_id": "doc-consult-3",
            "document_type": "consultation_record",
            "document_title": "内分泌科会诊记录",
            "record_time": "2026-03-04 14:20:00",
            "content": "血糖波动较大，会诊建议调整胰岛素泵方案，警惕低血糖。",
        },
        {
            "document_id": "doc-untimed-4",
            "document_type": "labtest_report",
            "document_title": "血常规报告",
            "record_time": "invalid-date-format",
            "content": "白细胞 12.4 x10^9/L，中性粒细胞比例 82%。",
        },
        {
            "document_id": "doc-dis-5",
            "document_type": "discharge_record",
            "document_title": "出院记录",
            "record_time": "2026-03-06 08:40:00",
            "content": "出院诊断：社区获得性肺炎（确诊）；2型糖尿病。患者体温正常，咳嗽明显缓解，好转出院。",
        },
    ]


def _valid_llm_json(extra_bad_doc_id: bool = False) -> dict[str, Any]:
    doc_ids = ["doc-adm-1", "doc-hallucinated-999"] if extra_bad_doc_id else ["doc-adm-1"]
    return {
        "one_line_summary": "社区获得性肺炎伴2型糖尿病，住院6天经抗感染及内分泌会诊控糖后好转出院。",
        "diagnosis_evolution": [
            {
                "stage_label": "入院拟诊",
                "diagnosis": "社区获得性肺炎",
                "status": "suspected",
                "reasoning": "反复咳嗽发热5天入院拟诊",
                "date": "2026-03-01",
                "source_doc_ids": doc_ids,
            },
            {
                "stage_label": "出院确诊",
                "diagnosis": "社区获得性肺炎",
                "status": "confirmed",
                "reasoning": "胸部CT证实并抗感染有效",
                "date": "2026-03-06",
                "source_doc_ids": ["doc-course-2", "doc-dis-5"],
            },
        ],
        "day_highlights": [
            {
                "day_key": "day-1",
                "headline": "发热咳嗽入院并启动基础评估",
                "key_changes": ["入院拟诊肺部感染"],
                "source_doc_ids": doc_ids,
            },
            {
                "day_key": "day-999-invalid",
                "headline": "模型编造的非法天数应被过滤",
                "key_changes": ["非法节点"],
                "source_doc_ids": ["doc-adm-1"],
            },
        ],
        "role_views": {
            "handover": {
                "title": "交接班 1 分钟速览",
                "current_status": "体温恢复正常，已办理好转出院。",
                "watch_points": [{"text": "出院后继续监测血糖波动", "source_doc_ids": ["doc-consult-3", "fake-id"]}],
                "pending_actions": [{"text": "门诊复查胸部影像", "source_doc_ids": ["doc-dis-5"]}],
            },
            "mdt": {
                "title": "MDT 会诊汇报稿",
                "case_brief": "肺部感染合并糖尿病住院治疗 6 天。",
                "key_dilemmas": [{"text": "感染期血糖波动大", "source_doc_ids": ["doc-consult-3"]}],
                "discussion_points": [{"text": "感染控制后降糖方案衔接", "source_doc_ids": ["doc-consult-3"]}],
            },
            "chief_round": {
                "title": "主任查房摘要",
                "course_trajectory": "抗感染治疗3天后体温下降，第6天好转出院。",
                "treatment_response": "抗感染联合内分泌会诊控糖疗效良好。",
                "risk_alerts": [{"text": "注意出院后低血糖风险", "source_doc_ids": ["doc-consult-3"]}],
            },
        },
    }


def test_cache_memory_lru_disk_persistence_sha256_and_eviction(tmp_path):
    cache_dir = tmp_path / "panorama-cache"
    cache = PatientPanoramaCache(cache_dir=cache_dir, max_memory_items=2, max_disk_items=2)

    k1 = build_panorama_cache_key(
        schema_version=PANORAMA_SCHEMA_VERSION,
        institute_id="H-A",
        patient_id="SYN-PAT-001",
        visit_id="SYN-VIS-001",
        content_hash="hash-1",
    )
    k2 = build_panorama_cache_key(
        schema_version=PANORAMA_SCHEMA_VERSION,
        institute_id="H-A",
        patient_id="SYN-PAT-002",
        visit_id="SYN-VIS-002",
        content_hash="hash-2",
    )
    k3 = build_panorama_cache_key(
        schema_version=PANORAMA_SCHEMA_VERSION,
        institute_id="H-A",
        patient_id="SYN-PAT-003",
        visit_id="SYN-VIS-003",
        content_hash="hash-3",
    )

    # 文件名严格为 SHA-256，不含任何患者标识
    assert len(k1) == 64
    assert "SYN-PAT" not in k1 and "SYN-VIS" not in k1

    cache.set(k1, {"ai_summary": {"one_line_summary": "s1"}})
    f1 = cache_dir / f"{k1}.json"
    assert f1.is_file()
    old_ts = time.time() - 120
    os.utime(f1, (old_ts, old_ts))

    cache.set(k2, {"ai_summary": {"one_line_summary": "s2"}})
    f2 = cache_dir / f"{k2}.json"
    mid_ts = time.time() - 60
    os.utime(f2, (mid_ts, mid_ts))

    # 写入第 3 份，触发内存 LRU 与磁盘 mtime 淘汰最旧的 k1
    cache.set(k3, {"ai_summary": {"one_line_summary": "s3"}})
    assert not f1.exists()
    assert f2.is_file()
    assert (cache_dir / f"{k3}.json").is_file()

    # 新实例（冷内存）仍能从磁盘读回 k2/k3
    restarted = PatientPanoramaCache(cache_dir=cache_dir, max_memory_items=2, max_disk_items=2)
    assert restarted.get(k1) is None
    assert restarted.get(k2)["ai_summary"]["one_line_summary"] == "s2"
    assert restarted.get(k3)["ai_summary"]["one_line_summary"] == "s3"


def test_cache_single_flight_deduplicates_concurrent_producers(tmp_path):
    cache = PatientPanoramaCache(cache_dir=tmp_path / "sf-cache")
    key = build_panorama_cache_key(
        schema_version=PANORAMA_SCHEMA_VERSION,
        institute_id="H-A",
        patient_id="P-1",
        visit_id="V-1",
        content_hash="h-1",
    )
    calls = {"count": 0}

    async def _run():
        async def _producer() -> dict[str, Any]:
            calls["count"] += 1
            await asyncio.sleep(0.05)
            return {"summary_status": "ready", "ai_summary": {"one_line_summary": "ok"}}

        r1, r2 = await asyncio.gather(
            cache.get_or_compute(key, _producer),
            cache.get_or_compute(key, _producer),
        )
        return r1, r2

    (p1, hit1), (p2, hit2) = asyncio.run(_run())
    assert calls["count"] == 1
    assert p1["ai_summary"]["one_line_summary"] == "ok"
    assert p2["ai_summary"]["one_line_summary"] == "ok"
    assert hit1 is False and hit2 is False

    # 下一次请求直接命中缓存
    async def _never():
        raise AssertionError("should not invoke producer on cache hit")

    p3, hit3 = asyncio.run(cache.get_or_compute(key, _never))
    assert hit3 is True
    assert p3["ai_summary"]["one_line_summary"] == "ok"


def test_build_panorama_skeleton_groups_days_untimed_defects_and_cache(tmp_path):
    cache = PatientPanoramaCache(cache_dir=tmp_path / "skel-cache")
    docs = _sample_documents()
    qc_result = {
        "results": [
            {
                "rule_id": "LX0609-03-01-05",
                "rule_name": "会诊意见执行记录完整性",
                "status": "non_compliant",
                "findings": "会诊建议调整胰岛素泵后未见执行记录。",
                "evidence_items": [
                    {"source_document_id": "doc-consult-3"},
                    {"source_document_id": "nonexistent-doc"},
                ],
            },
            {
                "rule_id": "LX0609-01-01-02",
                "rule_name": "主诉字数核验",
                "status": "compliant",
                "findings": "合规项不应进入缺陷列表",
                "evidence_items": [{"source_document_id": "doc-adm-1"}],
            },
        ]
    }
    registration = {
        "admission_datetime": "2026-03-01 09:00:00",
        "discharge_datetime": "2026-03-06 09:00:00",
        "admission_dept_name": "呼吸与危重症医学科",
        "discharge_dept_name": "呼吸内科",
    }

    skeleton = build_panorama_skeleton(
        institute_id="H-A",
        patient_id="P-1",
        visit_id="V-1",
        documents=docs,
        registration=registration,
        qc_result=qc_result,
        can_force_refresh=True,
        llm_available=True,
        cache=cache,
    )

    assert skeleton["schema_version"] == PANORAMA_SCHEMA_VERSION
    assert skeleton["summary_status"] == "pending"
    assert skeleton["generated_at"] is None
    assert skeleton["ai_summary"] is None
    assert skeleton["can_force_refresh"] is True
    assert skeleton["header"]["department"] == "呼吸内科"
    assert skeleton["header"]["admission_date"] == "2026-03-01"
    assert skeleton["header"]["discharge_date"] == "2026-03-06"
    assert skeleton["header"]["hospitalization_days"] == 6
    assert skeleton["header"]["hospitalization_status"] == "discharged"
    assert skeleton["header"]["document_count"] == 5
    assert skeleton["header"]["confirmed_defect_count"] == 1

    day_keys = [d["day_key"] for d in skeleton["days"]]
    assert day_keys == ["day-1", "day-3", "day-4", "day-6", "untimed"]
    # 无时间文书必须保留在 untimed，不能静默丢弃
    untimed_bucket = skeleton["days"][-1]
    assert untimed_bucket["is_untimed"] is True
    assert [e["document_id"] for e in untimed_bucket["events"]] == ["doc-untimed-4"]

    # 缺陷精确挂接到 doc-consult-3，且过滤未知 doc id 与 compliant 项
    day4_events = skeleton["days"][2]["events"]
    assert day4_events[0]["document_id"] == "doc-consult-3"
    assert day4_events[0]["defect_count"] == 1
    assert day4_events[0]["defect_rule_ids"] == ["LX0609-03-01-05"]
    assert skeleton["qc_summary"]["confirmed_defect_count"] == 1
    assert skeleton["qc_summary"]["defects"][0]["source_doc_ids"] == ["doc-consult-3"]

    # 确定性诊断线索非空且 source_doc_ids 合法映射回文书 ID
    assert len(skeleton["deterministic_diagnoses"]) >= 1
    valid_doc_ids = {d["document_id"] for d in docs}
    for diag in skeleton["deterministic_diagnoses"]:
        assert diag["diagnosis"]
        assert set(diag["source_doc_ids"]).issubset(valid_doc_ids)
        assert len(diag["source_doc_ids"]) >= 1

    # 未传 qc_result 时 qc_summary 为 None
    no_qc = build_panorama_skeleton(
        institute_id="H-A",
        patient_id="P-1",
        visit_id="V-1",
        documents=docs,
        registration=registration,
        qc_result=None,
        cache=cache,
    )
    assert no_qc["qc_summary"] is None
    assert no_qc["header"]["confirmed_defect_count"] is None

    # 写入缓存后，骨架直接内嵌 ai_summary 且状态变为 cached
    cache_key = build_panorama_cache_key(
        schema_version=PANORAMA_SCHEMA_VERSION,
        institute_id="H-A",
        patient_id="P-1",
        visit_id="V-1",
        content_hash=skeleton["content_hash"],
    )
    cache.set(
        cache_key,
        {
            "generated_at": "2026-12-09T20:40:00+08:00",
            "ai_summary": {"one_line_summary": "缓存命中摘要"},
        },
    )
    hit_skeleton = build_panorama_skeleton(
        institute_id="H-A",
        patient_id="P-1",
        visit_id="V-1",
        documents=docs,
        registration=registration,
        cache=cache,
    )
    assert hit_skeleton["summary_status"] == "cached"
    assert hit_skeleton["generated_at"] == "2026-12-09T20:40:00+08:00"
    assert hit_skeleton["ai_summary"]["one_line_summary"] == "缓存命中摘要"


def test_content_hash_changes_when_document_content_changes():
    docs_a = _sample_documents()
    docs_b = [dict(d) for d in docs_a]
    docs_b[0]["content"] += " 补充病情说明。"
    h1 = compute_panorama_content_hash(
        [{"document_id": d["document_id"], "document_type": d["document_type"], "time": d["record_time"], "content": d["content"]} for d in docs_a]
    )
    h2 = compute_panorama_content_hash(
        [{"document_id": d["document_id"], "document_type": d["document_type"], "time": d["record_time"], "content": d["content"]} for d in docs_b]
    )
    assert h1 != h2


def test_generate_panorama_summary_redacts_pii_filters_hallucinations_and_caches(tmp_path):
    cache = PatientPanoramaCache(cache_dir=tmp_path / "llm-cache")
    docs = _sample_documents()
    registration = {
        "name": "合成测试甲",
        "mr_no": "IP-990011",
        "contact_number": "13800138000",
        "admission_datetime": "2026-03-01 09:00:00",
        "discharge_datetime": "2026-03-06 09:00:00",
    }

    captured: list[dict[str, Any]] = []

    class FakeLLM:
        def supports_strict_json_schema(self) -> bool:
            return True

        async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            captured.append({"prompt": prompt, "kwargs": kwargs})
            return {"content": json.dumps(_valid_llm_json(extra_bad_doc_id=True), ensure_ascii=False)}

    llm = FakeLLM()
    res1 = asyncio.run(
        generate_panorama_summary(
            institute_id="H-A",
            patient_id="P-SYN-1",
            visit_id="V-SYN-1",
            documents=docs,
            registration=registration,
            llm_client=llm,
            cache=cache,
        )
    )

    assert res1["summary_status"] == "ready"
    assert res1["cache_hit"] is False
    assert len(captured) == 1
    sent_prompt = captured[0]["prompt"]
    sent_kwargs = captured[0]["kwargs"]

    # 受控参数校验
    assert sent_kwargs["enable_thinking"] is False
    assert sent_kwargs["temperature"] == 0.0
    assert sent_kwargs["allow_length_retry"] is False
    assert "response_format" in sent_kwargs

    # 出站隐私脱敏校验：姓名、住院号、手机号均不得出现在外发 prompt 中
    assert "合成测试甲" not in sent_prompt
    assert "IP-990011" not in sent_prompt
    assert "13800138000" not in sent_prompt

    # 防幻觉过滤校验：非法 doc_id 和非法 day_key 必须被剥离
    summary = res1["ai_summary"]
    assert summary["diagnosis_evolution"][0]["source_doc_ids"] == ["doc-adm-1"]
    assert [d["day_key"] for d in summary["day_highlights"]] == ["day-1"]
    assert summary["day_highlights"][0]["source_doc_ids"] == ["doc-adm-1"]
    assert summary["role_views"]["handover"]["watch_points"][0]["source_doc_ids"] == ["doc-consult-3"]

    # 第二次调用命中缓存，不再调用 LLM
    res2 = asyncio.run(
        generate_panorama_summary(
            institute_id="H-A",
            patient_id="P-SYN-1",
            visit_id="V-SYN-1",
            documents=docs,
            registration=registration,
            llm_client=llm,
            cache=cache,
        )
    )
    assert res2["summary_status"] == "cached"
    assert res2["cache_hit"] is True
    assert len(captured) == 1


def test_generate_panorama_summary_privacy_blocked_and_failed_are_not_cached(tmp_path):
    cache = PatientPanoramaCache(cache_dir=tmp_path / "err-cache")
    docs = _sample_documents()

    class RaisingPrivacyLLM:
        async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            raise PrivacyIdentityContextError("missing patient identity context")

    class FailingLLM:
        async def generate(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("upstream timeout")

    # 空身份上下文触发 privacy_blocked，不写缓存
    blocked = asyncio.run(
        generate_panorama_summary(
            institute_id="H-A",
            patient_id="P-1",
            visit_id="V-1",
            documents=docs,
            llm_client=RaisingPrivacyLLM(),
            identity_provider=lambda: (),
            cache=cache,
        )
    )
    assert blocked["summary_status"] == "privacy_blocked"
    assert blocked["ai_summary"] is None

    # 上游 LLM 报错触发 failed，不写缓存
    failed = asyncio.run(
        generate_panorama_summary(
            institute_id="H-A",
            patient_id="P-1",
            visit_id="V-1",
            documents=docs,
            llm_client=FailingLLM(),
            cache=cache,
        )
    )
    assert failed["summary_status"] == "failed"
    assert failed["ai_summary"] is None

    # 确认骨架依然为 pending（未误缓存失败结果）
    skel = build_panorama_skeleton(
        institute_id="H-A",
        patient_id="P-1",
        visit_id="V-1",
        documents=docs,
        llm_available=True,
        cache=cache,
    )
    assert skel["summary_status"] == "pending"


def test_validate_and_sanitize_rejects_missing_core_fields():
    with pytest.raises(ValueError):
        validate_and_sanitize_ai_summary(
            {"content": json.dumps({"one_line_summary": ""})},
            valid_doc_ids={"doc-1"},
            valid_day_keys={"day-1"},
        )


def test_collect_case_identity_values_includes_cdm_fields():
    vals = collect_case_identity_values(
        patient_id="P-01",
        visit_id="V-01",
        registration={
            "name": "合成测试乙",
            "mr_no": "MR-888",
            "id_card_no": "510521199001011234",
            "contact_number": "13900001111",
        },
    )
    assert "合成测试乙" in vals
    assert "MR-888" in vals
    assert "510521199001011234" in vals
    assert "13900001111" in vals


def test_select_budgeted_prompt_documents_covers_middle_course_in_long_surgical_stay():
    """25 天复杂手术病例：第 4 天集中 6 份长手术文书，绝不能饿死第 5-24 天中段病程。"""
    long_body = "合成临床记录内容，" * 150
    raw_docs: list[dict[str, Any]] = [
        {
            "document_id": "d-adm",
            "document_type": "admission_record",
            "document_title": "入院记录",
            "record_time": "2026-06-28 08:00:00",
            "content": long_body,
        },
    ]
    # 第 4 天集中 6 份手术/麻醉/术后长文书
    for idx in range(6):
        raw_docs.append(
            {
                "document_id": f"d-surg-{idx}",
                "document_type": "surgery_record",
                "document_title": f"手术相关记录{idx}",
                "record_time": f"2026-07-01 0{idx}:30:00",
                "content": long_body,
            }
        )
    # 中段第 7/11/15/19/22 天分别有转科、会诊、阶段小结、上级查房
    middle_specs = [
        ("d-d7", "transfer_record", "ICU转出记录", "2026-07-04 10:00:00"),
        ("d-d11", "consultation_record", "感染科会诊记录", "2026-07-08 14:00:00"),
        ("d-d15", "daily_course_record", "主任医师查房记录", "2026-07-12 09:00:00"),
        ("d-d19", "daily_course_record", "阶段小结", "2026-07-16 11:00:00"),
        ("d-d22", "daily_course_record", "主治医师查房记录", "2026-07-19 09:30:00"),
    ]
    for did, dtype, title, ts in middle_specs:
        raw_docs.append(
            {
                "document_id": did,
                "document_type": dtype,
                "document_title": title,
                "record_time": ts,
                "content": long_body,
            }
        )
    raw_docs.append(
        {
            "document_id": "d-dis",
            "document_type": "discharge_record",
            "document_title": "出院记录",
            "record_time": "2026-07-22 10:00:00",
            "content": long_body,
        }
    )

    normalized = _normalize_documents(raw_docs)
    skel = build_panorama_skeleton(
        institute_id="H-A",
        patient_id="P-LONG",
        visit_id="V-LONG",
        documents=raw_docs,
        registration={
            "admission_datetime": "2026-06-28 08:00:00",
            "discharge_datetime": "2026-07-22 10:00:00",
        },
        llm_available=True,
    )
    day_key_by_doc_id = {
        ev["document_id"]: day["day_key"]
        for day in skel["days"]
        for ev in day["events"]
    }
    selected = _select_budgeted_prompt_documents(normalized, day_key_by_doc_id)
    selected_days = {item["day_key"] for item in selected}

    # 必须覆盖入院、手术、中段关键日及出院，不能只有第 1/4/25 天
    assert "day-1" in selected_days
    assert "day-4" in selected_days
    assert "day-25" in selected_days
    middle_covered = selected_days - {"day-1", "day-4", "day-25"}
    assert len(middle_covered) >= 4
    assert sum(len(item["body"]) for item in selected) <= 10000
