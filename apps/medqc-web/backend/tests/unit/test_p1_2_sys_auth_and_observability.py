from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

from fastapi import HTTPException
import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.security import (
    create_access_token,
    get_password_hash,
    resolve_current_user_from_token,
    validate_token_version,
)
from app.database import connection as db_conn
from app.database.models.v36_reports import SysUser
from app.services import auth_store
from app.services.account_management_service import AccountManagementService
from app.services.sys_governance import (
    apply_sys_governance_schema,
    canonical_department_code,
    normalize_department_name,
    read_user_token_version,
    rollup_and_prune_llm_call_events,
)


def _setup_sqlite_auth_db(monkeypatch):
    engine = sa.create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SysUser.__table__.create(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE login_audit_logs (
                id VARCHAR(36) PRIMARY KEY,
                user_id VARCHAR(36),
                username VARCHAR(50),
                email VARCHAR(100),
                outcome VARCHAR(20) NOT NULL,
                reason TEXT,
                ip_address VARCHAR(64),
                user_agent TEXT,
                trace_id VARCHAR(64),
                created_at TIMESTAMP NOT NULL
            )
            """
        )
        apply_sys_governance_schema(conn)
        # Re-running schema DDL must be completely idempotent
        second = apply_sys_governance_schema(conn)
        assert second["added_token_version"] is False
        assert second["created_daily_stats"] is False

    sessions = sessionmaker(bind=engine)
    monkeypatch.setattr(db_conn, "SessionLocal", sessions)
    monkeypatch.setattr(auth_store, "SessionLocal", sessions)
    return engine, sessions


def test_department_normalization_and_codes() -> None:
    assert normalize_department_name("重症医学科（ICU）") == "重症医学科(ICU)"
    assert normalize_department_name("重症医学科 ( ICU ) ") == "重症医学科(ICU)"
    assert normalize_department_name("  心血管内科  ") == "心血管内科"
    assert normalize_department_name("ICU", apply_aliases=True) == "重症医学科(ICU)"
    assert normalize_department_name("心内科", apply_aliases=True) == "心血管内科"
    assert canonical_department_code("重症医学科（ICU）") == canonical_department_code("重症医学科(ICU)")
    assert len(canonical_department_code("重症医学科(ICU)")) <= 20


def test_token_version_end_to_end_logout_password_and_admin_mutations(client, monkeypatch) -> None:
    engine, sessions = _setup_sqlite_auth_db(monkeypatch)
    now = datetime(2026, 12, 6, 8, 0, 0)
    pw_hash = get_password_hash("InitialPass123!")

    with sessions.begin() as s:
        s.add(
            SysUser(
                id="u-admin",
                username="p12admin",
                email="p12admin@example.test",
                password_hash=pw_hash,
                display_name="管理员",
                institute_id="HOSP1",
                department="质控科",
                role="admin",
                roles_json=json.dumps(["admin"]),
                is_active=True,
                created_at=now,
                updated_at=now,
            )
        )
        s.add(
            SysUser(
                id="u-doc",
                username="p12doc",
                email="p12doc@example.test",
                password_hash=pw_hash,
                display_name="测试医生",
                institute_id="HOSP1",
                department="重症医学科(ICU)",
                role="doctor",
                roles_json=json.dumps(["doctor"]),
                is_active=True,
                created_at=now,
                updated_at=now,
            )
        )

    # 1. Failed login writes failure audit log
    bad_resp = client.post(
        "/api/v1/auth/login",
        json={"account": "p12doc@example.test", "password": "WrongPassword!"},
    )
    assert bad_resp.status_code == 401

    # 2. Successful login mints tv=1 tokens and writes success audit log
    login_resp = client.post(
        "/api/v1/auth/login",
        json={"account": "p12doc@example.test", "password": "InitialPass123!"},
    )
    assert login_resp.status_code == 200
    tokens_v1 = login_resp.json()
    headers_v1 = {"Authorization": f"Bearer {tokens_v1['access_token']}"}
    assert client.get("/api/v1/auth/me", headers=headers_v1).status_code == 200

    # Verify login_audit_logs recorded both failure and success
    with engine.connect() as conn:
        outcomes = [
            r[0]
            for r in conn.execute(
                sa.text("SELECT outcome FROM login_audit_logs ORDER BY created_at ASC")
            ).all()
        ]
    assert outcomes == ["failure", "success"]

    # Legacy token without tv is accepted while token_version == 1
    legacy_token = create_access_token({"sub": "p12doc@example.test", "type": "access"})
    assert resolve_current_user_from_token(legacy_token)["id"] == "u-doc"

    # 3. Logout bumps token_version -> revokes v1 access, v1 refresh, AND legacy token!
    assert client.post("/api/v1/auth/logout", headers=headers_v1).status_code == 200
    assert client.get("/api/v1/auth/me", headers=headers_v1).status_code == 401
    assert (
        client.post(
            "/api/v1/auth/refresh", json={"refresh_token": tokens_v1["refresh_token"]}
        ).status_code
        == 401
    )
    with pytest.raises(HTTPException) as legacy_exc:
        resolve_current_user_from_token(legacy_token)
    assert legacy_exc.value.status_code == 401

    # 4. Re-login gets tv=2, then password update bumps to tv=3 and revokes tv=2
    login_v2 = client.post(
        "/api/v1/auth/login",
        json={"account": "p12doc@example.test", "password": "InitialPass123!"},
    ).json()
    headers_v2 = {"Authorization": f"Bearer {login_v2['access_token']}"}
    assert client.get("/api/v1/auth/me", headers=headers_v2).status_code == 200

    pw_resp = client.put(
        "/api/v1/auth/password",
        data={"current_password": "InitialPass123!", "new_password": "UpdatedPass456!"},
        headers=headers_v2,
    )
    assert pw_resp.status_code == 200
    pw_payload = pw_resp.json()
    assert pw_payload.get("access_token")
    assert pw_payload.get("refresh_token")
    # Old tv=2 tokens are immediately revoked, while the freshly minted tv=3 token works
    assert client.get("/api/v1/auth/me", headers=headers_v2).status_code == 401
    assert (
        client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {pw_payload['access_token']}"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/auth/refresh", json={"refresh_token": login_v2["refresh_token"]}
        ).status_code
        == 401
    )

    # 5. Admin role mutation and reset_password atomically bump token_version
    with sessions() as s:
        tv_before, enforced = read_user_token_version(s, None, "u-doc")
        assert enforced is True
        assert tv_before == 3
        updated_at = s.execute(
            sa.select(SysUser.updated_at).where(SysUser.id == "u-doc")
        ).scalar_one()

    acct_svc = AccountManagementService(sessions)
    acct_svc.update(
        "u-admin",
        "u-doc",
        {
            "display_name": "测试医生",
            "institute_id": "HOSP1",
            "department": "重症医学科(ICU)",
            "roles": ["doctor", "dept_qc"],
            "is_active": True,
            "expected_updated_at": updated_at,
        },
    )
    with sessions() as s:
        tv_after_role, _ = read_user_token_version(s, None, "u-doc")
    assert tv_after_role == 4

    acct_svc.reset_password("u-admin", "u-doc", "AdminResetPass789!")
    with sessions() as s:
        tv_after_reset, _ = read_user_token_version(s, None, "u-doc")
    assert tv_after_reset == 5
    engine.dispose()


def test_m5_refresh_token_logout_demo_skip_and_column_cache(client, monkeypatch) -> None:
    from app.core.rate_limit import reset_rate_limit_store_for_testing
    from app.storage.memory import DEFAULT_DEMO_USER_EMAILS
    from app.services import sys_governance as sg

    reset_rate_limit_store_for_testing()
    sg.clear_token_version_column_cache()
    engine, sessions = _setup_sqlite_auth_db(monkeypatch)
    demo_email = sorted(DEFAULT_DEMO_USER_EMAILS)[0]

    with sessions() as session:
        session.add_all(
            [
                SysUser(
                    id="u-m5-normal",
                    username="m5normal",
                    email="m5normal@example.test",
                    display_name="普通账号",
                    password_hash=get_password_hash("NormalPass123!"),
                    role="doctor",
                    roles_json=json.dumps(["doctor"]),
                    is_active=True,
                ),
                SysUser(
                    id="u-m5-demo",
                    username="m5demo",
                    email=demo_email,
                    display_name="演示账号",
                    password_hash=get_password_hash("DemoPass123!"),
                    role="doctor",
                    roles_json=json.dumps(["doctor"]),
                    is_active=True,
                ),
            ]
        )
        session.commit()

    # 1. Normal user logs in; even with an expired access token, passing refresh_token in /logout revokes it
    normal_tokens = client.post(
        "/api/v1/auth/login",
        json={"account": "m5normal@example.test", "password": "NormalPass123!"},
    ).json()
    expired_access = create_access_token(
        {"sub": "m5normal@example.test", "uid": "u-m5-normal", "tv": 1, "type": "access"},
        expires_delta=timedelta(seconds=-10),
    )
    logout_resp = client.post(
        "/api/v1/auth/logout",
        headers={"Authorization": f"Bearer {expired_access}"},
        json={"refresh_token": normal_tokens["refresh_token"]},
    )
    assert logout_resp.status_code == 200
    assert (
        client.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": normal_tokens["refresh_token"]},
        ).status_code
        == 401
    )

    # 2. Demo account logout skips global token_version bump (concurrent demo tabs stay alive),
    # while password change STILL bumps token_version globally and returns fresh tokens
    demo_tokens = client.post(
        "/api/v1/auth/login",
        json={"account": demo_email, "password": "DemoPass123!"},
    ).json()
    demo_headers = {"Authorization": f"Bearer {demo_tokens['access_token']}"}
    assert (
        client.post(
            "/api/v1/auth/logout",
            headers=demo_headers,
            json={"refresh_token": demo_tokens["refresh_token"]},
        ).status_code
        == 200
    )
    assert client.get("/api/v1/auth/me", headers=demo_headers).status_code == 200

    demo_pw = client.put(
        "/api/v1/auth/password",
        data={"current_password": "DemoPass123!", "new_password": "DemoPass456!"},
        headers=demo_headers,
    )
    assert demo_pw.status_code == 200
    assert client.get("/api/v1/auth/me", headers=demo_headers).status_code == 401
    assert (
        client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {demo_pw.json()['access_token']}"},
        ).status_code
        == 200
    )

    # 3. Positive column presence is cached per engine (no repeated sa.inspect calls)
    inspect_calls = 0
    real_inspect = sa.inspect

    def _counting_inspect(obj):
        nonlocal inspect_calls
        inspect_calls += 1
        return real_inspect(obj)

    monkeypatch.setattr(sg.sa, "inspect", _counting_inspect)
    with sessions() as s:
        tv1, enf1 = read_user_token_version(s, None, "u-m5-normal")
        tv2, enf2 = read_user_token_version(s, None, "u-m5-normal")
    assert enf1 is True and enf2 is True and tv1 == tv2 == 2
    assert inspect_calls == 0
    engine.dispose()


def test_validate_token_version_rejects_non_numeric_tv() -> None:
    with pytest.raises(HTTPException) as exc:
        validate_token_version({"tv": "bad"}, {"token_version": 1, "token_version_enforced": True})
    assert exc.value.status_code == 401


def test_rollup_and_prune_llm_call_events() -> None:
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE llm_call_events (
                event_id VARCHAR(64) PRIMARY KEY,
                provider_code VARCHAR(64),
                model VARCHAR(128),
                business_scene VARCHAR(64),
                status VARCHAR(32),
                input_tokens BIGINT,
                output_tokens BIGINT,
                total_tokens BIGINT,
                cached_input_tokens BIGINT,
                latency_ms BIGINT,
                created_at TIMESTAMP NOT NULL
            )
            """
        )
        apply_sys_governance_schema(conn)
        now = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
        old_ts = (now - timedelta(days=120)).replace(tzinfo=None)
        recent_ts = (now - timedelta(days=5)).replace(tzinfo=None)
        conn.execute(
            sa.text(
                """
                INSERT INTO llm_call_events
                (event_id, provider_code, model, business_scene, status, input_tokens, output_tokens, total_tokens, cached_input_tokens, latency_ms, created_at)
                VALUES
                ('e1', 'dashscope', 'qwen3.8-flash', 'qc', 'success', 100, 50, 150, 20, 400, :old_ts),
                ('e2', 'dashscope', 'qwen3.8-flash', 'qc', 'error', 80, 0, 80, 0, 600, :old_ts),
                ('e3', 'dashscope', 'qwen3.8-flash', 'qc', 'success', 200, 100, 300, 40, 300, :recent_ts)
                """
            ),
            {"old_ts": old_ts, "recent_ts": recent_ts},
        )
        res = rollup_and_prune_llm_call_events(conn, retention_days=90, prune=True, now=now)
        assert res["rolled_up_groups"] == 2
        assert res["expired_candidates"] == 2
        assert res["pruned_rows"] == 2

        remaining = conn.execute(sa.text("SELECT COUNT(*) FROM llm_call_events")).scalar()
        assert remaining == 1

        stats = conn.execute(
            sa.text(
                "SELECT total_calls, success_calls, error_calls, total_tokens "
                "FROM llm_call_daily_stats ORDER BY stat_date ASC"
            )
        ).all()
        assert stats == [(2, 1, 1, 230), (1, 1, 0, 300)]
    engine.dispose()


