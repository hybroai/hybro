import json
from pathlib import Path

import httpx
import pytest
from fastapi.routing import APIRoute

FIXTURE_DIR = Path(__file__).parent / "fixtures"
DOCS_PATHS = {"/docs", "/docs/oauth2-redirect", "/openapi.json", "/redoc"}
AUTH_DEPENDENCY_NAMES = {
    "get_proxy",
    "get_current_user",
    "get_optional_user",
    "get_owner_session",
    "get_optional_owner_session",
    "get_machine_account",
    "get_machine_clients",
    "get_owner_clients",
    "get_owner_rules",
    "get_request_client",
}


def _load_fixture(name: str):
    return json.loads((FIXTURE_DIR / name).read_text())


def _route_inventory(app):
    rows = []
    for route in sorted(
        app.routes,
        key=lambda r: (
            getattr(r, "path", ""),
            sorted(getattr(r, "methods", []) or []),
            getattr(r, "name", ""),
        ),
    ):
        path = getattr(route, "path", "")
        if path in DOCS_PATHS:
            continue
        endpoint = getattr(route, "endpoint", None)
        dependencies = []
        auth_dependencies = []
        if isinstance(route, APIRoute):
            dependencies = sorted(
                getattr(dependency.call, "__name__", repr(dependency.call))
                for dependency in route.dependant.dependencies
            )
            auth_dependencies = [
                dependency
                for dependency in dependencies
                if dependency in AUTH_DEPENDENCY_NAMES
            ]
        rows.append(
            {
                "path": path,
                "methods": sorted(getattr(route, "methods", []) or []),
                "name": getattr(route, "name", ""),
                "endpoint_module": getattr(endpoint, "__module__", ""),
                "tags": list(getattr(route, "tags", []) or []),
                "status_code": getattr(route, "status_code", None),
                "dependencies": dependencies,
                "auth_dependencies": auth_dependencies,
                "include_in_schema": getattr(route, "include_in_schema", None),
            }
        )
    return rows


def test_expected_gateway_inventory_records_full_route_contract():
    expected = _load_fixture("api_gateway_route_inventory_expected.json")

    required = {
        "path",
        "methods",
        "name",
        "endpoint_module",
        "tags",
        "status_code",
        "dependencies",
        "auth_dependencies",
        "include_in_schema",
    }

    missing = [
        (row["path"], row["name"], sorted(required - set(row)))
        for row in expected
        if not required.issubset(row)
    ]

    assert missing == []


def test_all_api_routes_are_declared_by_api_gateway():
    from main import app

    expected = _load_fixture("api_gateway_route_inventory_expected.json")
    current = _route_inventory(app)

    expected_by_route = {
        (row["path"], tuple(row["methods"]), row["name"]): row for row in expected
    }
    current_by_route = {
        (row["path"], tuple(row["methods"]), row["name"]): row for row in current
    }

    assert current_by_route.keys() == expected_by_route.keys()
    # A dict keeps one of two equal keys, so a duplicate shows only in the lengths.
    assert len(current) == len(current_by_route)
    assert len(expected) == len(expected_by_route)

    bad = []
    for key, row in current_by_route.items():
        expected_row = expected_by_route[key]
        module = row["endpoint_module"]
        if row["path"] != "/health" and not module.startswith("api_gateway.routes."):
            bad.append((row["path"], module, "api_gateway.routes.*"))
        if not row["include_in_schema"]:
            bad.append((row["path"], "hidden from openapi.json"))
        for field in (
            "endpoint_module",
            "tags",
            "status_code",
            "dependencies",
            "auth_dependencies",
            "include_in_schema",
        ):
            if row[field] != expected_row[field]:
                bad.append((row["path"], field, row[field], expected_row[field]))

    assert bad == []


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/a2a/push/call-1"),
        ("GET", "/sse/room/room-1/status"),
        ("GET", "/agent/agent-1/capability-issues"),
        ("POST", "/agent/agent-1/capability-issues/resolve-all"),
        ("POST", "/agent/capability-issues/issue-1/resolve"),
    ],
)
async def test_a_route_deprecated_in_0_5_0_is_gone(method, path):
    from main import create_app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://localhost"
    ) as client:
        response = await client.request(method, f"/api/v1{path}")

    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}
