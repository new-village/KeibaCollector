from unittest.mock import Mock

import pytest
from starlette.testclient import TestClient

from gateway import server

BASE = "https://collector.example.org"
API = "https://private.example.org"
KEY = "test-only-" + "x" * 32
AUTH = {"X-API-Key": KEY}
MCP = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
ACCEPT = {"Accept": "application/json, text/event-stream"}


@pytest.fixture
def gateway(monkeypatch):
    backend = Mock(return_value=Mock(content=b'{"races":300}', status_code=200))
    monkeypatch.setattr(server, "read_backend", backend)
    with TestClient(
        server.create_gateway(BASE, API, KEY.encode()),
        base_url=BASE,
        follow_redirects=False,
    ) as client:
        yield client, backend


@pytest.mark.parametrize("key", [b"", b"short", b" " * 40, b"x" * 35 + b"\n"])
def test_invalid_configuration(key):
    with pytest.raises(ValueError):
        server.create_gateway(BASE, API, key)


def test_all_routes_require_key(gateway):
    client, backend = gateway
    for route in server.REST_PATHS:
        path = route.format(year=2026, race_id="2026110108041101")
        assert client.get(path).status_code == 401
    assert client.get("/stats", params={"api_key": KEY}).status_code == 401
    for headers in [
        {},
        {"Authorization": "Bearer expired"},
        {"X-API-Key": "wrong"},
        {"Authorization": "Basic " + KEY},
        {**AUTH, "Authorization": "Bearer " + KEY},
        [("X-API-Key", KEY), ("X-API-Key", KEY)],
    ]:
        response = client.post("/mcp", json=MCP, headers=headers)
        assert response.status_code == 401
        assert KEY not in response.text
        assert response.headers["cache-control"] == "no-store"
    backend.assert_not_called()


def test_only_read_routes(gateway):
    client, backend = gateway
    assert client.post("/stats", headers=AUTH).status_code == 405
    for path in ["/jobs", "/connected", "/authorize", "/auth/callback", "/consent"]:
        assert client.get(path, headers=AUTH).status_code == 404
    for path in ["/register", "/token"]:
        assert client.post(path, headers=AUTH).status_code == 404
    assert client.get("/races/abc", headers=AUTH).status_code == 422
    backend.assert_not_called()


def test_openapi(gateway):
    client, backend = gateway
    backend.return_value.json.return_value = {"components": {}}
    spec = client.get("/openapi.json", headers=AUTH).json()
    assert spec["components"]["securitySchemes"]["APIKey"]["name"] == "X-API-Key"
    assert spec["servers"] == [{"url": BASE}]


@pytest.mark.parametrize("auth", [AUTH, {"Authorization": "Bearer " + KEY}])
def test_read_with_key(gateway, auth):
    c, backend = gateway
    headers = {**ACCEPT, **auth}
    assert c.get("/stats?year=2026&unknown=x", headers=headers).json() == {"races": 300}
    backend.assert_called_once_with(API, "/stats", {"year": "2026"})
    result = c.post("/mcp", json=MCP, headers=headers)
    tools = result.json()["result"]["tools"]
    assert {t["name"] for t in tools} == {
        "list_races",
        "race_detail",
        "live_snapshots",
        "statistics",
        "votes",
        "vote_statistics",
        "storage",
        "quality",
        "schema",
    }
    assert all(t["annotations"]["readOnlyHint"] for t in tools)
    response = c.post(
        "/mcp",
        json={
            **MCP,
            "method": "tools/call",
            "params": {"name": "list_races", "arguments": {"date": "2026-11-01"}},
        },
        headers=headers,
    )
    assert not response.json()["result"].get("isError")
    backend.assert_called_with(API, "/races", {"date": "2026-11-01"})


