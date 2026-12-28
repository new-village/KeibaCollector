"""Read-only FastAPI application over the collector's Parquet snapshots."""

from datetime import date
from pathlib import Path
from typing import Annotated

import keibascraper as ks
from fastapi import FastAPI, HTTPException, Query
from fastapi import Path as PathParam

from . import live_view, races, stats, votes
from .ids import READ_PATTERN
from .inventory import Inventory
from .odds import HISTORY
from .storage import HORSE_SCHEMA, SCHEMA

Year = Annotated[int, Query(ge=1000, le=9999)]
Month = Annotated[int, Query(ge=1, le=12)]


def validate_period(year, month):
    if month is not None and year is None:
        raise HTTPException(422, "Specify year with month")


def fields(schema):
    return {field.name: str(field.type) for field in schema}


def create_app(root: Path, *, bucket=None) -> FastAPI:
    inventory = Inventory(root, bucket)
    app = FastAPI(
        title="KeibaCollector",
        description="保存済みの競馬データを参照します。日付と発走時刻は日本時間です。",
    )

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/races", tags=["races"])
    def list_races(
        day: Annotated[
            str, Query(alias="date", pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
        ],
    ) -> races.RaceList:
        """指定日に保存されたレースを発走時刻順に返します。未定は末尾です。"""
        try:
            target = date.fromisoformat(day)
        except ValueError:
            raise HTTPException(422, "Invalid date") from None
        return races.list_races(root, target)

    @app.get("/races/{race_id}", tags=["races"])
    def get_race(
        race_id: Annotated[str, PathParam(pattern=READ_PATTERN)],
    ) -> races.RaceDetail:
        """JRA ID または疑似IDでレース詳細と馬番順の出走馬を返します。has_result は result の保存有無です。"""
        try:
            day = date.fromisoformat(race_id[:8])
        except ValueError:
            raise HTTPException(422, "Invalid race date") from None
        detail = races.race_detail(root, day, race_id)
        if detail is None:
            raise HTTPException(404, "Race not collected")
        return detail

    @app.get("/live/{race_id}", tags=["races"])
    def live(
        race_id: Annotated[str, PathParam(pattern=r"^[0-9]{16}$")],
        event_id: Annotated[str | None, Query(pattern=r"^[a-f0-9]{32}$")] = None,
        bet_type: ks.BetType | None = None,
        offset: Annotated[int, Query(ge=0, le=100000)] = 0,
        limit: Annotated[int, Query(ge=0, le=500)] = 50,
    ):
        """収集予定・実績・品質の一覧。event_id で保存版を指定。オッズの明細には bet_type が必要です。"""
        try:
            date.fromisoformat(race_id[:8])
        except ValueError:
            raise HTTPException(422, "Invalid race date") from None
        if event_id is None:
            detail = live_view.timeline(root, race_id)
        else:
            try:
                detail = live_view.detail(
                    root, race_id, event_id, bet_type, offset, limit
                )
            except ValueError:
                raise HTTPException(
                    422, "Invalid snapshot or missing bet_type"
                ) from None
        if detail is None:
            raise HTTPException(404, "Snapshot not available")
        return detail

    @app.get("/votes/{race_id}", tags=["votes"])
    def vote_detail(
        race_id: Annotated[str, PathParam(pattern=r"^[0-9]{16}$")],
        bet_type: ks.BetType | None = None,
        winners_only: bool = False,
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=0, le=500)] = 50,
    ) -> votes.VoteDetail:
        """確定発売票数。全券種の集計と買い目明細を返します。limit=0 は集計のみ。"""
        try:
            date.fromisoformat(race_id[:8])
        except ValueError:
            raise HTTPException(422, "Invalid race date") from None
        detail = votes.detail(root, race_id, bet_type, winners_only, offset, limit)
        if detail is None:
            raise HTTPException(404, "Votes not collected")
        return detail

    @app.get("/stats/votes", tags=["votes"])
    def vote_statistics(
        year: Year | None = None, month: Month | None = None
    ) -> dict[str, stats.VoteMarket]:
        """券種別の発売レース数、買い目数、有効票数・金額と返還票数。"""
        validate_period(year, month)
        return stats.market_totals(inventory, year, month)

    @app.get("/stats", tags=["stats"])
    def totals(year: Year | None = None, month: Month | None = None) -> stats.Counts:
        """全期間、年または年月の件数。実頭数は対象期間内で重複を除きます。"""
        validate_period(year, month)
        groups, registered, _ = stats.aggregate(inventory, year, month)
        return groups[""].counts(registered, all_profiles=year is None)

    @app.get("/stats/yearly", tags=["stats"])
    def yearly() -> list[stats.Yearly]:
        """開催年ごとの件数とデータの鮮度を年順に返します。"""
        groups, registered, _ = stats.aggregate(inventory, group_by=4)
        return [
            stats.Yearly(year=int(year), **group.counts(registered).model_dump())
            for year, group in groups.items()
        ]

    @app.get("/stats/monthly", tags=["stats"])
    def monthly(year: Year | None = None) -> list[stats.Monthly]:
        """保存されたデータを年月順に集計します。"""
        groups, registered, _ = stats.aggregate(inventory, year, group_by=6)
        return [
            stats.Monthly(
                month=f"{ym[:4]}-{ym[4:]}",
                closed=group.closed,
                before=group.before,
                **group.counts(registered).model_dump(),
            )
            for ym, group in groups.items()
        ]

    @app.get("/stats/daily", tags=["stats"])
    def daily(
        year: Year | None = None, month: Month | None = None
    ) -> list[stats.Daily]:
        """保存されたデータを開催日順に集計します。"""
        validate_period(year, month)
        groups, registered, _ = stats.aggregate(inventory, year, month, group_by=8)
        return [
            stats.Daily(
                date=date.fromisoformat(day), **group.counts(registered).model_dump()
            )
            for day, group in groups.items()
        ]

    @app.get("/stats/storage", tags=["stats"])
    def storage() -> stats.Storage:
        """データ別のファイル数、バイト数と最終更新時刻を返します。"""
        return stats.storage(inventory)

    @app.get("/quality", tags=["stats"])
    def quality(
        year: Year | None = None,
        month: Month | None = None,
        limit: Annotated[int, Query(ge=0, le=1000)] = 100,
    ) -> stats.Quality:
        """取得率と結果未取得の内訳。odds は月別、final_odds は日別の確定分。limit は各ID一覧の最大件数です。"""
        validate_period(year, month)
        return stats.quality(inventory, year, month, limit)

    @app.get("/schema")
    def schema():
        """論理データごとの一意キーと Parquet の列型。"""
        return {
            "races": {
                "key": ["race_id"],
                "fields": fields(
                    f
                    for f in SCHEMA
                    if f.name not in ("runners", "odds", "payouts", "refunds")
                ),
            },
            "runners": {
                "key": ["race_id", "horse_id"],
                "fallback_key": ["race_id", "horse_number"],
                "fields": fields(SCHEMA.field("runners").type.value_type),
            },
            "payouts": {
                "key": ["race_id"],
                "fields": fields(
                    SCHEMA.field(name) for name in ("race_id", "payouts", "refunds")
                ),
            },
            "votes": {
                "key": ["race_id", "bet_type"],
                "ticket_key": ["race_id", "bet_type", "numbers"],
                "fields": fields(votes.VOTES),
            },
            "odds": {"key": ["race_id", "source_time"], "fields": fields(HISTORY)},
            "horses": {"key": ["horse_id"], "fields": fields(HORSE_SCHEMA)},
        }

    return app
