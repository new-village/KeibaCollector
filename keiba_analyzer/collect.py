import logging
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import keibascraper as ks
import pyarrow as pa

from .merge import apply_race, with_column
from .odds import fetch_odds, ingest_odds, save_history
from .storage import MARKETS, partition, publish, read_rows, replace_horses, summary

logger = logging.getLogger(__name__)


def today() -> date:
    return datetime.now(ZoneInfo("Asia/Tokyo")).date()


def save_month(path, rows, info, pending):
    ordered = [rows[rid] for rid in sorted(rows)]
    info["pending_results"] = sorted(pending)
    info["runners"] = sum(len(r["runners"][0].values) for r in ordered)
    info["missing_odds"] = [
        rid
        for rid in sorted(rows)
        if rid not in pending and not rows[rid]["odds"][0].is_valid
    ]
    info.pop("races", None)
    publish(path, ordered, info)
    logger.info(
        "Saved %s races=%d runners=%d pending=%d missing=%d missing_odds=%d",
        path,
        len(rows),
        info["runners"],
        len(pending),
        len(info["missing"]),
        len(info["missing_odds"]),
    )


def ingest(root: Path, source: str, entity_ids: list[str]):
    """Fetch selected IDs and rewrite each affected month at most once."""
    if source == "odds":
        with ks.Client() as client:
            ingest_odds(root, client, entity_ids)
        return
    if source not in {"entry", "horse", "result"}:
        raise ValueError(source)
    months = defaultdict(list)
    profiles = []
    with ks.Client() as client:
        for entity_id in dict.fromkeys(entity_ids):
            if source == "horse":
                profile, history = client.load("horse", entity_id)
                if not entity_id or profile["horse_id"] != entity_id:
                    raise ValueError(f"Inconsistent horse: {entity_id}")
                profiles.append(profile)
                for race, runner in history:
                    if runner["horse_id"] != entity_id:
                        raise ValueError(f"Inconsistent horse history: {entity_id}")
                    if not race["race_id"]:
                        logger.warning(
                            "Skipping history without race_id: horse=%s date=%s",
                            entity_id,
                            race.get("race_date"),
                        )
                        continue
                    months[race["race_id"][:6]].append((race, [runner]))
            else:
                race, runners = client.load(source, entity_id)
                if race["race_id"] != entity_id:
                    raise ValueError(f"Inconsistent {source}: {entity_id}")
                months[entity_id[:6]].append((race, runners))

    for ym, records in months.items():
        year, month = int(ym[:4]), int(ym[4:])
        path = partition(root, year, month)
        info = {
            "year": year,
            "month": month,
            "closed": False,
            "missing": [],
            "before": None,
        }
        rows = {}
        if path.exists():
            info = summary(path)
            rows = read_rows(path)
        pending = set(info.get("pending_results", []))
        for race, runners in records:
            rid = race["race_id"]
            if rid not in rows:
                info["closed"] = False
            apply_race(rows, source, race, runners)
            if source == "result":
                pending.discard(rid)
                if rid in info["missing"]:
                    info["missing"].remove(rid)
            else:
                # The replacement is no longer a complete result.
                pending.add(rid)
        save_month(path, rows, info, pending)
    if profiles:
        replace_horses(root, profiles)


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
    rows = {}
    pending = set()
    if path.exists():
        info = summary(path)
        pending = set(info.get("pending_results", []))
        if (
            not refresh
            and info["closed"]
            and not pending
            and not info["missing"]
            and not info["missing_odds"]
        ):
            logger.info("Already complete %s", path)
            return
        rows = read_rows(path)

    ids = sorted(set(client.race_list(year, month)))
    if any(len(r) != 16 or not r.startswith(f"{year}{month:02}") for r in ids):
        raise ValueError(f"Invalid race list for {year}-{month:02}")
    ids = [r for r in ids if r[:8] < cutoff.strftime("%Y%m%d")]
    if rows.keys() - pending - set(ids):
        raise ValueError(f"Calendar lost previously saved races: {path}")

    if limit and len(ids) > limit:
        ids = ids[:limit]
        final_month = False
    observations = []
    missing = []
    logger.info("%04d-%02d candidates=%d", year, month, len(ids))
    for index, rid in enumerate(ids, 1):
        has_result = rid in rows and rid not in pending
        if refresh or not has_result:
            try:
                race, runners = client.load("result", rid)
            except ks.DataNotFoundError:
                if has_result:
                    raise
                logger.warning("Result unavailable %s", rid)
                missing.append(rid)
                continue
            if race["race_id"] != rid:
                raise ValueError(f"Inconsistent result: {rid}")
            apply_race(rows, "result", race, runners)
            pending.discard(rid)
        if not refresh and rows[rid]["odds"][0].is_valid:
            continue
        try:
            snapshot = fetch_odds(client, rid)
        except ks.DataNotFoundError:
            if rows[rid]["odds"][0].is_valid:
                raise
            logger.warning("Odds unavailable %s", rid)
            continue
        if snapshot is None:
            continue
        observations.append(snapshot)
        # Reuse the same Arrow buffers for the monthly results and the history.
        markets = pa.StructArray.from_arrays(
            [snapshot[m].chunk(0) for m in MARKETS], names=MARKETS
        )
        rows[rid] = with_column(rows[rid], "odds", pa.chunked_array([markets]))
        if index % 50 == 0:
            logger.info("Collected %d/%d", index, len(ids))

    if not set(ids) - set(missing):
        if final_month or ids:
            raise ValueError(f"No results for {year}-{month:02}")
        return
    info = {
        "year": year,
        "month": month,
        "closed": final_month,
        "missing": missing,
        "before": cutoff.isoformat(),
    }
    save_history(root, observations)
    save_month(path, rows, info, pending)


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
