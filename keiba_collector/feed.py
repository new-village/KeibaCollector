"""Small immutable receipts for live inputs. Never part of the Parquet commit."""

import json
import logging
import re
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from queue import SimpleQueue
from tempfile import NamedTemporaryFile
from threading import Thread
from uuid import uuid4

import pyarrow as pa
from google.api_core.exceptions import PreconditionFailed
from google.cloud.storage.retry import DEFAULT_RETRY

from . import delivery
from .ids import JRA
from .odds import JST, market_times
from .storage import MARKETS, SCHEMA

logger = logging.getLogger(__name__)
EVENTS = "live/events/v1"
ROWS = "live/rows/v1"
UPDATES = "live/updates/v1"
CALENDAR = "live/calendar/v1"
RETRY = DEFAULT_RETRY.with_timeout(3)


def encode(table):
    """An independent, typed record per successful fetch, never a Python pickle."""
    buf = pa.BufferOutputStream()
    options = pa.ipc.IpcWriteOptions(compression="zstd", use_threads=False)
    with pa.ipc.new_file(buf, table.schema, options=options) as stream:
        stream.write_table(table)
    return buf.getvalue().to_pybytes()


def card_table(race, runners):
    return pa.Table.from_pylist([{**race, "runners": runners}], schema=SCHEMA)


def event(rid, kind, at, *, post=None, due=None, status="ok", **extra):
    return dict(
        version=1,
        event_id=uuid4().hex,
        race_id=rid,
        kind=kind,
        status=status,
        post=post.isoformat() if post else None,
        due_at=due.isoformat() if due else None,
        observed_at=at.isoformat(),
        **extra,
    )


def quality(table, final_post=None):
    """Only report facts. A model decides which markets it needs and how old is OK."""
    flags = []
    if "runners" in table.schema.names:
        runners = table["runners"][0].as_py()
        expected = table["head_count"][0].as_py()
        if expected is not None and expected != len(runners):
            flags.append("head_count")
        if any(h["horse_number"] is None for h in runners):
            flags.append("unnumbered")
        return {"head_count": expected, "runners": len(runners), "flags": flags}
    # Settlement stamps refer to post time even when collected later.
    at = final_post or table["collected_at"][0].as_py()
    times = market_times(table)
    minutes = {}
    for market, stamps in times.items():
        if len(stamps) != 1 or not stamps[0]:
            flags.append("unknown_time:" + market)
            continue
        stamp = stamps[0]
        minutes[market] = stamp.strftime("%H:%M")
        if stamp.hour == stamp.minute == 0:
            continue  # Advance odds use midnight as a sentinel.
        age = (at.hour - stamp.hour) * 60 + at.minute - stamp.minute
        if age > 5:
            flags.append("stale:" + market)
        if age < 0:
            flags.append("future:" + market)
    if len(set(minutes.values())) > 1:
        flags.append("mixed_times")
    return {
        "market_times": minutes,
        "empty_markets": [m for m in MARKETS if m not in times],
        "flags": flags,
    }


def create(root, bucket, key, raw, mime):
    """A retry cannot replace an already visible version or move its timestamp."""
    if bucket is not None:
        blob = bucket.blob(key)
        try:
            blob.upload_from_string(
                raw, content_type=mime, if_generation_match=0, timeout=3, retry=RETRY
            )
        except PreconditionFailed:
            if (
                key.endswith(".arrow")
                and blob.download_as_bytes(timeout=3, retry=None) != raw
            ):
                raise
        return
    path = root / key
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent) as tmp:
        tmp.write(raw)
        tmp.flush()
        try:
            path.hardlink_to(tmp.name)
        except FileExistsError:
            if key.endswith(".arrow") and path.read_bytes() != raw:
                raise


def publish_calendar(root, bucket, started, ids):
    """Record a successful schedule lookup, including an explicitly empty day."""
    stamp = started.astimezone(JST)
    key = f"{CALENDAR}/{stamp:%Y%m%d}/{stamp:%H%M%S%f}.json"
    data = {
        "version": 1,
        "day": stamp.date().isoformat(),
        "started_at": stamp.isoformat(),
        "race_ids": sorted(ids),
    }
    create(root, bucket, key, json.dumps(data).encode(), "application/json")


