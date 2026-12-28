"""Reconcile saved receipts with the planned updates for a race."""

import json
from datetime import datetime

from .feed import EVENTS
from .odds import JST


def timeline(root, rid, *, now=None):
    files = (root / EVENTS / rid[:8] / rid).glob("*.json")
    events = []
    unreadable = 0
    for path in files:
        try:
            item = json.loads(path.read_bytes())
            if (
                item["version"] != 1
                or item["event_id"] != path.stem
                or item["race_id"] != rid
                or not {"kind", "status", "due_at", "post", "observed_at"}
                <= item.keys()
            ):
                raise ValueError("Unexpected event")
            for slot in item.get("slots", []):
                if not (
                    item["revision"]
                    and slot["kind"]
                    and slot["due_at"]
                    and datetime.fromisoformat(slot["deadline"]).tzinfo
                ):
                    raise ValueError("Invalid schedule")
            events.append(item)
        except (OSError, KeyError, ValueError, TypeError):
            unreadable += 1
    if not events and not unreadable:
        return None
    events.sort(key=lambda e: (e["observed_at"], "slots" not in e, e["event_id"]))
    # A restart can rediscover the same schedule. Preserve past receipts and
    # supersede only unattempted slots on an actual change or stop.
    slots = {}
    post = None
    for e in events:
        kind = e["kind"]
        due = e["due_at"]
        if due:
            key = (e.get("replaces", kind), due)
            if key in slots:
                slots[key].update(status=e["status"], event_id=e["event_id"])
        stopped = e["status"] in ("stopped", "cancelled")
        if stopped or "slots" in e:
            changed = post is not None and (e["post"] != post or stopped)
            if changed:
                slots = {
                    k: v
                    for k, v in slots.items()
                    if "status" in v or v["due_at"] < (due or e["observed_at"])
                }
            for slot in e.pop("slots", []):
                if changed and slot["due_at"] < e["observed_at"]:
                    continue
                key = (slot["kind"], slot["due_at"])
                if "status" not in slots.get(key, {}):
                    slots[key] = {**slot, "revision": e["revision"], "post": e["post"]}
            post = e["post"]
    at = now or datetime.now(JST)
    for slot in slots.values():
        # No receipt is not proof of a failed JRA request.
        expired = datetime.fromisoformat(slot["deadline"]) <= at
        slot.setdefault("status", "unrecorded" if expired else "pending")
    return {
        "race_id": rid,
        "slots": sorted(slots.values(), key=lambda s: s["due_at"]),
        "events": events,
        "unreadable_events": unreadable,
    }
