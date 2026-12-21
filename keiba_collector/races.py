"""Read one calendar day or race from the monthly result partition."""

from datetime import date
from pathlib import Path
from typing import TypedDict

import keibascraper as ks
import pyarrow.parquet as pq
from pydantic import BaseModel

from .ids import is_synthetic
from .storage import SCHEMA, collection_metadata, partition


class RaceSummary(BaseModel):
    race_id: str
    race_date: date
    race_time: str | None
    place: str | None
    race_number: int | None
    race_name: str | None
    grade: str | None
    surface: str | None
    distance_m: int | None
    head_count: int | None
    has_result: bool


class RaceList(BaseModel):
    date: date
    count: int
    races: list[RaceSummary]


# The API exposes the same JST minute on cards and details.
Race = TypedDict("Race", {**ks.Race.__annotations__, "race_time": str | None})


class RaceDetail(BaseModel):
    race: Race
    runners: list[ks.Runner]
    has_result: bool


def race_rows(root: Path, day: date, race_id: str | None = None):
    path = partition(root, day.year, day.month)
    if not path.is_file():
        return []
    columns = (
        [name for name in SCHEMA.names if name != "odds"]
        if race_id
        else [name for name in RaceSummary.model_fields if name != "has_result"]
    )
    with pq.ParquetFile(path) as file:
        pending = set(collection_metadata(file).get("pending_results", []))
        table = file.read(columns=columns, use_threads=False)
    # Partial horse histories sometimes contain only the date encoded in the ID.
    prefix = race_id or day.strftime("%Y%m%d")
    rows = []
    for index, rid in enumerate(table["race_id"].to_pylist()):
        if not rid.startswith(prefix):
            continue
        row = table.slice(index, 1).to_pylist()[0]
        if race_id:
            row.setdefault("incidents", None)
            for runner in row["runners"] or []:
                runner.setdefault("training_center", None)
                runner.setdefault("blinkers", None)
        row["race_date"] = row["race_date"] or day
        if row["race_time"] is not None:
            row["race_time"] = row["race_time"].strftime("%H:%M")
        row["has_result"] = not is_synthetic(rid) and rid not in pending
        rows.append(row)
    return rows


def list_races(root: Path, day: date) -> RaceList:
    rows = race_rows(root, day)
    rows.sort(key=lambda row: (row["race_time"] or "24:00", row["race_id"]))
    return RaceList(date=day, count=len(rows), races=rows)


def race_detail(root: Path, day: date, race_id: str) -> RaceDetail | None:
    rows = race_rows(root, day, race_id)
    if not rows:
        return None
    (row,) = rows
    runners = row.pop("runners") or []
    runners.sort(key=lambda r: (r["horse_number"] is None, r["horse_number"]))
    return RaceDetail(has_result=row.pop("has_result"), race=row, runners=runners)