def publish(root, bucket, info, row, saved_at):
    rid = info["race_id"]
    if not JRA.fullmatch(rid) or not re.fullmatch("[0-9a-f]{32}", info["event_id"]):
        raise ValueError("Invalid receipt key")
    name = f"{rid[:8]}/{rid}/{info['event_id']}"
    data = {**info, "saved_at": saved_at, "snapshot": None}
    data.pop("notify_when", None)
    if row is not None:
        if isinstance(row, tuple):
            row = card_table(*row)
        if isinstance(row, bytes):
            raw = row
            row = pa.ipc.open_file(pa.BufferReader(raw)).read_all()
        else:
            raw = encode(row)
        if row.num_rows != 1 or row["race_id"][0].as_py() != rid:
            raise ValueError("Wrong race in receipt")
        data["snapshot"] = f"{ROWS}/{name}.arrow"
        data["collected_at"] = info["observed_at"]
        post = info.get("final_post") if info["kind"] == "post_odds" else None
        data.update(quality(row, datetime.fromisoformat(post) if post else None))
        if "merged_runners" in data and data["merged_runners"] != data["runners"]:
            data["flags"].append("extra_merged_runners")
        create(root, bucket, data["snapshot"], raw, "application/octet-stream")
    # A subscriber may only see an event after its immutable input is readable.
    data["available_at"] = datetime.now(JST).isoformat()
    create(
        root,
        bucket,
        f"{EVENTS}/{name}.json",
        json.dumps(data).encode(),
        "application/json",
    )
    return data.get("flags", ())


def publish_update(root, bucket, pending, info):
    """One create-only completion record per race, post time and scheduled minute."""
    required = info.get("notify_when")
    if not required or info["status"] != "ok":
        return
    rid, post, due = info["race_id"], info["post"], info["due_at"]
    # Do not complete a partial update with events from another run.
    key = (rid, post, due, info["revision"])
    ids = pending.setdefault(key, {})
    ids[info["kind"]] = info["event_id"]
    if set(ids) != set(required):
        return
    pending.pop(key)
    when = datetime.fromisoformat(due)
    scheduled = datetime.fromisoformat(post)
    path = f"{UPDATES}/{rid[:8]}/{rid}/{scheduled:%H%M}-{when:%Y%m%d%H%M}.json"
    notice = {
        "version": 1,
        "race_id": rid,
        "post": post,
        "due_at": due,
        "events": ids,
        "available_at": datetime.now(JST).isoformat(),
    }
    create(root, bucket, path, json.dumps(notice).encode(), "application/json")
    delivery.notify(bucket, path)


@contextmanager
def recording(root, bucket=None):
    """One bounded background queue. Never delay a new request for diagnostics."""
    queue = SimpleQueue()
    missed = 0
    stop_at = None

    def send(info, row=None, *, saved=False):
        nonlocal missed
        if queue.qsize() >= 128:
            missed += 1
            return
        queue.put((info, row, datetime.now(JST).isoformat() if saved else None))

    def drain():
        failed = 0
        pending = {}
        flags = Counter()
        while (item := queue.get()) is not None:
            if stop_at is not None and time.monotonic() >= stop_at:
                logger.warning("Live receipt drain stopped with work remaining")
                break
            try:
                flags.update(publish(root, bucket, *item))
                if item[2] is not None:
                    publish_update(root, bucket, pending, item[0])
            except Exception:
                failed += 1
                if failed == 1:
                    logger.warning(
                        "Live receipt unavailable race=%s event=%s",
                        item[0]["race_id"],
                        item[0]["event_id"],
                        exc_info=True,
                    )
        if failed or flags:
            logger.log(
                logging.WARNING if failed else logging.INFO,
                "Live receipt summary failed=%d flags=%s",
                failed,
                dict(flags),
                extra={
                    "fields": {"receipt_failures": failed, "quality_flags": dict(flags)}
                },
            )

    worker = Thread(target=drain, name="live-receipts", daemon=True)
    try:
        worker.start()
    except RuntimeError:
        logger.warning("Live receipt worker unavailable")
        yield lambda *args, **kwargs: None
        return
    try:
        yield send
    finally:
        # Don't wait for a long optional backlog at shutdown. The primary
        # writer has already finished and never has to join this queue.
        stop_at = time.monotonic() + 10
        queue.put(None)
        worker.join(timeout=15)
        if missed:
            logger.warning("Live receipt queue full skipped=%d", missed)