def test_backend_identity(monkeypatch):
    issue = Mock(return_value="backend-identity")
    monkeypatch.setattr(server.id_token, "fetch_id_token", issue)
    get = Mock()
    monkeypatch.setattr(server.requests, "get", get)
    server.read_backend(API, "/quality", {})
    assert issue.call_args.args[1] == API
    assert get.call_args.kwargs["headers"] == {
        "Authorization": "Bearer backend-identity"
    }
    assert get.call_args.kwargs["allow_redirects"] is False


@pytest.mark.parametrize(
    "rid,valid",
    [
        ("20260522XLW5Q23W", True),
        ("2025060105010101", True),
        ("20260522XLW5Q230", False),
        ("20260522YLW5Q23W", False),
        ("20260522XLW5Q23", False),
        ("20260522XLW5Q23w", False),
    ],
)
def test_detail_id_rules(gateway, rid, valid):
    client, backend = gateway
    path = f"/races/{rid}"
    assert client.get(path, headers=AUTH).status_code == (200 if valid else 422)
    response = client.post(
        "/mcp",
        headers={**ACCEPT, **AUTH},
        json={
            **MCP,
            "method": "tools/call",
            "params": {"name": "race_detail", "arguments": {"race_id": rid}},
        },
    )
    assert response.json()["result"]["isError"] is not valid
    if valid:
        assert backend.call_count == 2
        backend.assert_called_with(API, path, {})
    else:
        backend.assert_not_called()


def test_yearly_rest_and_mcp(gateway):
    client, backend = gateway
    backend.return_value.content = b'[{"year":2025,"odds_races":3}]'
    assert client.get("/results/2025", headers=AUTH).status_code == 404
    backend.assert_not_called()
    assert client.get("/stats/yearly", headers=AUTH).json()[0]["odds_races"] == 3
    backend.assert_called_once_with(API, "/stats/yearly", {})
    args = {"period": "yearly"}
    body = {
        **MCP,
        "method": "tools/call",
        "params": {"name": "statistics", "arguments": args},
    }
    response = client.post("/mcp", headers={**ACCEPT, **AUTH}, json=body)
    assert not response.json()["result"]["isError"]
    backend.assert_called_with(API, "/stats/yearly", {"year": None, "month": None})
    args["month"] = 1
    assert client.post("/mcp", headers={**ACCEPT, **AUTH}, json=body).json()["result"][
        "isError"
    ]
    assert backend.call_count == 2


def test_vote_routes_and_mcp(gateway):
    client, backend = gateway
    rid = "2026122007040601"
    path = "/votes/" + rid
    assert (
        client.get(
            path + "?bet_type=win&limit=1&winners_only=true&offset=2", headers=AUTH
        ).status_code
        == 200
    )
    backend.assert_called_with(
        API,
        path,
        {"bet_type": "win", "limit": "1", "offset": "2", "winners_only": "true"},
    )
    for name, args, path in [
        ("vote_statistics", {"year": 2026}, "/stats/votes"),
        ("votes", {"race_id": rid, "bet_type": "win"}, "/votes/" + rid),
    ]:
        reply = client.post(
            "/mcp",
            headers={**ACCEPT, **AUTH},
            json={
                **MCP,
                "method": "tools/call",
                "params": {"name": name, "arguments": args},
            },
        )
        assert not reply.json()["result"]["isError"]
        assert backend.call_args.args[1] == path


def test_live_snapshot_read_only(gateway):
    client, backend = gateway
    path = "/live/2026122706050806"
    args = {"event_id": "a" * 32, "bet_type": "trio", "offset": "1", "limit": "10"}
    assert client.post(path, headers=AUTH).status_code == 405
    assert client.get(path, headers=AUTH, params=args).status_code == 200
    backend.assert_called_once_with(API, path, args)
    request = {
        **MCP,
        "method": "tools/call",
        "params": {
            "name": "live_snapshots",
            "arguments": {"race_id": path.split("/")[-1]},
        },
    }
    response = client.post("/mcp", headers={**ACCEPT, **AUTH}, json=request)
    assert not response.json()["result"]["isError"]
    backend.assert_called_with(
        API, path, {"event_id": None, "bet_type": None, "limit": 50, "offset": 0}
    )
