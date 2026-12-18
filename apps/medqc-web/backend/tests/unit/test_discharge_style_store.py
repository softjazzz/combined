"""科室写法目录存储、乐观锁、别名冲突与运行时解析回退单测。"""
import pytest

from app.services.discharge_record_gen import style_store as store
from app.services.discharge_record_gen.style_guard import StyleValidationError


@pytest.fixture
def mem_registry(monkeypatch):
    box = {}
    monkeypatch.setattr(store, "get_config", lambda ns, key: box.get((ns, key)))

    def _set(ns, key, payload, **_kw):
        box[(ns, key)] = payload
        return True

    monkeypatch.setattr(store, "set_config", _set)
    return box


def test_resolve_falls_back_to_builtin_when_empty_or_corrupt(mem_registry, monkeypatch):
    res = store.resolve_department_style("心血管内科")
    assert res.source == "builtin"
    assert res.profile_key == "builtin"
    assert res.detail_level == "standard"
    assert set(res.sections.keys()) == {"entry", "course", "condition", "advice"}
    assert all(res.sections.values())

    monkeypatch.setattr(
        store,
        "get_config",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("db down")),
    )
    res_err = store.resolve_department_style("心血管内科")
    assert res_err.source == "builtin"

    monkeypatch.setattr(store, "get_config", lambda *_a, **_kw: "corrupt-string")
    res_corrupt = store.resolve_department_style("心血管内科")
    assert res_corrupt.source == "builtin"

    # 部分嵌套字段损坏（sections 非 dict、aliases 非列表）也必须安全回退 builtin，不能崩生成链路
    monkeypatch.setattr(
        store,
        "get_config",
        lambda *_a, **_kw: {
            "revision": 1,
            "default_profile": {"detail_level": "standard", "sections": ["bad-list"], "focus_keywords": 123},
            "departments": {
                "心血管内科": {
                    "profile_key": "心血管内科",
                    "display_name": "心血管内科",
                    "aliases": 999,
                    "enabled": True,
                    "sections": "not-a-dict",
                    "focus_keywords": "not-a-list",
                }
            },
        },
    )
    res_nested_bad = store.resolve_department_style("心血管内科")
    assert res_nested_bad.source in {"department", "builtin"}
    assert set(res_nested_bad.sections.keys()) == {"entry", "course", "condition", "advice"}
    assert all(res_nested_bad.sections.values())

    res_nested_alias_lookup = store.resolve_department_style("心内科")
    assert res_nested_alias_lookup.source in {"default", "builtin"}
    assert all(res_nested_alias_lookup.sections.values())


def test_upsert_alias_match_normalization_and_section_inheritance(mem_registry):
    cat = store.save_default_profile(
        detail_level="standard",
        sections={
            "entry": "全院入院默认",
            "course": "全院经过默认",
            "condition": "全院出院默认",
            "advice": "全院医嘱默认",
        },
        focus_keywords=["肌酐"],
        expected_revision=0,
        updated_by="admin1",
    )
    assert cat["revision"] == 1

    cat = store.upsert_department_profile(
        profile_key="重症医学科(ICU)",
        display_name="重症医学科(ICU)",
        aliases=["ICU"],
        enabled=True,
        detail_level="detailed",
        sections={
            "entry": "",
            "course": "详述血气乳酸与器官支持演变。",
            "condition": "",
            "advice": "简明交代转出或后续治疗去向。",
        },
        focus_keywords=["乳酸", "血气"],
        expected_revision=1,
        updated_by="admin1",
    )
    assert cat["revision"] == 2

    hit_norm = store.resolve_department_style("重症医学科（ICU）")
    assert hit_norm.source == "department"
    assert hit_norm.display_name == "重症医学科(ICU)"
    assert hit_norm.detail_level == "detailed"
    assert hit_norm.sections["course"] == "详述血气乳酸与器官支持演变。"
    assert hit_norm.sections["entry"] == "全院入院默认"
    assert hit_norm.sections["condition"] == "全院出院默认"
    assert hit_norm.sections["advice"] == "简明交代转出或后续治疗去向。"
    assert hit_norm.focus_keywords == ("肌酐", "乳酸", "血气")

    hit_alias = store.resolve_department_style("icu")
    assert hit_alias.source == "department"
    assert hit_alias.profile_key == "重症医学科(ICU)"


def test_disabled_department_falls_back_to_default(mem_registry):
    store.save_default_profile(
        detail_level="concise",
        sections={"entry": "默认入院"},
        focus_keywords=[],
        expected_revision=0,
        updated_by="u",
    )
    store.upsert_department_profile(
        profile_key="普通外科",
        display_name="普通外科",
        aliases=["普外科"],
        enabled=False,
        detail_level="concise",
        sections={"course": "外科经过"},
        focus_keywords=[],
        expected_revision=1,
        updated_by="u",
    )
    res = store.resolve_department_style("普外科")
    assert res.source == "default"
    assert res.sections["entry"] == "默认入院"
    assert res.sections["course"] == store.BUILTIN_DEFAULT_SECTIONS["course"]


def test_alias_collision_optimistic_lock_and_delete(mem_registry):
    store.upsert_department_profile(
        profile_key="普通外科",
        display_name="普通外科",
        aliases=["普外科"],
        enabled=True,
        detail_level="concise",
        sections={},
        focus_keywords=[],
        expected_revision=0,
        updated_by="u",
    )
    with pytest.raises(StyleValidationError):
        store.upsert_department_profile(
            profile_key="胃肠外科",
            display_name="胃肠外科",
            aliases=["普外科"],
            enabled=True,
            detail_level="concise",
            sections={},
            focus_keywords=[],
            expected_revision=1,
            updated_by="u",
        )
    with pytest.raises(store.RevisionConflictError):
        store.upsert_department_profile(
            profile_key="普通外科",
            display_name="普通外科",
            aliases=[],
            enabled=True,
            detail_level="standard",
            sections={},
            focus_keywords=[],
            expected_revision=0,
            updated_by="u",
        )

    after_del = store.delete_department_profile(
        profile_key="普通外科",
        expected_revision=1,
        updated_by="u",
    )
    assert after_del["revision"] == 2
    assert "普通外科" not in after_del["departments"]
    with pytest.raises(KeyError):
        store.delete_department_profile(profile_key="不存在科", expected_revision=2, updated_by="u")
