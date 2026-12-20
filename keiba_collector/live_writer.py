"""Durable live observations and a single background Parquet writer."""

import logging
import os
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from itertools import groupby
from pathlib import Path
from queue import Empty, SimpleQueue
from tempfile import TemporaryDirectory
from uuid import uuid4

import pyarrow as pa
from google.api_core.exceptions import NotFound, PreconditionFailed
from google.cloud import storage
from google.cloud.storage.retry import DEFAULT_RETRY

from .ids import JRA
from .jobs import save_races
from .odds import HISTORY, JST, daily_quote, history_path, save_history
from .storage import SCHEMA, partition

logger = logging.getLogger(__name__)
PREFIX = "_live/pending/v1/"
FAST_RETRY = DEFAULT_RETRY.with_timeout(6)
WRITE_RETRY = DEFAULT_RETRY.with_timeout(30)


def encode(table):
    """An independent, typed record per successful fetch, never a Python pickle."""
    buf = pa.BufferOutputStream()
    options = pa.ipc.IpcWriteOptions(compression="zstd", use_threads=False)
    with pa.ipc.new_file(buf, table.schema, options=options) as stream:
        stream.write_table(table)
    return buf.getvalue().to_pybytes()


class Store:
    """Local files for development, immutable journal objects and CAS on Cloud Run."""

    def __init__(self, root: Path, bucket=None):
        self.root = root
        self.bucket = bucket

    def pending(self):
        if self.bucket is None:
            return sorted(p.name for p in (self.root / PREFIX).glob("*.arrow"))
        return sorted(
            blob.name[len(PREFIX) :]
            for blob in self.bucket.list_blobs(prefix=PREFIX, retry=WRITE_RETRY)
            if blob.name.endswith(".arrow")
        )

    def put(self, name, data):
        if self.bucket is not None:
            blob = self.bucket.blob(PREFIX + name)
            before = time.time()
            try:
                blob.upload_from_string(
                    data,
                    content_type="application/octet-stream",
                    if_generation_match=0,
                    timeout=5,
                    retry=FAST_RETRY,
                )
            except PreconditionFailed:
                # A successful upload can lose its response before a retry.
                if blob.download_as_bytes(timeout=5, retry=FAST_RETRY) != data:
                    raise
            else:
                # The server created this unique object during our request.
                # Allow the whole round trip, plus 2 s for timing uncertainty.
                after = time.time()
                created = blob.time_created
                if created is not None:
                    stamp = created.timestamp()
                    if stamp < before - 2 or stamp > after + 2:
                        logger.warning(
                            "Live clock skew: gcs=%s local_start=%s local_end=%s",
                            created.astimezone(JST),
                            datetime.fromtimestamp(before, JST),
                            datetime.fromtimestamp(after, JST),
                        )
            return
        path = self.root / PREFIX / name
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with tmp.open("xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)

    def read(self, name):
        if self.bucket is None:
            return (self.root / PREFIX / name).read_bytes()
        return self.bucket.blob(PREFIX + name).download_as_bytes(
            timeout=15, retry=WRITE_RETRY
        )

    def acknowledge(self, name):
        if self.bucket is None:
            (self.root / PREFIX / name).unlink(missing_ok=True)
        else:
            try:
                self.bucket.blob(PREFIX + name).delete(timeout=15, retry=WRITE_RETRY)
            except NotFound:
                pass

    def update(self, path, merge):
        """Merge against exactly the generation being replaced. Never use a FUSE cache here."""
        if self.bucket is None:
            merge(self.root)
            return
        key = path.relative_to(self.root).as_posix()
        with TemporaryDirectory() as directory:
            work = Path(directory)
            local = work / key
            local.parent.mkdir(parents=True, exist_ok=True)
            current = self.bucket.get_blob(key, timeout=15, retry=WRITE_RETRY)
            generation = 0
            if current is not None:
                generation = current.generation
                current.download_to_filename(
                    str(local),
                    if_generation_match=generation,
                    timeout=30,
                    retry=WRITE_RETRY,
                )
            merge(work)
            self.bucket.blob(key).upload_from_filename(
                str(local),
                if_generation_match=generation,
                timeout=30,
                retry=WRITE_RETRY,
            )


def publish_batch(store, names, *, replay):
    """Both destinations must succeed before removing any journal entry."""
    quotes = defaultdict(list)
    records = defaultdict(list)
    final = {}
    for name in names:
        kind = name.rsplit("-", 1)[1].removesuffix(".arrow")
        table = pa.ipc.open_file(pa.BufferReader(store.read(name))).read_all()
        schema = HISTORY if kind in ("odds", "post_odds") else SCHEMA
        if table.num_rows != 1 or not schema.equals(table.schema):
            raise ValueError(f"Unexpected live record: {name}")
        rid = table["race_id"][0].as_py()
        if not JRA.fullmatch(rid):
            raise ValueError(f"Invalid live ID: {rid}")
        if kind in ("odds", "post_odds"):
            quotes[history_path(store.root, rid)].append(
                daily_quote(table, final=kind == "post_odds")
            )
            if kind == "post_odds":
                final[rid] = table
        elif kind in ("entry", "result"):
            race = table.to_pylist()[0]
            race.pop("odds")
            runners = race.pop("runners")
            records[rid[:6]].append((kind, race, runners))
        else:
            raise ValueError(f"Invalid live record kind: {name}")

    for path, rows in quotes.items():
        store.update(path, partial(save_history, observations=rows, prefer_newer=True))
    for ym, entries in records.items():
        path = partition(store.root, int(ym[:4]), int(ym[4:]))
        store.update(
            path,
            partial(
                save_races,
                months={ym: entries},
                protect_results=replay,
                post_odds=final,
            ),
        )


def consume(store, queue, *, replay=False):
    while True:
        batch = queue.get()
        if batch is None:
            return
        # Coalesce complete slots when storage is slower than collection.
        last = False
        while len(batch) < 24:
            try:
                more = queue.get_nowait()
            except Empty:
                break
            if more is None:
                last = True
                break
            batch.extend(more)
        started = time.monotonic()
        for attempt in range(3):
            try:
                publish_batch(store, batch, replay=replay)
                break
            except (PreconditionFailed, NotFound, OSError):
                if attempt == 2:
                    raise
                logger.warning(
                    "Retry live merge attempt=%d", attempt + 2, exc_info=True
                )
                time.sleep(0.25 * (2**attempt))
        # Delete only after every file has committed. A partial cleanup can
        # leave a suffix of the batch, which is safe to replay in key order.
        for name in batch:
            store.acknowledge(name)
        logger.info(
            "Live saved records=%d seconds=%.3f queued_slots=%d",
            len(batch),
            time.monotonic() - started,
            queue.qsize(),
        )
        if last:
            return


def drain(store, recovery, queue):
    try:
        consume(store, recovery, replay=True)
        consume(store, queue)
    except Exception:
        logger.exception(
            "Live writer stopped. Unacknowledged observations remain in %s", PREFIX
        )
        raise


class Writer:
    def __init__(self, store, queue):
        self.store = store
        self.queue = queue
        self.names = []
        self.slot = None

    def stage(self, kind, table):
        started = time.monotonic()
        if not self.names:
            self.slot = f"{time.time_ns():020d}-{uuid4().hex}"
        name = f"{self.slot}-{len(self.names):04d}-{kind}.arrow"
        self.store.put(name, encode(table))
        self.names.append(name)
        logger.info(
            "Live journal kind=%s race=%s seconds=%.3f",
            kind,
            table["race_id"][0].as_py(),
            time.monotonic() - started,
        )

    def race(self, kind, race, runners):
        self.stage(
            kind, pa.Table.from_pylist([{**race, "runners": runners}], schema=SCHEMA)
        )

    def flush(self):
        count = len(self.names)
        if count:
            self.queue.put(self.names)
            self.names = []
        return count


@contextmanager
def live_writer(root):
    bucket_name = os.getenv("LIVE_BUCKET")
    client = storage.Client() if bucket_name else None
    try:
        store = Store(root, client.bucket(bucket_name) if client else None)
        queue = SimpleQueue()
        recovery = SimpleQueue()
        pending = store.pending()
        logger.info(
            "Live recovery pending=%d now_jst=%s", len(pending), datetime.now(JST)
        )
        for _, slot in groupby(pending, key=lambda n: n.rsplit("-", 2)[0]):
            recovery.put(list(slot))
        recovery.put(None)
        writer = Writer(store, queue)
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="parquet") as pool:
            worker = pool.submit(drain, store, recovery, queue)
            try:
                yield writer
            finally:
                writer.flush()
                queue.put(None)
                worker.result()
    finally:
        if client:
            client.close()
