"""Intraday JRA collection with one client and one Parquet writer."""

import logging
import signal
import time
import tomllib
from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from datetime import time as clock_time
from itertools import pairwise
from pathlib import Path
from threading import Event as StopEvent

import keibascraper as ks

from . import feed
from .live_writer import live_writer
from .odds import JST, InvalidOdds, confirmed, daily_time, fetch_odds

logger = logging.getLogger(__name__)
MINUTE = timedelta(minutes=1)


@dataclass(frozen=True)
class Settings:
    start_time: clock_time
    end_time: clock_time
    entry_minutes_before: list[int]
    odds_minutes_before: list[int]
    check_minutes_before: list[int]
    post_race_delay_minutes: int = 20
    odds_minutes_after: list[int] = field(default_factory=list)
    odds_window_second: int | None = None
    # Compatibility for operators with a custom pre-window TOML.
    odds_seconds_last_5_minutes: list[int] = field(default_factory=lambda: [0])

    @classmethod
    def read(cls, path: Path):
        with path.open("rb") as file:
            data = tomllib.load(file)
        for key in ("start_time", "end_time"):
            data[key] = datetime.strptime(data[key], "%H:%M").time()
        settings = cls(**data)
        if settings.start_time >= settings.end_time:
            raise ValueError("Invalid live collection window")
        delay = settings.post_race_delay_minutes
        if type(delay) is not int or not 0 < delay < 1440:
            raise ValueError("Invalid post-race delay")
        second = settings.odds_window_second
        if second is not None and (
            type(second) is not int
            or not 0 <= second < 60
            or "odds_seconds_last_5_minutes" in data
        ):
            raise ValueError("Invalid odds window second")
        seconds = settings.odds_seconds_last_5_minutes
        if (
            not isinstance(seconds, list)
            or not seconds
            or any(type(s) is not int or not 0 <= s < 60 for s in seconds)
            or seconds != sorted(set(seconds))
        ):
            raise ValueError("Invalid odds seconds for last five minutes")
        for kind, offsets in settings.offsets():
            minimum = 0 if kind == "observation" else 1
            if (
                not isinstance(offsets, list)
                or any(type(m) is not int or not minimum <= m < 1440 for m in offsets)
                or len(set(offsets)) != len(offsets)
            ):
                raise ValueError(f"Invalid {kind} offsets")
        if any(m >= delay for m in settings.odds_minutes_after):
            raise ValueError("Observation must precede final odds")
        return settings

    def offsets(self):
        yield "odds", self.odds_minutes_before
        yield "entry", self.entry_minutes_before
        yield "check", self.check_minutes_before
        yield "observation", self.odds_minutes_after


@dataclass(frozen=True)
class Event:
    due: datetime
    post: datetime
    rid: str
    kind: str
    deadline: datetime

    @property
    def after_post(self):
        return self.kind in ("result", "post_odds", "observation")

    def priority(self):
        # Among requests already due in this minute, prioritize the closest post.
        return (
            self.kind in ("result", "post_odds"),
            self.after_post,
            self.post,
            self.due,
            self.rid,
            self.kind in ("odds", "post_odds"),
        )


def plan(settings, rid, post, since, end):
    """Only future slots survive a restart or a change of post time."""
    if post > end:
        logger.warning("Beyond live window: %s %s", rid, post)
        return []
    events = []
    for kind, offsets in settings.offsets():
        for offset in offsets:
            if kind == "check" and offset in settings.entry_minutes_before:
                continue
            minute = post + (offset if kind == "observation" else -offset) * MINUTE
            seconds = [0]
            if kind == "observation" or (kind == "odds" and offset <= 10):
                if settings.odds_window_second is not None:
                    seconds = [settings.odds_window_second]
                elif kind == "odds" and offset <= 5:
                    seconds = settings.odds_seconds_last_5_minutes
            for second, until in pairwise([*seconds, 60]):
                due = minute + timedelta(seconds=second)
                deadline = minute + timedelta(seconds=until)
                if since <= due < end:
                    events.append(Event(due, post, rid, kind, deadline))
    due = post + settings.post_race_delay_minutes * MINUTE
    if since <= due < end:
        events.append(Event(due, post, rid, "result", end))
        events.append(Event(due, post, rid, "post_odds", end))
    return events


