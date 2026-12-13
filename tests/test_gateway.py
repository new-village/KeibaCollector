import base64
import hashlib
import time
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from fastmcp.server.auth.auth import AccessToken
from key_value.aio.stores.memory import MemoryStore
from starlette.testclient import TestClient

from gateway import server

BASE = "https://collector.example.org"
API = "https://private.example.org"
CALLBACK = BASE + "/connected"
VERIFIER = "v" * 64
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest())
    .decode()
    .rstrip("=")
)
MCP = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
ACCEPT = {"Accept": "application/json, text/event-stream"}


@pytest.fixture
def gateway(monkeypatch):
    provider = server.CollectorAuth(
        BASE,
        {"client_id": "client", "client_secret": "s" * 40},
        "123",
        store=MemoryStore(),
    )
    mock = Mock(return_value=Mock(content=b'{"races":300}', status_code=200))
    monkeypatch.setattr(server, "read_backend", mock)
    with TestClient(
        server.create_gateway(BASE, API, provider),
        base_url=BASE,
        follow_redirects=False,
    ) as client:
        yield client, provider, mock


def register(c, uri):
    return c.post(
        "/register",
        json={
            "client_name": "KeibaCollector",
            "redirect_uris": [uri],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "openid",
        },
    )


def test_unauthenticated(gateway):
    c, _, backend = gateway
    for route in server.REST_PATHS:
        assert (
            c.get(route.format(year=2026, race_id="2026110108041101")).status_code
            == 401
        )
    assert (
        c.get("/stats", headers={"Authorization": "Bearer invalid"}).status_code == 401
    )
    assert c.post("/mcp", json=MCP, headers=ACCEPT).status_code == 401
    assert c.post("/stats").status_code == 405
    assert c.get("/jobs").status_code == 404
    assert (
        c.get("/.well-known/oauth-protected-resource/mcp").json()["resource"]
        == BASE + "/mcp"
    )
    assert c.get("/.well-known/oauth-authorization-server").json()[
        "scopes_supported"
    ] == ["openid"]
    assert register(c, server.MUSE_CALLBACK).status_code == 201
    assert register(c, server.MUSE_CALLBACK + "?extra=yes").status_code == 400
    assert register(c, "https://other.example.org/callback").status_code == 400
    backend.assert_not_called()


def authorize(c):
    client = register(c, CALLBACK).json()["client_id"]
    params = {
        "response_type": "code",
        "redirect_uri": CALLBACK,
        "client_id": client,
        "scope": "openid",
        "state": "b" * 32,
        "resource": BASE + "/mcp",
    }
    assert c.get("/authorize", params=params).status_code in (302, 400)
    params.update(code_challenge=CHALLENGE, code_challenge_method="S256")
    consent = c.get("/authorize", params=params).headers["location"]
    page = c.get(consent)
    form = {
        field["name"]: field["value"]
        for field in BeautifulSoup(page.text, "html.parser").select(
            "input[type=hidden]"
        )
    }
    upstream = c.post(consent, data={**form, "action": "approve"}).headers["location"]
    assert urlsplit(upstream).hostname == "accounts.google.com"
    google = parse_qs(urlsplit(upstream).query)
    assert google["scope"] == ["openid"]
    assert google["redirect_uri"] == [BASE + "/auth/callback"]
    response = c.get(
        "/auth/callback", params={"state": google["state"][0], "code": "sample"}
    )
    returned = parse_qs(urlsplit(response.headers["location"]).query)
    assert returned["state"] == [params["state"]]
    assert returned["iss"] == [BASE + "/"]
    return {
        "client_id": client,
        "code": returned["code"][0],
        "grant_type": "authorization_code",
        "redirect_uri": CALLBACK,
        "code_verifier": VERIFIER,
        "resource": BASE + "/mcp",
    }


@pytest.mark.parametrize("subject", ["123", "456"])
def test_google_authorization(gateway, monkeypatch, subject):
    c, provider, backend = gateway
    oauth = AsyncMock()
    oauth.fetch_token.return_value = {
        "access_token": "upstream",
        "id_token": "example",
        "scope": "openid",
        "expires_in": 3600,
        "refresh_token": "upstream-refresh",
        "token_type": "Bearer",
    }
    monkeypatch.setattr(provider, "_create_upstream_oauth_client", lambda: oauth)
    verify = Mock(return_value={"sub": subject})
    monkeypatch.setattr(server.id_token, "verify_oauth2_token", verify)
    access = AccessToken(
        token="upstream",
        client_id=subject,
        scopes=["openid"],
        claims={"sub": subject},
        expires_at=int(time.time()) + 3600,
    )
    monkeypatch.setattr(
        provider._token_validator, "verify_token", AsyncMock(return_value=access)
    )
    form = authorize(c)
    assert c.post("/token", data={**form, "code_verifier": "w" * 64}).status_code in (
        400,
        401,
    )
    response = c.post("/token", data=form)
    assert verify.call_args.args[2] == "client"
    if subject != "123":
        assert response.status_code == 401
        assert response.json()["error"] == "invalid_grant"
        backend.assert_not_called()
        return
    assert response.status_code == 200
    assert c.post("/token", data=form).status_code == 401
    token = response.json()["access_token"]
    assert token != "upstream"
    headers = {**ACCEPT, "Authorization": "Bearer " + token}
    assert c.get("/stats?year=2026", headers=headers).json() == {"races": 300}
    backend.assert_called_once_with(API, "/stats", {"year": "2026"})
    result = c.post("/mcp", json=MCP, headers=headers)
    tools = result.json()["result"]["tools"]
    assert {t["name"] for t in tools} == {
        "list_races",
        "race_detail",
        "statistics",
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
    provider.subject = "456"
    assert c.get("/stats", headers=headers).status_code == 401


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
