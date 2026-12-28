import logging
from collections import defaultdict
from datetime import date, datetime, timedelta
from itertools import batched
from pathlib import Path
from zoneinfo import ZoneInfo

import keibascraper as ks
import pyarrow as pa
import pyarrow.parquet as pq

from . import feed
from .ids import CANCELLED, JRA, is_synthetic
from .merge import apply_race, with_column
from .odds import JST, confirmed, daily_quote, fetch_odds, ingest_odds, save_history
from .snapshots import batch_bucket, batch_file
from .storage import MARKETS, partition, publish, read_rows, replace_horses, summary
from .votes import collect_votes

logger = logging.getLogger(__name__)


class CollectionFailures:
    """Keep strings only, so exceptions don't retain entire batches via tracebacks."""

    def __init__(self):
        self.items = []

    def record(self, api, target, exc):
        self.items.append((api, target, type(exc).__name__, str(exc)))

    def report(self, job):
        if not self.items:
            return
        logger.error(
            "%s failures=%d",
            job,
            len(self.items),
            extra={"fields": {"job": job, "failed_items": len(self.items)}},
        )
        for api, target, kind, reason in self.items:
            logger.error(
                "%s api=%s target=%s %s: %s",
                job,
                api,
                target,
                kind,
                reason,
                extra={"fields": {"api": api, "target": target, "error_type": kind}},
            )


def today() -> date:
    return datetime.now(ZoneInfo("Asia/Tokyo")).date()


def save_month(path, rows, info, pending):
    ordered = [rows[rid] for rid in sorted(rows)]
    info["pending_results"] = sorted(pending)
    info["synthetic_races"] = sum(is_synthetic(rid) for rid in rows)
    info["runners"] = sum(len(r["runners"][0].values) for r in ordered)
    info["missing_odds"] = [
        rid
        for rid in sorted(rows)
        if not is_synthetic(rid)
        and rid not in pending
        and not rows[rid]["odds"][0].is_valid
    ]
    # Both counts are derived from the physical row count on read.
    info.pop("jra_races", None)
    info.pop("races", None)
    publish(path, ordered, info)
    logger.info(
        "Prepared %s races=%d runners=%d pending=%d missing=%d missing_odds=%d",
        path,
        len(rows),
        info["runners"],
        len(pending),
        len(info["missing"]),
        len(info["missing_odds"]),
    )


def store_entities(
    root,
    client,
    source,
    entity_ids,
    *,
    skip_unpublished=False,
    protect_results=False,
    failures: CollectionFailures | None = None,
    send=None,
):
    """Fetch keyed race cards or horse starts and group updates by month."""
    cards = []
    months = defaultdict(list)
    profiles = []
    horse_ids = set()
    for entity_id in dict.fromkeys(entity_ids):
        if source != "horse" and not JRA.fullmatch(entity_id):
            raise ValueError(f"Expected a JRA race ID: {entity_id}")
        try:
            data = client.load(source, entity_id)
        except ks.KeibaScraperError as exc:
            if (
                source == "entry"
                and skip_unpublished
                and isinstance(exc, ks.DataNotFoundError)
            ):
                logger.info("Entry not published yet: %s", entity_id)
            elif failures is not None:
                failures.record(source, entity_id, exc)
            elif skip_unpublished and isinstance(exc, ks.DataNotFoundError):
                logger.warning("Unavailable %s %s", source, entity_id)
            else:
                raise
            continue
        if source == "horse":
            profile, starts = data
            if not entity_id or profile["horse_id"] != entity_id:
                raise ValueError(f"Inconsistent horse: {entity_id}")
            profiles.append(profile)
            for race, runner in starts:
                if runner["horse_id"] != entity_id:
                    raise ValueError(f"Inconsistent horse history: {entity_id}")
                if not race["race_id"]:
                    logger.warning(
                        "Skipping history without race_id: horse=%s date=%s place=%s race=%s",
                        entity_id,
                        race.get("race_date"),
                        race.get("place"),
                        race.get("race_name"),
                    )
                    continue
                if not (
                    JRA.fullmatch(race["race_id"]) or is_synthetic(race["race_id"])
                ):
                    raise ValueError(f"Invalid history ID: {race['race_id']}")
                months[race["race_id"][:6]].append((source, race, [runner]))
        else:
            race, runners = data
            if race["race_id"] != entity_id:
                raise ValueError(f"Inconsistent {source}: {entity_id}")
            months[entity_id[:6]].append((source, race, runners))
            if source == "entry" and send:
                cards.append(
                    (feed.event(entity_id, "card", datetime.now(JST)), (race, runners))
                )
            horse_ids.update(r["horse_id"] for r in runners if r.get("horse_id"))

    merged = save_races(
        root, months, protect_results=source == "horse" or protect_results
    )
    for info, card in cards:
        if info["race_id"] in merged:
            send({**info, **merged[info["race_id"]]}, card, saved=True)
    if profiles:
        replace_horses(root, profiles)
    return horse_ids