def budget(event, pending, current):
    """Share the remaining minute without opening another client or adding retries."""
    # Seven odds requests share one rate limiter. A retry wave can cost ~35s.
    following = [
        e for e in pending if e.kind in ("odds", "observation") and e.deadline > current
    ]
    end = min(event.deadline, current + MINUTE)
    waiting = sum(e.due <= current for e in following)
    for other in following:
        end = min(end, other.deadline if other.due <= current else other.due)
    seconds = (end - current).total_seconds() / (waiting + 1)
    return min(8, max(1, seconds - 2)), int(seconds >= 40)


class NoActiveRunners(ks.DataNotFoundError):
    """Every runner is explicitly marked inactive."""


def read_card(client, rid):
    race, runners = client.load("entry", rid)
    if race["race_id"] != rid or any(r["race_id"] != rid for r in runners):
        raise ks.ParseError(f"Wrong race card: {rid}")
    if runners and all(
        r.get("status") in {"取消", "除外", "中止", "競走中止", "出走取消", "競走除外"}
        for r in runners
    ):
        raise NoActiveRunners("entry", rid, "No active runners")
    if not race["race_time"] or not runners:
        raise ks.DataNotFoundError("entry", rid, "No post time or runners")
    return race, runners


def now_jst():
    return datetime.now(JST)


@dataclass
class LiveReport:
    """Count acquisition slots separately from distinct keys sent to the writer."""

    day: date
    races: int
    errors: int = 0
    requested: int = 0
    received: int = 0
    late: int = 0
    keys: set[tuple[str, str]] = field(default_factory=set)
    skipped: set[str] = field(default_factory=set)
    missing_results: set[str] = field(default_factory=set)
    missing_finals: set[str] = field(default_factory=set)

    def expect(self, event):
        if event.kind == "result":
            self.missing_results.add(event.rid)
        if event.kind in ("odds", "observation", "post_odds"):
            self.requested += 1
            if event.kind == "post_odds":
                self.missing_finals.add(event.rid)

    def quote(self, event, row, final):
        self.received += 1
        self.keys.add((event.rid, daily_time(row, final=final)))
        if final:
            self.missing_finals.discard(event.rid)
        if row["collected_at"][0].as_py() >= event.deadline:
            self.late += 1
            logger.warning(
                "Quote arrived after slot race=%s due=%s", event.rid, event.due
            )

    def report(self, interrupted):
        gaps = self.requested - self.received
        collisions = self.received - len(self.keys)
        warn = (
            gaps
            or collisions
            or self.late
            or self.skipped
            or self.missing_results
            or self.missing_finals
            or interrupted
            or self.errors
        )
        logger.log(
            logging.WARNING if warn else logging.INFO,
            "Live summary day=%s races=%d odds_due=%d odds_received=%d distinct_keys=%d "
            "missed=%d late=%d collisions=%d missing_results=%s missing_finals=%s skipped=%s errors=%d interrupted=%s",
            self.day,
            self.races,
            self.requested,
            self.received,
            len(self.keys),
            gaps,
            self.late,
            collisions,
            sorted(self.missing_results),
            sorted(self.missing_finals),
            sorted(self.skipped),
            self.errors,
            interrupted,
            extra={
                "fields": {
                    "job": "live",
                    "failed_items": self.errors,
                    "missed_slots": gaps,
                    "late_slots": self.late,
                    "unconfirmed": len(self.missing_finals),
                    "interrupted": interrupted,
                }
            },
        )


def collect_day(
    root, client, settings, *, now=now_jst, sleep=time.sleep, stopping=None
):
    # Recovery must also run after hours and on days without races.
    stopping = stopping or StopEvent()
    limits = (
        (client.timeout, client.retries)
        if hasattr(client, "timeout") and hasattr(client, "retries")
        else None
    )
    try:
        with live_writer(root) as writer:
            report = _collect(writer, client, settings, now, sleep, stopping, limits)
    finally:
        if limits:
            client.timeout, client.retries = limits
    # A failed writer must never be followed by a successful completion summary.
    if report is not None:
        report.report(stopping.is_set())
        if report.errors:
            raise RuntimeError(
                f"Live collection ended with {report.errors} failed or expired requests"
            )


