"""One typed, self-contained Parquet snapshot per calendar month."""

import json
from datetime import date, time
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal, get_args, get_origin, is_typeddict

import keibascraper as ks
import pyarrow as pa
import pyarrow.parquet as pq

from .ids import CANCELLED
from .snapshots import batch_file


def arrow_type(t):
    """Resolve KeibaScraper v4 record types even for all-null columns."""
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
        bool: pa.bool_(),
        float: pa.float64(),
        date: pa.date32(),
        time: pa.time64("us"),
    }[t]


# Keep the historical results.parquet layout independent of snapshot metadata.
MARKETS = get_args(ks.BetType)
SCHEMA = pa.schema(
    [
        *arrow_type(ks.Race),
        pa.field("runners", pa.list_(arrow_type(ks.Runner))),
        pa.field(
            "odds", pa.struct([(m, pa.list_(arrow_type(ks.Odds))) for m in MARKETS])
        ),
    ]
)


HORSE_SCHEMA = pa.schema(list(arrow_type(ks.Horse)))


def compatible(schema):
    """Accept only the known v4 layouts, including pre-4.1 race cards."""
    if schema.equals(SCHEMA):
        return True
    expected = SCHEMA
    if "incidents" not in schema.names:
        expected = expected.remove(expected.get_field_index("incidents"))
    if schema.names != expected.names:
        return False
    old = schema.field("runners").type
    if not pa.types.is_list(old) or not pa.types.is_struct(old.value_type):
        return False
    # 4.0.0 additionally stored these profile fields in Runner.
    removed = {"owner", "breeder", "opponent_name"}
    fields = list(old.value_type)
    if removed.issubset(f.name for f in fields if f.type == pa.string()):
        fields = [f for f in fields if f.name not in removed]
    target = list(SCHEMA.field("runners").type.value_type)
    if "incidents" not in schema.names:
        target = [f for f in target if f.name not in {"training_center", "blinkers"}]
    return fields == target and schema.set(
        schema.get_field_index("runners"), SCHEMA.field("runners")
    ).equals(expected)


def normalize_results(table):
    """Fill newly introduced fields with typed nulls, never default blinkers to False."""
    if not compatible(table.schema):
        raise ValueError("Unexpected results schema")
    if "incidents" not in table.column_names:
        field = SCHEMA.field("incidents")
        table = table.add_column(
            SCHEMA.get_field_index("incidents"), field, pa.nulls(len(table), field.type)
        )
    return table.cast(SCHEMA)


def read_rows(path: Path):
    with pq.ParquetFile(path) as file:
        if not compatible(file.schema_arrow):
            raise ValueError(f"Unexpected schema: {path}")
        saved = normalize_results(file.read(use_threads=False))
    ids = saved["race_id"].to_pylist()
    if not all(ids) or len(set(ids)) != len(ids):
        raise ValueError(f"Missing or duplicate race ID: {path}")
    return {rid: saved.slice(i, 1) for i, rid in enumerate(ids)}


def partition(root: Path, year: int, month: int) -> Path:
    return root / "results" / f"year={year}" / f"month={month:02}" / "results.parquet"


def collection_metadata(file: pq.ParquetFile) -> dict:
    """Read collection flags from the same snapshot as the projected columns."""
    if not compatible(file.schema_arrow):
        raise ValueError("Unexpected results schema")
    info = json.loads(file.metadata.metadata[b"collection"])
    # Older months recorded subsequently verified cancellations as failures.
    unresolved = set(info["missing"]) | set(info.get("cancelled", []))
    info["missing"] = sorted(unresolved - CANCELLED)
    info["cancelled"] = sorted(unresolved & CANCELLED)
    # Files written before 4.0.5 only contain JRA IDs.
    info["races"] = file.metadata.num_rows
    info.setdefault("synthetic_races", 0)
    info["jra_races"] = info["races"] - info["synthetic_races"]
    return info


def summary(path: Path) -> dict:
    with pq.ParquetFile(path) as file:
        return collection_metadata(file)


def publish(path: Path, rows: list[pa.Table], info: dict):
    table = pa.concat_tables(rows).replace_schema_metadata(
        {b"collection": json.dumps(info).encode()}
    )
    write_table(path, table)


def replace_horses(root, profiles):
    with batch_file(root, root / "horses" / "data.parquet") as path:
        _replace_horses(path, profiles)


def _replace_horses(path, profiles):
    previous = []
    if path.exists():
        with pq.ParquetFile(path) as file:
            if not file.schema_arrow.equals(HORSE_SCHEMA):
                raise ValueError(f"Unexpected schema: {path}")
            previous = file.read(use_threads=False).to_pylist()
    horses = {h["horse_id"]: h for h in previous}
    if len(horses) != len(previous):
        raise ValueError("Duplicate horse ID in horses")
    for profile in profiles:
        horses[profile["horse_id"]] = profile
    write_table(path, pa.Table.from_pylist(list(horses.values()), schema=HORSE_SCHEMA))


def write_table(path, table):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Finish and close the entire object before replacing the published path.
    with NamedTemporaryFile(dir=path.parent, prefix=".upload-", delete=False) as tmp:
        staged = Path(tmp.name)
    try:
        pq.write_table(table, staged, compression="zstd")
        with pq.ParquetFile(staged) as file:
            if file.metadata.num_rows != table.num_rows or not file.schema_arrow.equals(
                table.schema
            ):
                raise ValueError(f"Incomplete Parquet: {staged}")
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)
