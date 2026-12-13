"""Key-based inserts and replacements within a single race."""

import pyarrow as pa

from .storage import SCHEMA


def merge_runners(existing, incoming, *, replace):
    """Within one race, match by horse ID, or number when one ID is absent."""
    rows = list(existing)
    by_id, by_number = {}, {}

    def index(row, pos):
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

    for pos, row in enumerate(rows):
        index(row, pos)

    # Match against the original index. Result corrections may swap horse numbers.
    changed = False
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
            if not replace:
                index(row, len(rows))
            rows.append(row)
            changed = True
        elif replace:
            if pos in matched:
                raise ValueError("Duplicate result key")
            matched.add(pos)
            rows[pos] = row
            changed = True

    if changed and replace:
        by_id.clear()
        by_number.clear()
        for pos, row in enumerate(rows):
            index(row, pos)
    return rows, changed


def apply_race(rows, source, race, runners):
    """Update the race and its runner keys independently, preserving odds."""
    if source not in {"entry", "horse", "result"}:
        raise ValueError(source)
    rid = race["race_id"]
    if not rid or not runners or any(r["race_id"] != rid for r in runners):
        raise ValueError(f"Inconsistent {source}: {rid}")
    old = rows.get(rid)
    replace = source == "result"
    existing = old["runners"][0].as_py() if old is not None else []
    merged, changed = merge_runners(existing, runners, replace=replace)
    if old is not None and not replace:
        if not changed:
            return False
        rows[rid] = with_column(old, "runners", merged)
    else:
        # A result replaces the complete Race (including payouts) and matching
        # Runner records. Never carry forward individual fields from older rows.
        new = pa.Table.from_pylist([{**race, "runners": merged}], schema=SCHEMA)
        if old is not None:
            new = with_column(new, "odds", old["odds"])
        rows[rid] = new
    return True


def with_column(table, name, value):
    field = SCHEMA.field(name)
    if not isinstance(value, pa.ChunkedArray):
        value = pa.array([value], type=field.type)
    return table.set_column(SCHEMA.get_field_index(name), field, value)
