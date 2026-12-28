"""Final ticket counts. One row per race and offered market, one file per day."""

import logging
from datetime import date, timedelta
from itertools import groupby

import keibascraper as ks
import pyarrow as pa
import pyarrow.parquet as pq

from .ids import CANCELLED, JRA
from .snapshots import batch_file, batch_reader
from .storage import MARKETS, arrow_type, collection_metadata, partition, write_table

logger = logging.getLogger(__name__)
REPORT_DAYS = 60
VOTES = pa.schema(
    [
        ("race_id", pa.string()),
        ("bet_type", pa.string()),
        ("total_votes", pa.int64()),
        ("refunded_votes", pa.int64()),
        ("selections", pa.int64()),
        ("tickets", pa.list_(arrow_type(ks.Vote))),
    ]
)


def vote_path(root, rid):
    return (
        root
        / "votes"
        / f"year={rid[:4]}"
        / f"month={rid[4:6]}"
        / f"day={rid[6:8]}"
        / "votes.parquet"
    )


def market_rows(rid, data):
    if data.keys() != ks.VotesData.__required_keys__ or data["race_id"] != rid:
        raise ks.ParseError(f"Inconsistent votes: {rid}")
    rows = []
    for market in MARKETS:
        tickets = data[market]
        if not tickets:
            if market == "bracket" and len(data["win"]) <= 8:
                continue
            raise ks.ParseError(f"Missing votes: {rid} {market}")
        total = tickets[0]["total_votes"]
        valid = refunded = 0
        seen = set()
        for ticket in tickets:
            key = tuple(ticket["numbers"])
            value = ticket["votes"]
            if (
                key in seen
                or not key
                or ticket["race_id"] != rid
                or ticket["total_votes"] != total
                or (value is not None and value < 0)
                or ticket["amount_yen"] != (None if value is None else value * 100)
            ):
                raise ks.ParseError(f"Inconsistent ticket: {rid} {market} {key}")
            seen.add(key)
            if ticket["refunded"]:
                refunded += value or 0
            else:
                valid += value or 0
        if valid != total:
            raise ks.ParseError(f"Inconsistent total: {rid} {market}")
        rows.append(
            {
                "race_id": rid,
                "bet_type": market,
                "total_votes": total,
                "refunded_votes": refunded,
                "selections": len(tickets),
                "tickets": tickets,
            }
        )
    return pa.Table.from_pylist(rows, schema=VOTES)


def read_votes(path):
    with pq.ParquetFile(path) as f:
        if not f.schema_arrow.equals(VOTES):
            raise ValueError("Unexpected votes schema")
        table = f.read(use_threads=False)
    keys = list(
        zip(table["race_id"].to_pylist(), table["bet_type"].to_pylist(), strict=True)
    )
    if len(set(keys)) != len(keys):
        raise ValueError("Duplicate vote market")
    return table


def collect_votes(client, root, year, month, cutoff, failures):
    """Use saved results even for a closed month. Exclude synthetic starts and today."""
    first = cutoff - timedelta(days=REPORT_DAYS)
    if not (first.year, first.month) <= (year, month) <= (cutoff.year, cutoff.month):
        return
    with batch_reader(root, partition(root, year, month)) as source:
        if source is None:
            logger.info("No saved results for votes %04d-%02d", year, month)
            return
        with pq.ParquetFile(source) as f:
            pending = set(collection_metadata(f).get("pending_results", []))
            ids = f.read(columns=["race_id"])["race_id"].to_pylist()
    ids = sorted(
        r
        for r in ids
        if JRA.fullmatch(r)
        and r not in pending
        and r not in CANCELLED
        and first <= date.fromisoformat(r[:8]) < cutoff
    )
    for day, group in groupby(ids, key=lambda r: r[:8]):
        with batch_file(root, vote_path(root, day)) as path:
            current = (
                read_votes(path)
                if path.exists()
                else pa.Table.from_batches([], schema=VOTES)
            )
            existing = set(current["race_id"].to_pylist())
            missing = sorted(set(group) - existing)
            updates = []
            for rid in missing:
                try:
                    updates.append(market_rows(rid, client.load("votes", rid)))
                except ks.KeibaScraperError as exc:
                    failures.record("votes", rid, exc)
            if updates:
                write_table(
                    path, pa.concat_tables([current, *updates]).combine_chunks()
                )
        logger.info(
            "Votes day=%s existing=%d added=%d failed=%d",
            day,
            len(existing),
            len(updates),
            len(missing) - len(updates),
        )
