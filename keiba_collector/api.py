"""Read-only FastAPI application over the collector's Parquet snapshots."""

from datetime import date
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query
from fastapi import Path as PathParam

from . import races, stats
from .ids import READ_PATTERN
from .odds import HISTORY
from .storage import HORSE_SCHEMA, SCHEMA, partition, summary

Year = Annotated[int, Query(ge=1000, le=9999)]
Month = Annotated[int, Query(ge=1, le=12)]


def validate_period(year, month):
    if month is not None and year is None:
        raise HTTPException(422, "Specify year with month")


def fields(schema):
    return {field.name: str(field.type) for field in schema}


def create_app(root: Path) -> FastAPI:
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

    @app.get("/stats", tags=["stats"])
    def totals(year: Year | None = None, month: Month | None = None) -> stats.Counts:
        """全期間、年または年月の件数。実頭数は対象期間内で重複を除きます。"""
        validate_period(year, month)
        registered, _ = stats.profiles(root)
        return stats.aggregate(root, year, month)[""].counts(registered)

    @app.get("/stats/monthly", tags=["stats"])
    def monthly(year: Year | None = None) -> list[stats.Monthly]:
        """保存されたデータを年月順に集計します。"""
        registered, _ = stats.profiles(root)
        groups = stats.aggregate(root, year, group_by=6)
        return [
            stats.Monthly(
                month=f"{ym[:4]}-{ym[4:]}", **group.counts(registered).model_dump()
            )
            for ym, group in groups.items()
        ]

    @app.get("/stats/daily", tags=["stats"])
    def daily(
        year: Year | None = None, month: Month | None = None
    ) -> list[stats.Daily]:
        """保存されたデータを開催日順に集計します。"""
        validate_period(year, month)
        registered, _ = stats.profiles(root)
        groups = stats.aggregate(root, year, month, group_by=8)
        return [
            stats.Daily(
                date=date.fromisoformat(day), **group.counts(registered).model_dump()
            )
            for day, group in groups.items()
        ]

    @app.get("/stats/storage", tags=["stats"])
    def storage() -> stats.Storage:
        """データ別のファイル数、バイト数と最終更新時刻を返します。"""
        return stats.storage(root)

    @app.get("/quality", tags=["stats"])
    def quality(
        year: Year | None = None,
        month: Month | None = None,
        limit: Annotated[int, Query(ge=0, le=1000)] = 100,
    ) -> stats.Quality:
        """取得率と重複件数。limit は各 missing_ids の最大件数です。"""
        validate_period(year, month)
        return stats.quality(root, year, month, limit)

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
            "odds": {"key": ["race_id", "source_time"], "fields": fields(HISTORY)},
            "horses": {"key": ["horse_id"], "fields": fields(HORSE_SCHEMA)},
        }

    @app.get("/results/{year}")
    def results(year: int):
        months = []
        for month in range(1, 13):
            path = partition(root, year, month)
            if path.is_file():
                months.append(summary(path))
        if not months:
            raise HTTPException(404, "Year not collected")
        return {
            "year": year,
            "races": sum(m["races"] for m in months),
            "jra_races": sum(m["jra_races"] for m in months),
            "synthetic_races": sum(m["synthetic_races"] for m in months),
            "months": months,
        }

    return app
