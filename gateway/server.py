"""OAuth entry point for the read-only REST API and Muse's MCP connector."""

import json
import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import requests
import uvicorn
from anyio import to_thread
from fastmcp import FastMCP
from fastmcp.server.auth.providers.google import GoogleProvider
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2 import id_token
from mcp.server.auth.provider import AuthorizeError, RegistrationError, TokenError
from starlette.responses import HTMLResponse, JSONResponse, Response

MUSE_CALLBACK = "https://agent.meta.ai/api/hatch/oauth/callback"
READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
REST_PATHS = (
    "/health",
    "/stats",
    "/stats/monthly",
    "/stats/daily",
    "/stats/storage",
    "/quality",
    "/schema",
    "/races",
    "/races/{race_id}",
    "/results/{year}",
    "/openapi.json",
)


class CollectorAuth(GoogleProvider):
    """Only the configured Google subject can receive or use a grant."""

    def __init__(self, base, client, subject, *, store=None):
        if not subject.isdecimal() or not client["client_secret"]:
            raise ValueError("Missing Google identity or OAuth configuration")
        self.subject = subject
        self.google_client_id = client["client_id"]
        self.callbacks = (MUSE_CALLBACK, base + "/connected")
        super().__init__(
            client_id=self.google_client_id,
            client_secret=client["client_secret"],
            base_url=base,
            redirect_path="/auth/callback",
            allowed_client_redirect_uris=list(self.callbacks),
            required_scopes=["openid"],
            valid_scopes=["openid"],
            enable_cimd=False,
            forward_resource=False,
            client_storage=store,
            fastmcp_access_token_expiry_seconds=900,
            fallback_refresh_token_expiry_seconds=30 * 86400,
            client_registration_ttl_seconds=30 * 86400,
        )

    async def register_client(self, client_info):
        uris = client_info.redirect_uris or []
        if len(uris) != 1 or str(uris[0]) not in self.callbacks:
            raise RegistrationError("invalid_redirect_uri", "Unapproved callback")
        await super().register_client(client_info)

    async def authorize(self, client, params):
        if (
            str(params.redirect_uri) not in self.callbacks
            or params.redirect_uri not in client.redirect_uris
        ):
            raise AuthorizeError("invalid_request", "Unapproved callback")
        if set(params.scopes or []) - {"openid"}:
            raise AuthorizeError("invalid_scope", "Only openid is supported")
        return await super().authorize(client, params)

    async def _extract_upstream_claims(self, idp_tokens):
        # Check Google's signature, issuer, audience and expiry before issuing a grant.
        try:
            claims = await to_thread.run_sync(
                id_token.verify_oauth2_token,
                idp_tokens["id_token"],
                GoogleRequest(),
                self.google_client_id,
            )
        except (ValueError, KeyError) as exc:
            raise TokenError("invalid_grant", "Invalid Google identity") from exc
        if claims.get("sub") != self.subject:
            raise TokenError("invalid_grant", "Account not authorized")

    async def load_access_token(self, token):
        identity = await super().load_access_token(token)
        if identity and identity.claims.get("sub") == self.subject:
            return identity
        return None


def read_backend(backend, path, params):
    # Build a new request. Never forward client credentials, headers or destinations.
    identity = id_token.fetch_id_token(GoogleRequest(), backend)
    return requests.get(
        backend + path,
        params=params,
        timeout=(5, 90),
        allow_redirects=False,
        headers={"Authorization": "Bearer " + identity},
    )


def create_gateway(base, backend, auth):
    mcp = FastMCP("KeibaCollector", auth=auth)
    host = urlsplit(base).netloc
    page = Path(__file__).with_name("index.html").read_text()

    @mcp.custom_route("/", methods=["GET"])
    @mcp.custom_route("/connected", methods=["GET"])
    async def home(request):
        return HTMLResponse(
            page,
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
            },
        )

    async def rest(request):
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if (
            scheme.lower() != "bearer"
            or not token
            or not await auth.verify_token(token)
        ):
            return JSONResponse(
                {"detail": "OAuth required"},
                status_code=401,
                headers={
                    "WWW-Authenticate": f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource/mcp"'
                },
            )
        path = request.url.path
        if any(
            not value.isascii() or not value.isdecimal()
            for value in request.path_params.values()
        ):
            return JSONResponse({"detail": "Invalid ID"}, status_code=422)
        return await to_thread.run_sync(proxy, path, dict(request.query_params))

    def proxy(path, params):
        try:
            response = read_backend(backend, path, params)
        except requests.RequestException:
            return JSONResponse({"detail": "API unavailable"}, status_code=502)
        if response.status_code not in (200, 404, 422):
            return JSONResponse({"detail": "API unavailable"}, status_code=502)
        return Response(
            response.content,
            media_type="application/json",
            status_code=response.status_code,
            headers={"Cache-Control": "no-store"},
        )

    for path in REST_PATHS:
        mcp.custom_route(path, methods=["GET"])(rest)

    def query(path, **params):
        result = proxy(path, params)
        if result.status_code != 200:
            raise ValueError(f"KeibaCollector returned HTTP {result.status_code}")
        return json.loads(result.body)

    @mcp.tool(annotations=READ_ONLY)
    def list_races(date: str):
        """指定日（YYYY-MM-DD、日本時間）のレース一覧を発走時刻順に取得します。"""
        return query("/races", date=date)

    @mcp.tool(annotations=READ_ONLY)
    def race_detail(race_id: str):
        """16桁のレースIDからレース詳細、馬番順の出走馬、結果の有無を取得します。"""
        if len(race_id) != 16 or not race_id.isascii() or not race_id.isdecimal():
            raise ValueError("Expected 16 digits")
        return query("/races/" + race_id)

    @mcp.tool(annotations=READ_ONLY)
    def statistics(
        period: Literal["total", "monthly", "daily"] = "total",
        year: int | None = None,
        month: int | None = None,
    ):
        """収集件数を全体、月別、日別で集計します。月指定には年が必要です。"""
        if period == "monthly" and month is not None:
            raise ValueError("Use year only for monthly totals")
        return query(
            "/stats" if period == "total" else "/stats/" + period,
            year=year,
            month=month,
        )

    @mcp.tool(annotations=READ_ONLY)
    def quality(year: int | None = None, month: int | None = None, limit: int = 100):
        """結果・オッズ・馬の取得率、欠損 ID、重複件数を取得します。"""
        return query("/quality", year=year, month=month, limit=limit)

    @mcp.tool(annotations=READ_ONLY)
    def storage():
        """Parquet のファイル数、容量、更新日時を取得します。"""
        return query("/stats/storage")

    @mcp.tool(annotations=READ_ONLY)
    def schema():
        """データごとの一意キーと項目の型を取得します。"""
        return query("/schema")

    return mcp.http_app(
        path="/mcp",
        stateless_http=True,
        json_response=True,
        allowed_hosts=[host],
        allowed_origins=[base],
        max_request_body_size=65536,
    )


if __name__ == "__main__":
    base = os.environ["GATEWAY_URL"]
    backend = os.environ["API_URL"]
    client = json.loads(Path("/secrets/client.json").read_text())["web"]
    if client["redirect_uris"] != [base + "/auth/callback"]:
        raise ValueError("OAuth redirect does not match the gateway")
    provider = CollectorAuth(base, client, os.environ["GOOGLE_SUBJECT"])
    uvicorn.run(
        create_gateway(base, backend, provider),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8080")),
        access_log=False,
    )