def test_m1_boundary_day_rollup_never_overwritten_and_running_not_error() -> None:
    """Codex M1 3-run repro: boundary day with 24 events must stay 24 across consecutive prunes."""
    from app.services.sys_governance import rollback_sys_governance_schema

    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE llm_call_events (
                event_id VARCHAR(64) PRIMARY KEY,
                provider_code VARCHAR(64),
                model VARCHAR(128),
                business_scene VARCHAR(64),
                status VARCHAR(32),
                input_tokens BIGINT,
                output_tokens BIGINT,
                total_tokens BIGINT,
                cached_input_tokens BIGINT,
                latency_ms BIGINT,
                created_at TIMESTAMP NOT NULL
            )
            """
        )
        apply_sys_governance_schema(conn)
        boundary_day = datetime(2026, 9, 7, 0, 0, 0)
        # 10 events before 10:00 + 14 events after 10:00 (including 1 running with NULL latency)
        rows = []
        for i in range(10):
            rows.append(
                {
                    "id": f"am-{i}",
                    "status": "success",
                    "lat": 500,
                    "ts": boundary_day + timedelta(hours=2, minutes=i),
                }
            )
        for i in range(13):
            rows.append(
                {
                    "id": f"pm-{i}",
                    "status": "success",
                    "lat": 500,
                    "ts": boundary_day + timedelta(hours=14, minutes=i),
                }
            )
        rows.append(
            {
                "id": "pm-running",
                "status": "running",
                "lat": None,
                "ts": boundary_day + timedelta(hours=18),
            }
        )
        for r in rows:
            conn.execute(
                sa.text(
                    "INSERT INTO llm_call_events "
                    "(event_id, provider_code, model, business_scene, status, input_tokens, output_tokens, total_tokens, cached_input_tokens, latency_ms, created_at) "
                    "VALUES (:id, 'dashscope', 'qwen3.8-flash', 'qc', :status, 10, 5, 15, 0, :lat, :ts)"
                ),
                r,
            )

        # Run 1: now = 2026-12-06 10:00 UTC -> cutoff = 2026-09-07 00:00 UTC (whole boundary day kept!)
        r1 = rollup_and_prune_llm_call_events(
            conn, retention_days=90, prune=True, now=datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc)
        )
        assert r1["pruned_rows"] == 0

        # Run 2: next day 2026-12-07 10:00 UTC -> cutoff = 2026-09-08 00:00 UTC (all 24 pruned cleanly after rollup!)
        r2 = rollup_and_prune_llm_call_events(
            conn, retention_days=90, prune=True, now=datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
        )
        assert r2["pruned_rows"] == 24

        # Run 3: 2026-12-08 10:00 UTC -> boundary day stays 24 forever!
        r3 = rollup_and_prune_llm_call_events(
            conn, retention_days=90, prune=True, now=datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
        )
        assert r3["pruned_rows"] == 0

        stat = conn.execute(
            sa.text(
                "SELECT total_calls, success_calls, error_calls, avg_latency_ms "
                "FROM llm_call_daily_stats WHERE stat_date = '2026-09-07'"
            )
        ).one()
        assert stat[0] == 24
        assert stat[1] == 23
        assert stat[2] == 0  # running is NOT counted as error
        assert stat[3] == 500.0  # NULL latency ignored, not treated as 0

        # H5: verify safe additive-only rollback
        rb = rollback_sys_governance_schema(conn)
        assert rb["dropped_daily_stats"] is True
        assert not sa.inspect(conn).has_table("llm_call_daily_stats")
    engine.dispose()
