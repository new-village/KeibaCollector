"""One typed, self-contained Parquet snapshot per calendar month."""

import json
from datetime import date, time
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal, get_args, get_origin, is_typeddict

import keibascraper as ks
import pyarrow as pa
import pyarrow.parquet as pq


def arrow_type(t):
    """Resolve KeibaScraper 4.0 record types even for all-null columns."""
    args = get_args(t)
    if type(None) in args:
        (value,) = (arg for arg in args if arg is not type(None))
        return arrow_type(value)
    if get_origin(t) is Literal:
        return pa.string()
    if get_origin(t) in (list, tuple):
        return pa.list_(arrow_type(args[0]))
    if is_typeddict(t):
        return pa.struct([(k, arrow_type(v)) for k, v in t.__annotations__.items()])
    return {
        str: pa.string(),
        int: pa.int64(),
        float: pa.float64(),
        date: pa.date32(),
        time: pa.time64("us"),
    }[t]


SCHEMA = pa.schema(
    [
        *arrow_type(ks.Race),
        pa.field("runners", pa.list_(arrow_type(ks.Runner))),
        pa.field("odds", arrow_type(ks.OddsData)),
    ]
)


def partition(root: Path, year: int, month: int) -> Path:
    return root / "results" / f"year={year}" / f"month={month:02}" / "results.parquet"


def summary(path: Path) -> dict:
    with pq.ParquetFile(path) as file:
        if not file.schema_arrow.equals(SCHEMA):
            raise ValueError(f"Unexpected schema: {path}")
        return {
            **json.loads(file.metadata.metadata[b"collection"]),
            "races": file.metadata.num_rows,
        }


def publish(path: Path, rows: list[pa.Table], info: dict):
    table = pa.concat_tables(rows).replace_schema_metadata(
        {b"collection": json.dumps(info).encode()}
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    # Finish and close the entire object before replacing the published path.
    with NamedTemporaryFile(dir=path.parent, prefix=".upload-", delete=False) as tmp:
        staged = Path(tmp.name)
    try:
        pq.write_table(table, staged, compression="zstd")
        if summary(staged)["races"] != len(rows):
            raise ValueError(f"Incomplete Parquet: {staged}")
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)
