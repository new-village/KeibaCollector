"""Replace incoming records by key, without merging individual fields."""

import pyarrow as pa

from .storage import SCHEMA


def runner_index(rows):
    by_id, by_number = {}, {}
    for pos, row in enumerate(rows):
        hid, number = row.get("horse_id"), row.get("horse_number")
        if not hid and number is None:
            raise ValueError("Runner without a horse ID or number")
        if hid:
            if hid in by_id:
                raise ValueError(f"Duplicate horse ID: {hid}")
            by_id[hid] = pos
        if number is not None:
            if number in by_number:
                raise ValueError(f"Duplicate horse number: {number}")
            by_number[number] = pos
    return by_id, by_number


def merge_runners(existing, incoming):
    """Replace matching horses, keeping other horses in the same race."""
    rows = list(existing)
    by_id, by_number = runner_index(rows)
    # Use the original index so a correction can swap two horse numbers.
    matched = set()
    for row in incoming:
        hid = row.get("horse_id")
        pos = by_id.get(hid)
        if pos is None:
            pos = by_number.get(row.get("horse_number"))
            if pos is not None and hid and rows[pos].get("horse_id"):
                raise ValueError(
                    f"Conflicting horse IDs for number {row['horse_number']}"
                )
        if pos is None:
            rows.append(row)
        elif pos in matched:
            raise ValueError("Duplicate runner key")
        else:
            matched.add(pos)
            rows[pos] = row
    runner_index(rows)
    return rows


def apply_race(rows, source, race, runners):
    """All three APIs replace the Race and their own incoming Runner keys."""
    if source not in {"entry", "horse", "result"}:
        raise ValueError(source)
    rid = race["race_id"]
    if not rid or not runners or any(r["race_id"] != rid for r in runners):
        raise ValueError(f"Inconsistent {source}: {rid}")
    old = rows.get(rid)
    existing = old["runners"][0].as_py() if old is not None else []
    record = {**race, "runners": merge_runners(existing, runners)}
    # These logical datasets share the race's physical Parquet row.
    # Only result writes settlements, and only odds writes prices.
    if source != "result":
        for name in ("payouts", "refunds"):
            record[name] = old[name][0].as_py() if old is not None else None
    new = pa.Table.from_pylist([record], schema=SCHEMA)
    if old is not None:
        new = with_column(new, "odds", old["odds"])
    rows[rid] = new


def with_column(table, name, value):
    return table.set_column(SCHEMA.get_field_index(name), SCHEMA.field(name), value)
