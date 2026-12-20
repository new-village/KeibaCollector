"""Intraday JRA collection with one client and one Parquet writer."""

import logging
import signal
import time
import tomllib
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import time as clock_time
from itertools import pairwise
from pathlib import Path
from threading import Event as StopEvent

import keibascraper as ks

from .live_writer import live_writer
from .odds import JST, daily_time, fetch_odds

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
                if due >= since:
                    events.append(Event(due, post, rid, kind, deadline))
    due = post + settings.post_race_delay_minutes * MINUTE
    if since <= due < end:
        events.append(Event(due, post, rid, "result", end))
        events.append(Event(due, post, rid, "post_odds", end))
    return events


def read_card(client, rid):
    race, runners = client.load("entry", rid)
    if race["race_id"] != rid or any(r["race_id"] != rid for r in runners):
        raise ValueError(f"Wrong race card: {rid}")
    if (
        not race["race_time"]
        or not runners
        or all(
            r.get("status")
            in {"取消", "除外", "中止", "競走中止", "出走取消", "競走除外"}
            for r in runners
        )
    ):
        raise ks.DataNotFoundError("entry", rid, "No post time or active runners")
    return race, runners


def now_jst():
    return datetime.now(JST)


def collect_day(
    root, client, settings, *, now=now_jst, sleep=time.sleep, stopping=None
):
    # Recovery must also run after hours and on days without races.
    with live_writer(root) as writer:
        _collect(writer, client, settings, now, sleep, stopping or StopEvent())


def _collect(writer, client, settings, now, sleep, stopping):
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
    errors = 0
    journaled = 0
    result_posts = {}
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
                race, _ = read_card(client, rid)
            except ks.DataNotFoundError as exc:
                logger.warning("Skipping %s: %s", rid, exc)
                continue
            except ks.KeibaScraperError:
                logger.exception("Could not discover %s", rid)
                errors += 1
                continue
            post = datetime.combine(day, race["race_time"], JST)
            pending.extend(plan(settings, rid, post, since, end))
            continue

        # Recheck the clock between requests. A short-interval quote may become
        # due while another venue is collecting results. Never wait to flush.
        minute_end = pending[0].due.replace(second=0, microsecond=0) + MINUTE
        while not stopping.is_set():
            current = now()
            ready = [e for e in pending if e.due <= current and e.due < minute_end]
            if not ready:
                break
            event = min(ready, key=Event.priority)
            pending.remove(event)
            rid, due = event.rid, event.due
            if current >= event.deadline:
                logger.warning("Expired %s %s at %s", event.kind, rid, due)
                errors += 1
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
                if event.kind == "result":
                    race, runners = client.load("result", rid)
                    if (
                        race["race_id"] != rid
                        or not runners
                        or any(r["race_id"] != rid for r in runners)
                    ):
                        raise ks.ParseError(f"Inconsistent result: {rid}")
                    writer.race("result", race, runners)
                    if race.get("race_time"):
                        result_posts[rid] = race["race_time"]
                    continue
                if event.kind in ("odds", "observation", "post_odds"):
                    row = fetch_odds(client, rid, now=now)
                    if row is None:
                        continue
                    if not event.after_post and now() >= min(event.post, end):
                        logger.warning("Discarding late pre-race odds for %s", rid)
                        errors += 1
                        continue
                    # +0:30 and +1:30 are observations, even with a post-time stamp.
                    confirmed_post = result_posts.get(rid, event.post.time())
                    final = event.kind == "post_odds" and (
                        row["source_time"][0].as_py() == confirmed_post.strftime("%H%M")
                    )
                    if event.kind == "post_odds" and not final:
                        logger.warning("No confirmed post-time odds for %s", rid)
                    writer.stage("post_odds" if final else "odds", row)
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
                if event.kind in ("entry", "check"):
                    pending = [e for e in pending if e.rid != rid]
                continue
            except ks.KeibaScraperError:
                logger.exception("Failed %s %s", event.kind, rid)
                errors += 1
                continue

            post = datetime.combine(day, race["race_time"], JST)
            changed = post != event.post
            if changed:
                logger.info("Rescheduling %s from %s to %s", rid, event.post, post)
                pending = [e for e in pending if e.rid != rid]
                pending.extend(plan(settings, rid, post, now(), end))
            if (event.kind == "entry" or changed) and now() < post <= end:
                writer.race("entry", race, runners)
        journaled += writer.flush()

    logger.info(
        "Live acquisition finished %s races=%d journaled=%d errors=%d",
        day,
        len(ids),
        journaled,
        errors,
    )
    if errors:
        raise RuntimeError(
            f"Live collection ended with {errors} failed or expired requests"
        )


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
