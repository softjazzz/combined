"""同一份方法和路径样例约束前端来源、后端授权与实际注册的路由。"""

import json
from pathlib import Path

import pytest
from fastapi import HTTPException, Request
from starlette.routing import Match

from app.routers import mdt_materials
from app.services.mdt_material import access

FIXTURE = Path(__file__).resolve().parents[3] / "tests/fixtures/mdt-routes.json"
CASES = json.loads(FIXTURE.read_text(encoding="utf-8"))
GATES = {
    "prepare": access.is_prepare,
    "generation": access.is_generation,
    "review": access.is_review,
    "export": access.is_export,
}


def request_for(case):
    path, _, query = case["path"].partition("?")
    return Request(
        dict(
            type="http",
            method=case["method"],
            path=access.ROOT + path,
            headers=[],
            query_string=query.encode(),
        )
    )


def test_every_registered_endpoint_has_an_unambiguous_source_and_gate(monkeypatch):
    routes = mdt_materials.router.routes
    registered = {(method, route.path) for route in routes for method in route.methods}
    covered = set()
    for gate in GATES:
        monkeypatch.setenv(f"MEDQC_MDT_{gate.upper()}_ENABLED", "1")
    for case in CASES["allowed"]:
        request = request_for(case)
        match = next(route for route in routes if route.matches(request.scope)[0] == Match.FULL)
        covered.add((request.method, match.path))
        assert access.is_material_request(request)
        assert [key for key, check in GATES.items() if check(request)] == [case["gate"]], case
        access.require_open_route(request)
        with monkeypatch.context() as patch:
            patch.setenv(f"MEDQC_MDT_{case['gate'].upper()}_ENABLED", "0")
            with pytest.raises(HTTPException) as error:
                access.require_open_route(request)
            assert error.value.status_code == 404
    assert covered == registered


def test_unrecognized_method_or_path_never_opens_even_with_all_flags(monkeypatch):
    for gate in GATES:
        monkeypatch.setenv(f"MEDQC_MDT_{gate.upper()}_ENABLED", "1")
    for case in CASES["denied"]:
        request = request_for(case)
        assert not access.is_material_request(request), case
        with pytest.raises(HTTPException) as error:
            access.require_open_route(request)
        assert error.value.status_code == 404
