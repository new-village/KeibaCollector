"""Discover published Parquet snapshots and cache one projection per file."""

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Lock

from google.api_core.exceptions import NotFound, PreconditionFailed
from google.cloud.storage import Blob
from google.cloud.storage.retry import DEFAULT_RETRY

from .odds import JST

logger = logging.getLogger(__name__)
PUBLISHED = re.compile(
    r"results/year=\d{4}/month=\d{2}/results\.parquet"
    r"|odds/year=\d{4}/month=\d{2}/day=\d{2}/odds\.parquet"
    r"|votes/year=\d{4}/month=\d{2}/day=\d{2}/votes\.parquet"
    r"|horses/data\.parquet"
)
RETRY = DEFAULT_RETRY.with_timeout(10)
CHANGED = (NotFound, PreconditionFailed, FileNotFoundError)


@dataclass(frozen=True)
class File:
    name: str
    revision: int | tuple
    size: int
    updated: datetime
    source: Path | Blob

    @property
    def dataset(self):
        return self.name.split("/", 1)[0]

    def open(self):
        if isinstance(self.source, Path):
            return self.source.open("rb")
        # Listing supplies both size and generation. Range reads of column
        # chunks and footer must never mix two generations of a live file.
        return self.source.open(
            "rb",
            chunk_size=65536,
            if_generation_match=self.revision,
            timeout=10,
            retry=RETRY,
        )


class Inventory:
    def __init__(self, root: Path, bucket=None):
        self.root = root
        self.bucket = bucket
        self._lock = Lock()
        self._cache = {}

    def files(self):
        if self.bucket is not None:
            for blob in self.bucket.list_blobs(
                match_glob="**.parquet",
                fields="nextPageToken,items(name,generation,size,updated)",
                timeout=10,
                retry=RETRY,
            ):
                if PUBLISHED.fullmatch(blob.name):
                    yield File(
                        blob.name,
                        blob.generation,
                        blob.size,
                        blob.updated.astimezone(JST),
                        blob,
                    )
            return

        for pattern in (
            "results/year=????/month=??/results.parquet",
            "odds/year=????/month=??/day=??/odds.parquet",
            "votes/year=????/month=??/day=??/votes.parquet",
            "horses/data.parquet",
        ):
            for path in self.root.glob(pattern):
                stat = path.stat()
                version = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
                yield File(
                    path.relative_to(self.root).as_posix(),
                    version,
                    stat.st_size,
                    datetime.fromtimestamp(stat.st_mtime, JST),
                    path,
                )

    def projections(self, readers, year, month):
        # A concurrent stats/quality request reuses the completed refresh.
        # No aggregate results or transient failures are cached.
        with self._lock:
            for attempt in range(3):
                try:
                    return self._refresh(readers, year, month)
                except CHANGED:
                    if attempt == 2:
                        raise
                    logger.warning("Snapshot changed during read, refreshing inventory")

    def _refresh(self, readers, year, month):
        started = time.monotonic()
        files = {item.name: item for item in self.files()}
        for name in self._cache.keys() - files.keys():
            del self._cache[name]
        selected = [
            item
            for item in files.values()
            if item.dataset in readers
            and (
                item.dataset == "horses"
                or (
                    (year is None or f"/year={year}/" in item.name)
                    and (month is None or f"/month={month:02}/" in item.name)
                )
            )
        ]
        changed = [
            item
            for item in selected
            if item.name not in self._cache
            or self._cache[item.name][0] != item.revision
        ]

        def project(item):
            with item.open() as stream:
                return readers[item.dataset](stream)

        if changed:
            # Bound open streams across the whole instance, including cold starts.
            with ThreadPoolExecutor(
                max_workers=10 if self.bucket is not None else 1
            ) as pool:
                pending = [(item, pool.submit(project, item)) for item in changed]
                conflict = None
                for item, future in pending:
                    try:
                        self._cache[item.name] = (item.revision, future.result())
                    except CHANGED as exc:
                        # Keep every successful projection when live rewrites
                        # one file in the middle of a cold refresh.
                        conflict = exc
                if conflict is not None:
                    raise conflict
        logger.info(
            "Stats files=%d refreshed=%d seconds=%.3f",
            len(selected),
            len(changed),
            time.monotonic() - started,
        )
        return [(item.dataset, self._cache[item.name][1]) for item in selected]