def with_odds(row, snapshot):
    # Reuse the same Arrow buffers for the monthly results and the history.
    markets = pa.StructArray.from_arrays(
        [snapshot[m].chunk(0) for m in MARKETS], names=MARKETS
    )
    return with_column(row, "odds", pa.chunked_array([markets]))


def save_races(root, months, *, protect_results=False, post_odds=None):
    """Apply already fetched records without a second request to JRA."""
    merged = {}
    for ym, records in months.items():
        year, month = int(ym[:4]), int(ym[4:])
        with batch_file(root, partition(root, year, month)) as path:
            _save_partition(
                path, year, month, records, protect_results, post_odds, merged
            )
    return merged


def _save_partition(path, year, month, records, protect_results, post_odds, merged):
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
    pending = set(info.get("pending_results", []))
    if path.exists():
        if protect_results:
            # Read only the key column before loading a month of nested odds.
            with pq.ParquetFile(path) as file:
                complete = {
                    rid
                    for rid in file.read(columns=["race_id"])["race_id"].to_pylist()
                    if not is_synthetic(rid)
                } - pending
            records = [
                (source, race, runners)
                for source, race, runners in records
                if race["race_id"] not in complete
            ]
            if not records:
                return
        rows = read_rows(path)
    for source, race, runners in records:
        rid = race["race_id"]
        if rid not in rows and not is_synthetic(rid):
            info["closed"] = False
        apply_race(rows, source, race, runners)
        if source in ("entry", "result"):
            after = rows[rid]["runners"][0].values
            merged[rid] = {
                "merged_runners": len(after),
                "merged_unnumbered": after.field("horse_number").null_count,
            }
            if race.get("head_count") is not None and len(after) != race["head_count"]:
                logger.warning(
                    "Merged card head_count race=%s expected=%d rows=%d",
                    rid,
                    race["head_count"],
                    len(after),
                )
        if source == "result":
            # Only the post-time key represents final prices in KeibaScraper.
            # Keep other quotes in the daily file so the monthly job can retry.
            if post_odds and rid in post_odds:
                snapshot = post_odds[rid]
                post = race.get("race_time")
                if post and confirmed(snapshot, post):
                    rows[rid] = with_odds(rows[rid], snapshot)
                else:
                    logger.warning("No confirmed post-time odds for %s", rid)
            pending.discard(rid)
            if rid in info["missing"]:
                info["missing"].remove(rid)
        elif not is_synthetic(rid):
            # The replacement is no longer a complete result.
            pending.add(rid)
    save_month(path, rows, info, pending)


def fetch_horses(root, client, ids, *, failures=None):
    logger.info("Collecting %d distinct horses", len(ids))
    for group in batched(sorted(ids), 500):
        store_entities(
            root, client, "horse", group, skip_unpublished=True, failures=failures
        )


def collect_month(
    client,
    root: Path,
    year: int,
    month: int,
    cutoff: date,
    failures: CollectionFailures,
):
    with batch_file(root, partition(root, year, month)) as path:
        return _collect_month(client, root, path, year, month, cutoff, failures)


