"""Aggregate keys and collection flags without loading individual betting quotes."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path

import pyarrow.parquet as pq
from pydantic import BaseModel

from .ids import is_synthetic
from .odds import JST
from .storage import collection_metadata


class Counts(BaseModel):
    races: int
    jra_races: int
    synthetic_races: int
    results: int
    runners: int
    horses: int
    payouts: int
    odds: int
    odds_races: int
    earliest_race_date: date | None
    latest_result_date: date | None
    latest_entry_date: date | None
    latest_odds_at: datetime | None


class Yearly(Counts):
    year: int


class Monthly(Counts):
    month: str
    closed: bool
    before: date | None


class Daily(Counts):
    date: date


class Duplicates(BaseModel):
    races: int
    runners: int
    horses: int
    odds: int


class Coverage(BaseModel):
    expected: int
    missing: int
    coverage_pct: float | None
    missing_ids: list[str]


class Quality(BaseModel):
    results: Coverage
    odds: Coverage
    horses: Coverage
    runners_without_horse_id: int
    duplicates: Duplicates


class Size(BaseModel):
    files: int = 0
    bytes: int = 0
    updated_at: datetime | None = None


class Storage(Size):
    datasets: dict[str, Size]


@dataclass
class Totals:
    races: int = 0
    synthetic_races: int = 0
    runners: int = 0
    payouts: int = 0
    no_horse_id: int = 0
    duplicate_runners: int = 0
    snapshots: int = 0
    odds_ids: set[str] = field(default_factory=set)
    latest_odds_at: datetime | None = None
    latest_entry_date: date | None = None
    closed: bool = False
    before: date | None = None
    duplicate_odds: int = 0
    race_ids: set[str] = field(default_factory=set)
    results: set[str] = field(default_factory=set)
    missing_results: set[str] = field(default_factory=set)
    missing_odds: set[str] = field(default_factory=set)
    horse_ids: set[str] = field(default_factory=set)

    def add(self, other):
        self.races += other.races
        self.synthetic_races += other.synthetic_races
        self.runners += other.runners
        self.payouts += other.payouts
        self.no_horse_id += other.no_horse_id
        self.duplicate_runners += other.duplicate_runners
        self.snapshots += other.snapshots
        self.odds_ids.update(other.odds_ids)
        if other.latest_odds_at and (
            not self.latest_odds_at or other.latest_odds_at > self.latest_odds_at
        ):
            self.latest_odds_at = other.latest_odds_at
        if other.latest_entry_date and (
            not self.latest_entry_date
            or other.latest_entry_date > self.latest_entry_date
        ):
            self.latest_entry_date = other.latest_entry_date
        self.duplicate_odds += other.duplicate_odds
        self.race_ids.update(other.race_ids)
        self.results.update(other.results)
        self.missing_results.update(other.missing_results)
        self.missing_odds.update(other.missing_odds)
        self.horse_ids.update(other.horse_ids)

    def counts(self, profiles, *, all_profiles=False):
        return Counts(
            races=self.races,
            jra_races=self.races - self.synthetic_races,
            synthetic_races=self.synthetic_races,
            results=len(self.results),
            runners=self.runners,
            horses=len(profiles) if all_profiles else len(self.horse_ids & profiles),
            payouts=self.payouts,
            odds=self.snapshots,
            odds_races=len(self.odds_ids),
            earliest_race_date=date.fromisoformat(min(self.race_ids)[:8])
            if self.race_ids
            else None,
            latest_result_date=date.fromisoformat(max(self.results)[:8])
            if self.results
            else None,
            latest_entry_date=self.latest_entry_date,
            latest_odds_at=self.latest_odds_at,
        )


def files(root, year=None, month=None):
    y = str(year) if year else "????"
    m = f"{month:02}" if month else "??"
    ym = f"year={y}/month={m}"
    yield from (root / "results").glob(f"{ym}/results.parquet")
    yield from (root / "odds").glob(f"{ym}/day=??/odds.parquet")


def version(path):
    info = path.stat()
    return info.st_mtime_ns, info.st_size, info.st_ino


# Cache projections by file version. A new Parquet snapshot changes the cache key.
@lru_cache(maxsize=192)
def result_days(path, revision):
    days = defaultdict(Totals)
    with pq.ParquetFile(path) as file:
        info = collection_metadata(file)
        pending = set(info.get("pending_results", []))
        missing_odds = set(info["missing_odds"])
        rows = file.read(
            columns=[
                "race_id",
                "race_time",
                "runners.list.element.horse_id",
                "runners.list.element.horse_number",
                "payouts.list.element.payout_yen",
            ],
            use_threads=False,
        )
    for rid in info["missing"]:
        days[rid[:8]].missing_results.add(rid)

    seen = set()
    for row in rows.to_pylist():
        rid = row["race_id"]
        day = days[rid[:8]]
        day.races += 1
        day.race_ids.add(rid)
        if is_synthetic(rid):
            day.synthetic_races += 1
        elif rid not in pending:
            day.results.add(rid)
            if rid in missing_odds:
                day.missing_odds.add(rid)
        elif row["race_time"] is not None:
            # Pending horse histories lack a scheduled post time. Only cards have one.
            day.latest_entry_date = date.fromisoformat(rid[:8])
        day.payouts += len(row["payouts"] or [])
        for runner in row["runners"] or []:
            day.runners += 1
            hid = runner["horse_id"]
            if hid:
                day.horse_ids.add(hid)
            else:
                day.no_horse_id += 1
            key = (rid, hid or runner["horse_number"])
            if key in seen:
                day.duplicate_runners += 1
            seen.add(key)
    before = date.fromisoformat(info["before"]) if info.get("before") else None
    for day in days.values():
        day.closed = info.get("closed", False)
        day.before = before
    return days


@lru_cache(maxsize=512)
def odds_days(path, revision):
    days = defaultdict(Totals)
    with pq.ParquetFile(path) as file:
        rows = file.read(
            columns=["race_id", "source_time", "collected_at"], use_threads=False
        )
    seen = set()
    for rid, stamp, collected in zip(
        rows["race_id"].to_pylist(),
        rows["source_time"].to_pylist(),
        rows["collected_at"].to_pylist(),
        strict=True,
    ):
        day = days[rid[:8]]
        day.snapshots += 1
        day.odds_ids.add(rid)
        if collected and (not day.latest_odds_at or collected > day.latest_odds_at):
            day.latest_odds_at = collected.astimezone(JST)
        if (rid, stamp) in seen:
            day.duplicate_odds += 1
        seen.add((rid, stamp))
    return days


@lru_cache(maxsize=2)
def horse_index(path, revision):
    with pq.ParquetFile(path) as file:
        ids = file.read(columns=["horse_id"])["horse_id"].to_pylist()
    profiles = set(ids)
    duplicates = len(ids) - len(profiles)
    profiles.discard(None)
    profiles.discard("")
    return profiles, duplicates


def profiles(root):
    path = root / "horses/data.parquet"
    return horse_index(path, version(path)) if path.is_file() else (set(), 0)


def aggregate(root: Path, year=None, month=None, *, group_by=0):
    groups = defaultdict(Totals)
    if not group_by:
        groups[""] = Totals()
    for path in files(root, year, month):
        read = result_days if path.name == "results.parquet" else odds_days
        for day, partial in read(path, version(path)).items():
            group = groups[day[:group_by]]
            group.add(partial)
            if group_by == 6 and path.name == "results.parquet":
                group.closed = partial.closed
                group.before = partial.before
    return dict(sorted(groups.items()))


def coverage(expected, missing, limit):
    return Coverage(
        expected=len(expected),
        missing=len(missing),
        coverage_pct=round(100 * (1 - len(missing) / len(expected)), 2)
        if expected
        else None,
        missing_ids=sorted(missing)[:limit],
    )


def quality(root, year, month, limit):
    totals = aggregate(root, year, month)[""]
    registered, duplicate_horses = profiles(root)
    # Do not flag today's cards or future races as failed results.
    today = datetime.now(JST).strftime("%Y%m%d")
    past = {rid for rid in totals.race_ids if rid[:8] < today and not is_synthetic(rid)}
    expected = past | totals.results | totals.missing_results
    return Quality(
        results=coverage(expected, expected - totals.results, limit),
        odds=coverage(totals.results, totals.missing_odds, limit),
        horses=coverage(totals.horse_ids, totals.horse_ids - registered, limit),
        runners_without_horse_id=totals.no_horse_id,
        duplicates=Duplicates(
            races=totals.races - len(totals.race_ids),
            runners=totals.duplicate_runners,
            horses=duplicate_horses,
            odds=totals.duplicate_odds,
        ),
    )


def storage(root):
    report = Storage(datasets={name: Size() for name in ("results", "odds", "horses")})
    paths = list(files(root))
    horses = root / "horses/data.parquet"
    if horses.is_file():
        paths.append(horses)
    for path in paths:
        info = path.stat()
        updated = datetime.fromtimestamp(info.st_mtime, JST)
        for group in (report, report.datasets[path.relative_to(root).parts[0]]):
            group.files += 1
            group.bytes += info.st_size
            if group.updated_at is None or group.updated_at < updated:
                group.updated_at = updated
    return report
