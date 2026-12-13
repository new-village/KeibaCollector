import logging
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import keibascraper as ks
import pyarrow as pa
import pyarrow.parquet as pq

from .storage import SCHEMA, partition, publish, summary

logger = logging.getLogger(__name__)


def today() -> date:
    return datetime.now(ZoneInfo("Asia/Tokyo")).date()


def collect_month(
    client,
    root: Path,
    year: int,
    month: int,
    cutoff: date,
    refresh: bool,
    limit: int | None,
):
    path = partition(root, year, month)
    final_month = (year, month) < (cutoff.year, cutoff.month)
    previous = {}
    if path.exists():
        info = summary(path)
        if (
            not refresh
            and info["closed"]
            and not info["missing"]
            and not info["missing_odds"]
        ):
            logger.info("Already complete %s", path)
            return
        with pq.ParquetFile(path) as file:
            saved = file.read()
            previous = {
                rid: saved.slice(i, 1)
                for i, rid in enumerate(saved["race_id"].to_pylist())
            }

    ids = sorted(set(client.race_list(year, month)))
    if any(len(r) != 16 or not r.startswith(f"{year}{month:02}") for r in ids):
        raise ValueError(f"Invalid race list for {year}-{month:02}")
    ids = [r for r in ids if r[:8] < cutoff.strftime("%Y%m%d")]
    if previous.keys() - set(ids):
        raise ValueError(f"Calendar lost previously saved races: {path}")

    if limit and len(ids) > limit:
        ids = ids[:limit]
        final_month = False
        if previous.keys() - set(ids):
            raise ValueError("Limit would drop existing races")
    rows, missing, missing_odds = [], [], []
    logger.info("%04d-%02d candidates=%d", year, month, len(ids))
    for rid in ids:
        old = previous.get(rid)
        if not refresh and old is not None and old["odds"][0].is_valid:
            rows.append(old)
            continue
        try:
            if old is not None and not refresh:
                race = old.drop(["odds"]).to_pylist()[0]
                runners = race.pop("runners")
            else:
                race, runners = client.load("result", rid)
        except ks.DataNotFoundError:
            if rid in previous:
                raise
            logger.warning("Result unavailable %s", rid)
            missing.append(rid)
            continue
        if (
            race["race_id"] != rid
            or not runners
            or any(r["race_id"] != rid for r in runners)
        ):
            raise ValueError(f"Inconsistent result: {rid}")
        try:
            odds = client.load("odds", rid)
            if odds.keys() != ks.OddsData.__required_keys__ or any(
                quote["race_id"] != rid for quotes in odds.values() for quote in quotes
            ):
                raise ValueError(f"Inconsistent odds: {rid}")
        except ks.DataNotFoundError:
            if old is not None and old["odds"][0].is_valid:
                raise
            logger.warning("Odds unavailable %s", rid)
            missing_odds.append(rid)
            odds = None
        # Convert immediately so a month of trifectas never accumulates as Python objects.
        rows.append(
            pa.Table.from_pylist(
                [{**race, "runners": runners, "odds": odds}], schema=SCHEMA
            )
        )
        if len(rows) % 50 == 0:
            logger.info("Collected %d/%d", len(rows), len(ids))

    if not rows:
        if final_month or ids:
            raise ValueError(f"No results for {year}-{month:02}")
        return
    info = {
        "year": year,
        "month": month,
        "closed": final_month,
        "missing": missing,
        "missing_odds": missing_odds,
        "before": cutoff.isoformat(),
        "runners": sum(len(r["runners"][0].values) for r in rows),
    }
    publish(path, rows, info)
    logger.info(
        "Saved %s races=%d runners=%d missing=%d missing_odds=%d",
        path,
        len(rows),
        info["runners"],
        len(missing),
        len(missing_odds),
    )


def collect(
    root: Path,
    years: list[int],
    months: list[int] | None,
    refresh: bool,
    limit: int | None = None,
):
    if limit is not None and (
        limit < 1 or len(years) != 1 or not months or len(months) != 1
    ):
        raise ValueError("--limit requires one year, one month and a positive count")
    cutoff = today()
    if any(not 1000 <= y <= cutoff.year for y in years):
        raise ValueError("Specify a four-digit year up to the current year (JST)")
    with ks.Client() as client:
        for year in sorted(set(years)):
            for month in sorted(set(months or range(1, 13))):
                if (year, month) <= (cutoff.year, cutoff.month):
                    collect_month(client, root, year, month, cutoff, refresh, limit)
