"""Store a whole OddsData response under its race ID and collection minute."""

import logging
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import keibascraper as ks
import pyarrow as pa
import pyarrow.parquet as pq

from .ids import JRA
from .snapshots import batch_file
from .storage import MARKETS, SCHEMA, partition, write_table

logger = logging.getLogger(__name__)
JST = ZoneInfo("Asia/Tokyo")
HISTORY = pa.schema(
    [
        ("race_id", pa.string()),
        ("source_time", pa.string()),
        ("collected_at", pa.timestamp("us", tz="Asia/Tokyo")),
        *SCHEMA.field("odds").type,
    ]
)


class InvalidOdds(ValueError):
    """An inconsistent response must never be assigned to a different race."""


def history_path(root: Path, rid: str) -> Path:
    return (
        root
        / "odds"
        / f"year={rid[:4]}"
        / f"month={rid[4:6]}"
        / f"day={rid[6:8]}"
        / "odds.parquet"
    )


def now_jst():
    return datetime.now(JST)


def fetch_odds(client, rid, *, now=None):
    """Return a single-row Arrow table, or None before the first usable quote."""
    if not JRA.fullmatch(rid):
        raise ValueError(f"Expected a JRA race ID: {rid}")
    data = client.load("odds", rid)
    collected = (now or now_jst)().astimezone(JST)
    if (
        data.keys() != ks.OddsData.__required_keys__
        or data["race_id"] != rid
        or any(q["race_id"] != rid for market in MARKETS for q in data[market])
    ):
        raise InvalidOdds(f"Inconsistent odds: {rid}")
    stamp = data["source_time"]
    if stamp is None or not any(data[m] for m in MARKETS):
        logger.warning("No timestamped odds for %s", rid)
        return None
    # KeibaScraper normalizes advance odds to midnight and final odds to post time.
    # Keep the representative stamp until final validation and logging are complete.
    row = {
        **data,
        "source_time": stamp.strftime("%H%M"),
        "collected_at": collected,
    }
    return pa.Table.from_pylist([row], schema=HISTORY)


def daily_time(row, *, final=False):
    return (
        "9999"
        if final
        else row["collected_at"][0].as_py().astimezone(JST).strftime("%H%M")
    )


def market_times(row):
    """Distinct actual publication times per offered market, not the outer key."""
    return {
        market: values.values.field("source_time").unique().to_pylist()
        for market in MARKETS
        if (values := row[market][0]).is_valid and len(values)
    }


def confirmed(row, post):
    """An empty (unsold) market is fine. A stale or untimed one is not final."""
    stamp = row["source_time"][0].as_py()
    if stamp == "0000" or (post and stamp != post.strftime("%H%M")):
        return False
    times = market_times(row)
    return bool(times) and all(
        len(values) == 1
        and values[0] is not None
        and values[0].strftime("%H%M") == stamp
        for values in times.values()
    )


def daily_quote(row, *, final=False):
    """Change only the outer key. Per-ticket JRA times stay intact."""
    stamp = daily_time(row, final=final)
    return row.set_column(
        HISTORY.get_field_index("source_time"),
        HISTORY.field("source_time"),
        pa.array([stamp]),
    )


def read_history(path):
    if not path.exists():
        return {}
    with pq.ParquetFile(path) as file:
        if not file.schema_arrow.equals(HISTORY):
            raise ValueError(f"Unexpected schema: {path}")
        table = file.read(use_threads=False)
    keys = list(
        zip(table["race_id"].to_pylist(), table["source_time"].to_pylist(), strict=True)
    )
    if len(keys) != len(set(keys)):
        raise ValueError(f"Duplicate odds key: {path}")
    return {key: table.slice(i, 1) for i, key in enumerate(keys)}


def save_history(root, observations, *, prefer_newer=False):
    """Replace matching minutes and preserve every other race and minute."""
    days = defaultdict(dict)
    for row in observations:
        rid = row["race_id"][0].as_py()
        stamp = row["source_time"][0].as_py()
        updates = days[history_path(root, rid)]
        previous = updates.get((rid, stamp))
        if (
            previous is None
            or row["collected_at"][0].as_py() >= previous["collected_at"][0].as_py()
        ):
            updates[rid, stamp] = row
    for path, updates in days.items():
        with batch_file(root, path) as target:
            rows = read_history(target)
            for key, row in updates.items():
                if prefer_newer and key in rows:
                    previous = rows[key]["collected_at"][0].as_py()
                    if previous and previous >= row["collected_at"][0].as_py():
                        continue
                rows[key] = row
            write_table(target, pa.concat_tables([rows[key] for key in sorted(rows)]))
        logger.info("Saved %s snapshots=%d updated=%d", path, len(rows), len(updates))


def is_final(root, rid, row):
    """Use the stored post when known. On race day require that it has passed."""
    collected = row["collected_at"][0].as_py()
    day = collected.strftime("%Y%m%d")
    if rid[:8] > day:
        return False
    path = partition(root, int(rid[:4]), int(rid[4:6]))
    post = None
    if path.exists():
        with pq.ParquetFile(path) as file:
            cards = file.read(columns=["race_id", "race_time"]).to_pylist()
        post = next((r["race_time"] for r in cards if r["race_id"] == rid), None)
    if rid[:8] == day and (not post or collected.time() < post):
        return False
    return confirmed(row, post)


def ingest_odds(root, client, ids):
    snapshots = []
    for rid in dict.fromkeys(ids):
        row = fetch_odds(client, rid)
        if row is not None:
            if row["source_time"][0].as_py() != "0000":
                final = is_final(root, rid, row)
                if not final and rid[:8] != row["collected_at"][0].as_py().strftime(
                    "%Y%m%d"
                ):
                    logger.warning("Skipping unconfirmed off-day quote for %s", rid)
                    continue
                row = daily_quote(row, final=final)
            snapshots.append(row)
    save_history(root, snapshots)