def _collect(writer, client, settings, now, sleep, stopping, limits):
    started = now().astimezone(JST)
    day = started.date()
    start = datetime.combine(day, settings.start_time, JST)
    end = datetime.combine(day, settings.end_time, JST)
    if not start <= started < end:
        logger.info("Outside live window: %s", started)
        return

    # Cloud Run starts a few seconds after the scheduled minute. Include the
    # opening slot (09:30 post, 08:30 odds) but never replay it on a later restart.
    since = start if started < start + MINUTE else started
    ids = set(client.race_list(day.year, day.month, day.day))
    if any(
        len(rid) != 16
        or not rid.isascii()
        or not rid.isdigit()
        or not rid.startswith(day.strftime("%Y%m%d"))
        for rid in ids
    ):
        raise ValueError(f"Invalid live race list for {day}")
    if not ids:
        logger.info("No races on %s", day)
        return
    # Discover race 1 at every venue before race 2. Due events can interrupt
    # discovery, e.g. when restarting in the middle of a meeting.
    discover = deque(sorted(ids, key=lambda rid: (rid[-2:], rid)))
    logger.info(
        "Live %s races=%d venues=%d", day, len(ids), len({rid[8:10] for rid in ids})
    )
    pending = []
    report = LiveReport(day, len(ids))
    journaled = 0
    result_posts = {}
    revisions = {}

    def schedule(rid, post, at, *, changed=False):
        # A new discovery keeps earlier slots visible for reconciliation after restart.
        events = plan(settings, rid, post, at if changed else start, end)
        pending.extend(e for e in events if changed or e.due >= since)
        revisions[rid] = int(at.timestamp() * 1_000_000)
        return feed.event(
            rid,
            "rescheduled" if changed else "schedule",
            at,
            post=post,
            revision=revisions[rid],
            slots=[
                {
                    "kind": e.kind,
                    "due_at": e.due.isoformat(),
                    "deadline": e.deadline.isoformat(),
                }
                for e in events
            ],
        )

    def receipt(e, status, *, at=None, **extra):
        return feed.event(
            e.rid,
            e.kind,
            at or now(),
            post=e.post,
            due=e.due,
            status=status,
            revision=revisions[e.rid],
            **extra,
        )

    while (discover or pending) and not stopping.is_set() and now() < end:
        pending.sort(key=lambda event: event.due)
        if not pending or pending[0].due > now():
            if not discover:
                # Recheck wall time during long waits in case the clock was adjusted.
                remaining = (pending[0].due - now()).total_seconds()
                sleep(min(5.0, max(0.0, remaining)))
                continue
            rid = discover.popleft()
            try:
                if limits:
                    client.timeout, client.retries = limits
                race, runners = read_card(client, rid)
            except ks.DataNotFoundError as exc:
                report.skipped.add(rid)
                logger.warning("Skipping %s: %s", rid, exc)
                status = "cancelled" if isinstance(exc, NoActiveRunners) else "stopped"
                writer.note(feed.event(rid, "discovery", now(), status=status))
                continue
            except ks.KeibaScraperError:
                report.skipped.add(rid)
                logger.exception("Could not discover %s", rid)
                writer.note(feed.event(rid, "discovery", now(), status="failed"))
                report.errors += 1
                continue
            post = datetime.combine(day, race["race_time"], JST)
            writer.note(schedule(rid, post, now()), (race, runners))
            continue

        # Recheck the clock between requests. A short-interval quote may become
        # due while another venue is collecting results. Never wait to flush.
        while not stopping.is_set():
            current = now()
            if current >= end:
                break
            ready = [e for e in pending if e.due <= current]
            if not ready:
                break
            event = min(ready, key=Event.priority)
            pending.remove(event)
            report.expect(event)
            rid, due = event.rid, event.due
            if current >= event.deadline:
                logger.warning("Expired %s %s at %s", event.kind, rid, due)
                writer.note(receipt(event, "expired"))
                report.errors += 1
                continue
            logger.info(
                "Live %s %s due=%s post=%s delay_seconds=%.3f",
                event.kind,
                rid,
                due,
                event.post,
                (now() - due).total_seconds(),
            )
            try:
                if limits:
                    timeout, retries = budget(event, pending, current)
                    client.timeout = min(limits[0], timeout)
                    client.retries = min(limits[1], retries)
                if event.kind == "result":
                    race, runners = client.load("result", rid)
                    if (
                        race["race_id"] != rid
                        or not runners
                        or any(r["race_id"] != rid for r in runners)
                    ):
                        raise ks.ParseError(f"Inconsistent result: {rid}")
                    writer.race("result", race, runners, receipt(event, "ok"))
                    report.missing_results.discard(rid)
                    if race.get("race_time"):
                        result_posts[rid] = race["race_time"]
                    continue
                if event.kind in ("odds", "observation", "post_odds"):
                    row = fetch_odds(client, rid, now=now)
                    if row is None:
                        writer.note(receipt(event, "empty"))
                        continue
                    if not event.after_post and now() >= min(event.post, end):
                        logger.warning("Discarding late pre-race odds for %s", rid)
                        writer.note(receipt(event, "discarded_late"))
                        report.errors += 1
                        continue
                    # Only the settlement request can confirm a final price.
                    confirmed_post = result_posts.get(rid, event.post.time())
                    final = event.kind == "post_odds" and confirmed(row, confirmed_post)
                    status = "ok"
                    if event.kind == "post_odds" and not final:
                        status = "unconfirmed"
                        logger.warning("No confirmed post-time odds for %s", rid)
                    collected = row["collected_at"][0].as_py()
                    info = receipt(
                        event,
                        status,
                        at=collected,
                        stored_key=daily_time(row, final=final),
                        late=collected >= event.deadline,
                    )
                    if event.kind == "post_odds":
                        info["final_post"] = datetime.combine(
                            day, confirmed_post, JST
                        ).isoformat()
                    writer.stage("post_odds" if final else "odds", row, info)
                    report.quote(event, row, final)
                    logger.info(
                        "Live quote race=%s due=%s collected_at=%s source_time=%s stored_time=%s",
                        rid,
                        due,
                        row["collected_at"][0].as_py(),
                        row["source_time"][0].as_py(),
                        daily_time(row, final=final),
                    )
                    continue
                race, runners = read_card(client, rid)
            except ks.DataNotFoundError as exc:
                logger.warning("Unavailable %s %s: %s", event.kind, rid, exc)
                # A closed odds market alone does not imply a cancelled race.
                status = "unavailable"
                if event.kind in ("entry", "check"):
                    status = (
                        "cancelled" if isinstance(exc, NoActiveRunners) else "stopped"
                    )
                    report.skipped.add(rid)
                    pending = [e for e in pending if e.rid != rid]
                writer.note(receipt(event, status))
                continue
            except (ks.KeibaScraperError, InvalidOdds) as exc:
                logger.exception("Failed %s %s", event.kind, rid)
                writer.note(receipt(event, "failed", reason=type(exc).__name__))
                report.errors += 1
                continue

            post = datetime.combine(day, race["race_time"], JST)
            changed = post != event.post
            if changed:
                logger.info("Rescheduling %s from %s to %s", rid, event.post, post)
                pending = [e for e in pending if e.rid != rid]
                info = schedule(rid, post, now(), changed=True)
                info.update(due_at=due.isoformat(), replaces=event.kind)
            else:
                info = receipt(event, "ok")
            if (event.kind == "entry" or changed) and now() < post <= end:
                writer.race("entry", race, runners, info)
            else:
                writer.note(info, (race, runners))
        journaled += writer.flush()

    # A slow request can carry us beyond the end while other slots remain.
    if not stopping.is_set():
        report.skipped.update(discover)
        for event in pending:
            report.expect(event)
            report.errors += 1
            logger.warning("Expired %s %s at %s", event.kind, event.rid, event.due)
            writer.note(receipt(event, "expired"))
    logger.info(
        "Live acquisition finished %s races=%d journaled=%d errors=%d",
        day,
        len(ids),
        journaled,
        report.errors,
    )
    return report


def run(root: Path, config: Path):
    settings = Settings.read(config)
    stopping = StopEvent()
    previous = signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    try:
        with ks.Client(timeout=8, retries=1) as client:
            collect_day(root, client, settings, sleep=stopping.wait, stopping=stopping)
        if stopping.is_set():
            raise SystemExit(143)
    finally:
        signal.signal(signal.SIGTERM, previous)
