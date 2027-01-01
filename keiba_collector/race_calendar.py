"""Distinguish a quiet day from an unpublished JRA entry list."""

import logging
from datetime import date
from functools import lru_cache

import keibascraper as ks
import requests

logger = logging.getLogger(__name__)


@lru_cache(maxsize=2)
def meeting_days(year: int, month: int) -> frozenset[date]:
    """Consult the monthly programme only when the entry list is inconclusive."""
    url = f"https://www.jra.go.jp/keiba/common/calendar/json/{year:04}{month:02}.json"
    try:
        response = requests.get(url, timeout=8)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise ks.FetchError(
            f"Could not verify JRA programme for {year}-{month:02}"
        ) from exc
    try:
        (calendar,) = response.json()
        if int(calendar["month"]) != month:
            raise ValueError("Wrong month")
        days = set()
        for row in calendar["data"]:
            if not row["info"]:
                raise ValueError("Missing meeting information")
            for info in row["info"]:
                races = info["race"]
                if not isinstance(races, list):
                    raise TypeError("Invalid meeting list")
                # Notices and local betting days can have dates but no JRA venues.
                if not races:
                    continue
                day = date(year, month, int(row["date"]))
                if "月火水木金土日"[day.weekday()] not in row["day"] or not all(
                    item["name"] for item in races
                ):
                    raise ValueError("Unexpected meeting")
                days.add(day)
        if not days:
            raise ValueError("No meetings in month")
        return frozenset(days)
    except (KeyError, TypeError, ValueError) as exc:
        raise ks.ParseError(f"Invalid JRA programme for {year}-{month:02}") from exc


def published_races(client, day, *, advance=False):
    """Only IDs in the actual entry list are candidates for collection."""
    try:
        races = client.race_list(day.year, day.month, day.day)
    except ks.ParseError as exc:
        # KeibaScraper 4.2 raises this on a timetable without publication links.
        # Never apply the fallback to results, invalid links or a different page.
        if str(exc) != f"Missing meeting links for {day} (d)":
            raise
    else:
        if races or advance:
            return races
    if day not in meeting_days(day.year, day.month):
        logger.info("No JRA meeting in the official programme for %s", day)
        return []
    if advance:
        logger.info("Entry list not yet available for scheduled meeting on %s", day)
        return []
    raise ks.ParseError(f"Scheduled JRA meeting has no published races for {day}")
