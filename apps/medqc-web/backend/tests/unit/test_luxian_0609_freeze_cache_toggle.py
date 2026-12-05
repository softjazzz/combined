"""Regression tests for LUXIAN_0609_FREEZE_CACHE_ENABLED (default False)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.core.settings import Settings, clear_settings_snapshot
from app.services.luxian_0609 import (
    antimicrobial_freeze,
    consultation_opinion_freeze,
    consultation_response_freeze,
    exam_analysis_freeze,
    freeze_storage,
    validated_fact_freeze,
)


def test_settings_default_disables_freeze_cache(monkeypatch, tmp_path):
    monkeypatch.delenv("LUXIAN_0609_FREEZE_CACHE_ENABLED", raising=False)
    monkeypatch.setenv("JWT_SECRET", "test-jwt-secret-for-unit-tests")
    monkeypatch.chdir(tmp_path)
    clear_settings_snapshot()

    settings = Settings()
    assert settings.LUXIAN_0609_FREEZE_CACHE_ENABLED is False
    assert settings.llm_diagnostics()["freeze_cache_enabled"] is False
    assert freeze_storage.is_freeze_cache_enabled() is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("true", True),
        ("TRUE", True),
        ("1", True),
        ("yes", True),
        ("on", True),
        ("false", False),
        ("FALSE", False),
        ("0", False),
        ("no", False),
        ("off", False),
        ("", False),
        ("unexpected", False),
    ],
)
def test_env_toggle_parsing(monkeypatch, raw, expected):
    monkeypatch.setenv("LUXIAN_0609_FREEZE_CACHE_ENABLED", raw)
    assert freeze_storage.is_freeze_cache_enabled() is expected


def test_settings_fallback_enables_freeze_cache_when_env_unset(monkeypatch):
    monkeypatch.delenv("LUXIAN_0609_FREEZE_CACHE_ENABLED", raising=False)
    monkeypatch.setattr(
        "app.core.settings.get_settings",
        lambda: SimpleNamespace(LUXIAN_0609_FREEZE_CACHE_ENABLED=True),
    )
    assert freeze_storage.is_freeze_cache_enabled() is True


def test_exam_and_validated_fact_freeze_disabled_by_default(monkeypatch, tmp_path):
    store_dir = tmp_path / "exam-freeze"
    monkeypatch.setenv("LUXIAN_0609_EXAM_ANALYSIS_FREEZE_DIR", str(store_dir))

    # Pre-populate a valid freeze file while explicitly enabled.
    monkeypatch.setenv("LUXIAN_0609_FREEZE_CACHE_ENABLED", "true")
    key = exam_analysis_freeze.freeze_key("prompt-a")
    exam_analysis_freeze.save_payload("main", key, {"ok": True})
    assert exam_analysis_freeze.load_payload("main", key) == {"ok": True}
    assert validated_fact_freeze.load_facts("main", key) == {"ok": True}
    existing_files = list(store_dir.rglob("*.json"))
    assert len(existing_files) == 1

    # Remove env override -> default False: neither reads pre-existing files nor writes new ones.
    monkeypatch.delenv("LUXIAN_0609_FREEZE_CACHE_ENABLED", raising=False)
    monkeypatch.chdir(tmp_path)
    clear_settings_snapshot()

    assert exam_analysis_freeze.load_payload("main", key) is None
    assert exam_analysis_freeze.load_analysis(key) is None
    assert validated_fact_freeze.load_facts("main", key) is None

    new_key = exam_analysis_freeze.freeze_key("prompt-b")
    exam_analysis_freeze.save_payload("main", new_key, {"ok": True})
    exam_analysis_freeze.save_analysis(new_key, {1: ("ref-1",)}, {})
    validated_fact_freeze.save_facts("ct_order_consistency", new_key, {"ok": True})
    assert list(store_dir.rglob("*.json")) == existing_files


def test_antimicrobial_freeze_disabled_by_default(monkeypatch, tmp_path):
    store_dir = tmp_path / "abx-freeze"
    monkeypatch.setenv("LUXIAN_0609_ANTIMICROBIAL_FREEZE_DIR", str(store_dir))

    monkeypatch.setenv("LUXIAN_0609_FREEZE_CACHE_ENABLED", "true")
    key = antimicrobial_freeze.freeze_key("abx-prompt-1")
    antimicrobial_freeze.save_payload("effect", key, {"state": "ready"})
    assert antimicrobial_freeze.load_payload("effect", key) == {"state": "ready"}
    existing_files = list(store_dir.rglob("*.json"))
    assert len(existing_files) == 1

    monkeypatch.delenv("LUXIAN_0609_FREEZE_CACHE_ENABLED", raising=False)
    monkeypatch.chdir(tmp_path)
    clear_settings_snapshot()

    assert antimicrobial_freeze.load_payload("effect", key) is None
    new_key = antimicrobial_freeze.freeze_key("abx-prompt-2")
    antimicrobial_freeze.save_payload("effect", new_key, {"state": "ready"})
    assert list(store_dir.rglob("*.json")) == existing_files


def test_consultation_response_freeze_disabled_by_default(monkeypatch, tmp_path):
    store_dir = tmp_path / "consult-resp-freeze"
    monkeypatch.setenv("LUXIAN_0609_CONSULTATION_RESPONSE_FREEZE_DIR", str(store_dir))

    class _CountingClient:
        def __init__(self):
            self.calls = 0

        async def generate(self, prompt: str, **kwargs):
            self.calls += 1
            return {"content": f"resp-{self.calls}", "usage": {"total_tokens": 10}}

    # Seed disk cache while enabled.
    monkeypatch.setenv("LUXIAN_0609_FREEZE_CACHE_ENABLED", "true")
    inner_seed = _CountingClient()
    seed_wrapper = consultation_response_freeze.FrozenResponseClient(
        inner_seed, visit_id="v-1", institute_id="inst-1", patient_id="p-1"
    )
    asyncio.run(seed_wrapper.generate("hello"))
    seed_wrapper.commit()
    seeded_files = list(store_dir.rglob("*.json"))
    assert len(seeded_files) == 1

    # Default disabled: ignores seeded file, always calls inner, never writes new file.
    monkeypatch.delenv("LUXIAN_0609_FREEZE_CACHE_ENABLED", raising=False)
    monkeypatch.chdir(tmp_path)
    clear_settings_snapshot()

    inner = _CountingClient()
    wrapper = consultation_response_freeze.FrozenResponseClient(
        inner, visit_id="v-1", institute_id="inst-1", patient_id="p-1"
    )
    r1 = asyncio.run(wrapper.generate("hello"))
    r2 = asyncio.run(wrapper.generate("hello"))
    wrapper.commit()
    assert inner.calls == 2
    assert wrapper.reused_calls == 0
    assert r1["content"] == "resp-1"
    assert r2["content"] == "resp-2"

    wrapper_new = consultation_response_freeze.FrozenResponseClient(
        inner, visit_id="v-2", institute_id="inst-1", patient_id="p-2"
    )
    asyncio.run(wrapper_new.generate("hello-new"))
    wrapper_new.commit()
    assert list(store_dir.rglob("*.json")) == seeded_files


def test_consultation_opinion_freeze_disabled_by_default(monkeypatch, tmp_path):
    store_dir = tmp_path / "opinion-freeze"
    monkeypatch.setenv("LUXIAN_0609_OPINION_FREEZE_DIR", str(store_dir))
    docs = [{"ref": "doc-1", "time": "2026-01-01 10:00", "text": "建议继续观察"}]
    payload = {"episodes": [], "consultation_event_facts": []}

    monkeypatch.setenv("LUXIAN_0609_FREEZE_CACHE_ENABLED", "true")
    created = consultation_opinion_freeze.save_opinion_payload(
        visit_id="v-1",
        documents=docs,
        payload=payload,
        institute_id="inst-1",
        patient_id="p-1",
    )
    assert created.state == "created"
    assert consultation_opinion_freeze.load_opinion_payload(
        visit_id="v-1", documents=docs, institute_id="inst-1", patient_id="p-1"
    ) is not None
    seeded_files = list(store_dir.rglob("*.json"))
    assert len(seeded_files) == 1

    monkeypatch.delenv("LUXIAN_0609_FREEZE_CACHE_ENABLED", raising=False)
    monkeypatch.chdir(tmp_path)
    clear_settings_snapshot()

    assert (
        consultation_opinion_freeze.load_opinion_payload(
            visit_id="v-1", documents=docs, institute_id="inst-1", patient_id="p-1"
        )
        is None
    )
    saved = consultation_opinion_freeze.save_opinion_payload(
        visit_id="v-2",
        documents=docs,
        payload=payload,
        institute_id="inst-1",
        patient_id="p-2",
    )
    assert saved.state == "disabled"
    assert list(store_dir.rglob("*.json")) == seeded_files
