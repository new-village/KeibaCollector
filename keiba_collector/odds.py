"""Store a whole OddsData response under its race ID and representative minute."""

import logging
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import keibascraper as ks
import pyarrow as pa
import pyarrow.parquet as pq

from .ids import JRA
from .storage import MARKETS, SCHEMA, write_table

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


def history_path(root: Path, rid: str) -> Path:
    return (
        root
        / "odds"
        / f"year={rid[:4]}"
        / f"month={rid[4:6]}"
        / f"day={rid[6:8]}"
        / "odds.parquet"
    )


def fetch_odds(client, rid):
    """Return a single-row Arrow table, or None before the first usable quote."""
    if not JRA.fullmatch(rid):
        raise ValueError(f"Expected a JRA race ID: {rid}")
    data = client.load("odds", rid)
    if (
        data.keys() != ks.OddsData.__required_keys__
        or data["race_id"] != rid
        or any(q["race_id"] != rid for market in MARKETS for q in data[market])
    ):
        raise ValueError(f"Inconsistent odds: {rid}")
    stamp = data["source_time"]
    if stamp is None or not any(data[m] for m in MARKETS):
        logger.warning("No timestamped odds for %s", rid)
        return None
    # KeibaScraper normalizes advance odds to midnight and final odds to post time.
    # Preserve the per-quote times, even when they differ from the snapshot key.
    row = {
        **data,
        "source_time": stamp.strftime("%H%M"),
        "collected_at": datetime.now(JST),
    }
    return pa.Table.from_pylist([row], schema=HISTORY)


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
        days[history_path(root, rid)][rid, stamp] = row
    for path, updates in days.items():
        rows = read_history(path)
        for key, row in updates.items():
            if prefer_newer and key in rows:
                previous = rows[key]["collected_at"][0].as_py()
                if previous and previous >= row["collected_at"][0].as_py():
                    continue
            rows[key] = row
        write_table(path, pa.concat_tables([rows[key] for key in sorted(rows)]))
        logger.info("Saved %s snapshots=%d updated=%d", path, len(rows), len(updates))


def ingest_odds(root, client, ids):
    snapshots = []
    for rid in dict.fromkeys(ids):
        row = fetch_odds(client, rid)
        if row is not None:
            snapshots.append(row)
    save_history(root, snapshots)
