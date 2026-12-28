"""API-key protected entry point for the read-only REST API and MCP tools."""

import hmac
import json
import os
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import requests
import uvicorn
from anyio import to_thread
from fastmcp import FastMCP
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2 import id_token
from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response

READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
RACE_ID = re.compile(r"[0-9]{8}(?:[0-9]{8}|X[A-Z2-7]{7})")
REST_PATHS = (
    "/health",
    "/stats",
    "/stats/yearly",
    "/stats/monthly",
    "/stats/daily",
    "/stats/storage",
    "/stats/votes",
    "/votes/{race_id}",
    "/live/{race_id}",
    "/quality",
    "/schema",
    "/races",
    "/races/{race_id}",
    "/openapi.json",
)


class RequireAPIKey:
    """Authenticate before routing, including discovery, errors and MCP sessions."""

    def __init__(self, app, *, key: bytes):
        self.app = app
        self.key = key

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        candidates = headers.getlist("x-api-key")
        for value in headers.getlist("authorization"):
            scheme, _, token = value.partition(" ")
            candidates.append(token if scheme.lower() == "bearer" else "")
        if len(candidates) != 1 or not hmac.compare_digest(
            candidates[0].encode("latin1"), self.key
        ):
            response = JSONResponse(
                {"detail": "API key required"},
                status_code=401,
                headers={
                    "Cache-Control": "no-store",
                    "WWW-Authenticate": 'ApiKey realm="KeibaCollector"',
                },
            )
            await response(scope, receive, send)
            return
        clean = [
            (name, value)
            for name, value in scope["headers"]
            if name.lower() not in (b"authorization", b"x-api-key")
        ]
        await self.app({**scope, "headers": clean}, receive, send)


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


def create_gateway(base: str, backend: str, key: bytes):
    if len(key) < 32 or not key.isascii() or any(c <= 32 or c >= 127 for c in key):
        raise ValueError("A strong non-empty gateway key is required")
    mcp = FastMCP("KeibaCollector")
    host = urlsplit(base).netloc

    async def rest(request):
        path = request.url.path
        if "race_id" in request.path_params and not RACE_ID.fullmatch(
            request.path_params["race_id"]
        ):
            return JSONResponse({"detail": "Invalid ID"}, status_code=422)
        params = {
            k: v
            for k, v in request.query_params.items()
            if k
            in {
                "date",
                "year",
                "month",
                "limit",
                "bet_type",
                "offset",
                "winners_only",
                "event_id",
            }
        }
        return await to_thread.run_sync(proxy, path, params)

    def proxy(path, params):
        try:
            response = read_backend(backend, path, params)
        except requests.RequestException:
            return JSONResponse({"detail": "API unavailable"}, status_code=502)
        if response.status_code not in (200, 404, 422):
            return JSONResponse({"detail": "API unavailable"}, status_code=502)
        if path == "/openapi.json" and response.status_code == 200:
            schema = response.json()
            schema.setdefault("components", {})["securitySchemes"] = {
                "APIKey": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
                "BearerKey": {"type": "http", "scheme": "bearer"},
            }
            schema["security"] = [{"APIKey": []}, {"BearerKey": []}]
            schema["servers"] = [{"url": base}]
            return JSONResponse(schema, headers={"Cache-Control": "no-store"})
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
        """数字16桁のJRA IDまたは疑似ID（YYYYMMDD＋X＋7文字）からレース詳細、馬番順の出走馬、結果の有無を取得します。"""
        if not RACE_ID.fullmatch(race_id):
            raise ValueError("Expected a JRA or synthetic race ID")
        return query("/races/" + race_id)

    @mcp.tool(annotations=READ_ONLY)
    def live_snapshots(
        race_id: str,
        event_id: str | None = None,
        bet_type: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ):
        """収集枠ごとの状態・時刻・品質。event_id で出馬表や結果の版を、bet_type 併用で券種別オッズを参照します。"""
        if not re.fullmatch(r"[0-9]{16}", race_id):
            raise ValueError("Expected a JRA race ID")
        return query(
            "/live/" + race_id,
            event_id=event_id,
            bet_type=bet_type,
            offset=offset,
            limit=limit,
        )

    @mcp.tool(annotations=READ_ONLY)
    def vote_statistics(year: int | None = None, month: int | None = None):
        """JRAの券種別発売票数、発売金額、返還票数、買い目数。全期間・年・年月で集計します。"""
        return query("/stats/votes", year=year, month=month)

    @mcp.tool(annotations=READ_ONLY)
    def votes(
        race_id: str,
        bet_type: Literal[
            "win", "place", "bracket", "quinella", "wide", "exacta", "trio", "trifecta"
        ]
        | None = None,
        winners_only: bool = False,
        offset: int = 0,
        limit: int = 50,
    ):
        """レースの確定発売票数と買い目別の人気・得票率・的中・返還。limit=0 は集計のみ。次ページには next_offset を使います。"""
        if not re.fullmatch(r"[0-9]{16}", race_id):
            raise ValueError("Expected a JRA race ID")
        return query(
            "/votes/" + race_id,
            bet_type=bet_type,
            winners_only=winners_only,
            offset=offset,
            limit=limit,
        )

    @mcp.tool(annotations=READ_ONLY)
    def statistics(
        period: Literal["total", "yearly", "monthly", "daily"] = "total",
        year: int | None = None,
        month: int | None = None,
    ):
        """全体・年別・月別・日別の収集件数と鮮度。odds は保存時点数、odds_races は対象レース数。前日・当日時系列・確定別と発売票数も返します。年別は引数なし、月別は年で絞り込み可。"""
        if period == "yearly" and (year is not None or month is not None):
            raise ValueError("Use total with year to select a single year")
        if period == "monthly" and month is not None:
            raise ValueError("Use year only for monthly totals")
        return query(
            "/stats" if period == "total" else "/stats/" + period,
            year=year,
            month=month,
        )

    @mcp.tool(annotations=READ_ONLY)
    def quality(year: int | None = None, month: int | None = None, limit: int = 100):
        """結果・オッズ・馬の取得率、欠損 ID、重複件数を取得します。votes は昨日まで60日間の結果取得済みレースが対象。result_failures は月別の取得失敗記録、pending_results はその他の結果待ち。odds は月別、final_odds は日別の確定分です。"""
        return query("/quality", year=year, month=month, limit=limit)

    @mcp.tool(annotations=READ_ONLY)
    def storage():
        """Parquet のファイル数、容量、更新日時を取得します。"""
        return query("/stats/storage")

    @mcp.tool(annotations=READ_ONLY)
    def schema():
        """データごとの一意キーと項目の型を取得します。"""
        return query("/schema")

    app = mcp.http_app(
        path="/mcp",
        stateless_http=True,
        json_response=True,
        allowed_hosts=[host],
        allowed_origins=[base],
        max_request_body_size=65536,
    )
    app.add_middleware(RequireAPIKey, key=key)
    return app


if __name__ == "__main__":
    key = Path("/secrets/api-key").read_bytes().strip()
    uvicorn.run(
        create_gateway(os.environ["GATEWAY_URL"], os.environ["API_URL"], key),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8080")),
        access_log=False,
    )
