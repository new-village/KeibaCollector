"""Edit one Parquet object against the exact Cloud Storage generation read."""

import logging
import os
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory

from google.api_core.exceptions import PreconditionFailed
from google.cloud import storage
from google.cloud.storage.retry import DEFAULT_RETRY

logger = logging.getLogger(__name__)
WRITE_RETRY = DEFAULT_RETRY.with_timeout(30)


@contextmanager
def edit_object(bucket, key):
    with TemporaryDirectory() as directory:
        work = Path(directory)
        local = work / key
        local.parent.mkdir(parents=True, exist_ok=True)
        current = bucket.get_blob(key, timeout=15, retry=WRITE_RETRY)
        generation = 0
        original = None
        if current is not None:
            generation = current.generation
            current.download_to_filename(
                str(local),
                if_generation_match=generation,
                timeout=30,
                retry=WRITE_RETRY,
            )
            original = local.stat()
        yield work
        # write_table always replaces the inode. A skipped month (or a replay
        # that protected an existing result) must not publish a new generation.
        if not local.exists() or (
            original and os.path.samestat(original, local.stat())
        ):
            return
        try:
            bucket.blob(key).upload_from_filename(
                str(local),
                if_generation_match=generation,
                timeout=30,
                retry=WRITE_RETRY,
            )
        except PreconditionFailed:
            logger.warning("Concurrent update: %s generation=%s", key, generation)
            raise
        logger.info("Published %s", key)


@cache
def _bucket(name):
    return storage.Client().bucket(name)


@contextmanager
def batch_reader(root, path):
    """Project the just-published results by generation, bypassing stale FUSE entries."""
    name = os.getenv("BATCH_BUCKET")
    if not name:
        yield path if path.is_file() else None
        return
    if root != Path(os.environ["DATA_DIR"]):
        raise ValueError("BATCH_BUCKET requires the configured data directory")
    blob = _bucket(name).get_blob(
        path.relative_to(root).as_posix(), timeout=15, retry=WRITE_RETRY
    )
    if blob is None:
        yield None
        return
    with blob.open(
        "rb",
        chunk_size=65536,
        if_generation_match=blob.generation,
        timeout=30,
        retry=WRITE_RETRY,
    ) as stream:
        yield stream


@contextmanager
def batch_file(root, path):
    """Non-live jobs opt in at deployment. Live manages its own retry and journal."""
    name = os.getenv("BATCH_BUCKET")
    if not name:
        yield path
        return
    if root != Path(os.environ["DATA_DIR"]):
        raise ValueError("BATCH_BUCKET requires the configured data directory")
    key = path.relative_to(root).as_posix()
    with edit_object(_bucket(name), key) as work:
        yield work / key