def _collect_month(client, root, path, year, month, cutoff, failures):
    final_month = (year, month) < (cutoff.year, cutoff.month)
    rows = {}
    pending = set()
    if path.exists():
        info = summary(path)
        pending = set(info.get("pending_results", []))
        if (
            info["closed"]
            and not (pending - CANCELLED)
            and not info["missing"]
            and not info["missing_odds"]
        ):
            logger.info("Already complete %s", path)
            with pq.ParquetFile(path) as file:
                # A historical start alone must not expand the requested JRA cohort.
                table = file.read(columns=["race_id", "runners.list.element.horse_id"])
                runners = table.filter(
                    [
                        not is_synthetic(r) and r not in pending
                        for r in table["race_id"].to_pylist()
                    ]
                )["runners"]
                return {
                    hid
                    for chunk in runners.chunks
                    for hid in chunk.values.field("horse_id").to_pylist()
                    if hid
                }
        rows = read_rows(path)

    try:
        ids = sorted(set(client.race_list(year, month)))
    except ks.KeibaScraperError as exc:
        failures.record("race_list", f"{year}-{month:02}", exc)
        return set()
    if any(not JRA.fullmatch(r) or not r.startswith(f"{year}{month:02}") for r in ids):
        raise ValueError(f"Invalid race list for {year}-{month:02}")
    before = cutoff.strftime("%Y%m%d")
    ids = [r for r in ids if r[:8] < before]
    # Live may already have published today's results in this same month.
    completed = {
        rid
        for rid in rows.keys() - pending
        if rid[:8] < before and not is_synthetic(rid)
    }
    if completed - set(ids):
        raise ValueError(f"Calendar lost previously saved races: {path}")

    cancelled = (set(ids) & CANCELLED) - completed
    if cancelled:
        logger.info("Skipping confirmed cancellations: %s", sorted(cancelled))
        ids = [rid for rid in ids if rid not in cancelled]

    observations = []
    missing = []
    logger.info("%04d-%02d candidates=%d", year, month, len(ids))
    for index, rid in enumerate(ids, 1):
        has_result = rid in rows and rid not in pending
        if not has_result:
            try:
                race, runners = client.load("result", rid)
            except ks.KeibaScraperError as exc:
                failures.record("result", rid, exc)
                missing.append(rid)
                continue
            if race["race_id"] != rid:
                raise ValueError(f"Inconsistent result: {rid}")
            apply_race(rows, "result", race, runners)
            pending.discard(rid)
        if rows[rid]["odds"][0].is_valid:
            continue
        try:
            snapshot = fetch_odds(client, rid)
        except ks.KeibaScraperError as exc:
            failures.record("odds", rid, exc)
            continue
        if snapshot is None:
            failures.record(
                "odds", rid, ks.DataNotFoundError("odds", rid, "No timestamped odds")
            )
            continue
        post = rows[rid]["race_time"][0].as_py()
        if not confirmed(snapshot, post):
            failures.record(
                "odds",
                rid,
                ks.DataNotFoundError("odds", rid, "No confirmed post-time odds"),
            )
            continue
        observations.append(daily_quote(snapshot, final=True))
        rows[rid] = with_odds(rows[rid], snapshot)
        if index % 50 == 0:
            logger.info("Collected %d/%d", index, len(ids))

    if not ids and final_month and not cancelled:
        raise ValueError(f"No results for {year}-{month:02}")
    if len(missing) == len(ids):
        # No successful results to publish. Leave any existing file intact.
        return set()
    info = {
        "year": year,
        "month": month,
        "closed": final_month,
        "missing": missing,
        "cancelled": sorted(cancelled),
        "before": cutoff.isoformat(),
    }
    save_history(root, observations)
    save_month(path, rows, info, pending)
    return {
        hid
        for rid in set(ids) - set(missing)
        for hid in rows[rid]["runners"][0].values.field("horse_id").to_pylist()
        if hid
    }


