"""Aggregate keys and collection flags without loading individual betting quotes."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import pyarrow.parquet as pq
from pydantic import BaseModel

from .ids import CANCELLED, is_synthetic
from .odds import JST
from .storage import collection_metadata
from .votes import REPORT_DAYS, read_votes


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
    advance_odds_races: int
    intraday_odds_races: int
    intraday_odds: int
    final_odds_races: int
    vote_races: int
    vote_selections: int
    total_votes: int
    vote_amount_yen: int
    refunded_votes: int
    latest_vote_date: date | None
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


class RaceIds(BaseModel):
    count: int
    ids: list[str]


class Quality(BaseModel):
    results: Coverage
    cancelled: RaceIds
    result_failures: RaceIds
    pending_results: RaceIds
    votes: Coverage
    final_odds: Coverage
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


class VoteMarket(BaseModel):
    races: int = 0
    total_votes: int = 0
    amount_yen: int = 0
    refunded_votes: int = 0
    selections: int = 0

    def add(self, other):
        self.races += other.races
        self.total_votes += other.total_votes
        self.amount_yen += other.amount_yen
        self.refunded_votes += other.refunded_votes
        self.selections += other.selections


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
    advance_ids: set[str] = field(default_factory=set)
    intraday_ids: set[str] = field(default_factory=set)
    intraday_snapshots: int = 0
    vote_ids: set[str] = field(default_factory=set)
    markets: dict[str, VoteMarket] = field(
        default_factory=lambda: defaultdict(VoteMarket)
    )
    final_ids: set[str] = field(default_factory=set)
    latest_odds_at: datetime | None = None
    latest_entry_date: date | None = None
    closed: bool = False
    before: date | None = None
    duplicate_odds: int = 0
    race_ids: set[str] = field(default_factory=set)
    results: set[str] = field(default_factory=set)
    cancelled: set[str] = field(default_factory=set)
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
        self.advance_ids.update(other.advance_ids)
        self.intraday_ids.update(other.intraday_ids)
        self.intraday_snapshots += other.intraday_snapshots
        self.final_ids.update(other.final_ids)
        self.vote_ids.update(other.vote_ids)
        for market, totals in other.markets.items():
            self.markets[market].add(totals)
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
        self.cancelled.update(other.cancelled)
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
            advance_odds_races=len(self.advance_ids),
            intraday_odds_races=len(self.intraday_ids),
            intraday_odds=self.intraday_snapshots,
            final_odds_races=len(self.final_ids),
            vote_races=len(self.vote_ids),
            vote_selections=sum(m.selections for m in self.markets.values()),
            total_votes=sum(m.total_votes for m in self.markets.values()),
            vote_amount_yen=sum(m.amount_yen for m in self.markets.values()),
            refunded_votes=sum(m.refunded_votes for m in self.markets.values()),
            latest_vote_date=date.fromisoformat(max(self.vote_ids)[:8])
            if self.vote_ids
            else None,
            earliest_race_date=date.fromisoformat(min(self.race_ids)[:8])
            if self.race_ids
            else None,
            latest_result_date=date.fromisoformat(max(self.results)[:8])
            if self.results
            else None,
            latest_entry_date=self.latest_entry_date,
            latest_odds_at=self.latest_odds_at,
        )


def result_days(path):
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
    for rid in info["cancelled"]:
        days[rid[:8]].cancelled.add(rid)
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


def odds_days(path):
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
        if stamp == "0000":
            day.advance_ids.add(rid)
        elif stamp == "9999":
            day.final_ids.add(rid)
        elif (
            stamp
            and len(stamp) == 4
            and stamp.isascii()
            and stamp.isdigit()
            and stamp[:2] < "24"
            and stamp[2:] < "60"
        ):
            day.intraday_ids.add(rid)
            day.intraday_snapshots += 1
        if collected and (not day.latest_odds_at or collected > day.latest_odds_at):
            day.latest_odds_at = collected.astimezone(JST)
        if (rid, stamp) in seen:
            day.duplicate_odds += 1
        seen.add((rid, stamp))
    return days


def vote_days(path):
    days = defaultdict(Totals)
    for row in read_votes(path, summary=True).to_pylist():
        rid = row["race_id"]
        day = days[rid[:8]]
        day.vote_ids.add(rid)
        total = row["total_votes"]
        day.markets[row["bet_type"]].add(
            VoteMarket(
                races=1,
                total_votes=total,
                amount_yen=total * 100,
                refunded_votes=row["refunded_votes"],
                selections=row["selections"],
            )
        )
    return days


def market_totals(inventory, year, month):
    totals = Totals()
    for _, days in inventory.projections({"votes": vote_days}, year, month):
        for day in days.values():
            totals.add(day)
    return totals.markets


def horse_index(path):
    with pq.ParquetFile(path) as file:
        ids = file.read(columns=["horse_id"])["horse_id"].to_pylist()
    profiles = set(ids)
    duplicates = len(ids) - len(profiles)
    profiles.discard(None)
    profiles.discard("")
    return profiles, duplicates


def aggregate(inventory, year=None, month=None, *, group_by=0):
    readers = {
        "results": result_days,
        "odds": odds_days,
        "votes": vote_days,
        "horses": horse_index,
    }
    profiles, duplicate_horses = set(), 0
    groups = defaultdict(Totals)
    if not group_by:
        groups[""] = Totals()
    for dataset, projection in inventory.projections(readers, year, month):
        if dataset == "horses":
            profiles, duplicate_horses = projection
            continue
        for day, partial in projection.items():
            group = groups[day[:group_by]]
            group.add(partial)
            if group_by == 6 and dataset == "results":
                group.closed = partial.closed
                group.before = partial.before
    return dict(sorted(groups.items())), profiles, duplicate_horses


def coverage(expected, missing, limit):
    return Coverage(
        expected=len(expected),
        missing=len(missing),
        coverage_pct=round(100 * (1 - len(missing) / len(expected)), 2)
        if expected
        else None,
        missing_ids=sorted(missing)[:limit],
    )


def quality(inventory, year, month, limit):
    groups, registered, duplicate_horses = aggregate(inventory, year, month)
    totals = groups[""]
    # Do not flag today's cards or future races as failed results.
    today = datetime.now(JST).strftime("%Y%m%d")
    past = {rid for rid in totals.race_ids if rid[:8] < today and not is_synthetic(rid)}
    cancelled = (totals.cancelled | (past & CANCELLED)) - totals.results
    expected = (past | totals.results | totals.missing_results) - cancelled
    missing = expected - totals.results
    # A pending card/history can also have a recorded history request failure.
    failed = missing & totals.missing_results
    pending = missing - failed
    since = (date.fromisoformat(today) - timedelta(days=REPORT_DAYS)).strftime("%Y%m%d")
    vote_targets = {rid for rid in totals.results if since <= rid[:8] < today}
    return Quality(
        votes=coverage(vote_targets, vote_targets - totals.vote_ids, limit),
        results=coverage(expected, missing, limit),
        cancelled=RaceIds(count=len(cancelled), ids=sorted(cancelled)[:limit]),
        result_failures=RaceIds(count=len(failed), ids=sorted(failed)[:limit]),
        pending_results=RaceIds(count=len(pending), ids=sorted(pending)[:limit]),
        final_odds=coverage(totals.results, totals.results - totals.final_ids, limit),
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


def storage(inventory):
    report = Storage(
        datasets={name: Size() for name in ("results", "odds", "votes", "horses")}
    )
    for item in inventory.files():
        for group in (report, report.datasets[item.dataset]):
            group.files += 1
            group.bytes += item.size
            if group.updated_at is None or group.updated_at < item.updated:
                group.updated_at = item.updated
    return report