def history(
    root: Path,
    year: int,
    month: int | None = None,
    *,
    quick_load: bool = False,
    votes_only: bool = False,
):
    cutoff = today()
    if (year, month or 1) > (cutoff.year, cutoff.month):
        raise ValueError("Specify a past or current period (JST)")
    months = (
        [month]
        if month is not None
        else range(1, 1 + (cutoff.month if year == cutoff.year else 12))
    )
    failures = CollectionFailures()
    try:
        with ks.Client() as client:
            horse_ids = set()
            for target in months:
                if not votes_only:
                    horse_ids.update(
                        collect_month(client, root, year, target, cutoff, failures)
                    )
                collect_votes(client, root, year, target, cutoff, failures)
            if votes_only:
                return
            if quick_load:
                total = len(horse_ids)
                # Runner IDs alone do not mean the horse request ever succeeded.
                path = root / "horses/data.parquet"
                if horse_ids and path.is_file():
                    with pq.ParquetFile(path) as file:
                        horse_ids.difference_update(
                            file.read(columns=["horse_id"])["horse_id"].to_pylist()
                        )
                logger.info(
                    "Quick load: horses=%d skipped=%d to_fetch=%d",
                    total,
                    total - len(horse_ids),
                    len(horse_ids),
                )
            fetch_horses(root, client, horse_ids, failures=failures)
    finally:
        failures.report("history")


def collect_advance_odds(root, client, ids, failures: CollectionFailures, send):
    """Publish tomorrow's available prices before the longer horse phase."""
    snapshots = []
    failed = 0
    for rid in ids:
        try:
            row = fetch_odds(client, rid)
        except ks.KeibaScraperError as exc:
            failures.record("odds", rid, exc)
            failed += 1
            continue
        if row is None:
            continue
        if row["source_time"][0].as_py() != "0000":
            logger.warning("Skipping non-advance quote: %s", rid)
            continue
        snapshots.append(row)
    save_history(root, snapshots)
    for row in snapshots:
        send(
            feed.event(
                row["race_id"][0].as_py(),
                "advance",
                row["collected_at"][0].as_py(),
                stored_key="0000",
            ),
            row,
            saved=True,
        )
    logger.info(
        "Advance odds: scheduled=%d saved=%d failed=%d",
        len(ids),
        len(snapshots),
        failed,
    )


def upcoming_ids(client, start, failures):
    """Discover the published calendar once, including the last day across months."""
    ids = set()
    for offset in range(8):
        day = start + timedelta(days=offset)
        try:
            races = client.race_list(day.year, day.month, day.day)
        except ks.KeibaScraperError as exc:
            failures.record("race_list", day.isoformat(), exc)
            continue
        for rid in races:
            if not JRA.fullmatch(rid) or not rid.startswith(day.strftime("%Y%m%d")):
                raise ValueError(f"Invalid race list for {day}")
            ids.add(rid)
    return sorted(ids)


def entries(root: Path):
    """Refresh only the published race cards. Do not replace settled races."""
    failures = CollectionFailures()
    try:
        with ks.Client() as client:
            ids = upcoming_ids(client, today(), failures)
            store_entities(
                root,
                client,
                "entry",
                ids,
                failures=failures,
                protect_results=True,
                skip_unpublished=True,
            )
    finally:
        failures.report("entries")


def weekly(root: Path):
    start = today()
    failures = CollectionFailures()
    try:
        with ks.Client() as client, feed.recording(root, batch_bucket(root)) as send:
            ids = upcoming_ids(client, start, failures)
            tomorrow = (start + timedelta(days=1)).strftime("%Y%m%d")
            horse_ids = store_entities(
                root,
                client,
                "entry",
                ids,
                failures=failures,
                protect_results=True,
                send=send,
            )
            collect_advance_odds(
                root,
                client,
                [rid for rid in ids if rid.startswith(tomorrow)],
                failures,
                send,
            )
            fetch_horses(root, client, horse_ids, failures=failures)
    finally:
        failures.report("weekly")


def entry(root: Path, race_id: str):
    with ks.Client() as client, feed.recording(root, batch_bucket(root)) as send:
        store_entities(root, client, "entry", [race_id], send=send)


def odds(root: Path, race_id: str):
    with ks.Client() as client:
        ingest_odds(root, client, [race_id])
