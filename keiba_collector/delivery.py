"""Optional best-effort delivery of a durable update key to Cloud Run."""

import logging
import os
import re
import time
from threading import BoundedSemaphore, Thread

import requests
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2.id_token import fetch_id_token

log = logging.getLogger(__name__)
_slots = BoundedSemaphore(4)


def _deliver(origin, bucket, name):
    # Re-delivery is intentional. The object, not this hint, is authoritative.
    try:
        for delay in (0, 1, 3):
            if delay:
                time.sleep(delay)
            try:
                token = fetch_id_token(Request(), origin)
                response = requests.post(
                    origin + "/events/update",
                    json={"bucket": bucket, "name": name},
                    headers={"Authorization": "Bearer " + token},
                    allow_redirects=False,
                    timeout=(3, 12),
                )
                if 200 <= response.status_code < 300:
                    return
                if 400 <= response.status_code < 500 and response.status_code not in (
                    408,
                    429,
                ):
                    break
            except (GoogleAuthError, requests.RequestException, OSError, ValueError):
                # Never put request headers or credential errors in logs.
                log.debug("Update delivery attempt failed")
        log.warning("Update delivery failed for %s", name)
    finally:
        _slots.release()


def notify(bucket, name):
    origin = os.environ.get("UPDATE_SERVICE_URL")
    if not origin or bucket is None:
        return
    if not re.fullmatch(r"https://[a-z0-9-]+(?:\.[a-z0-9-]+)*\.run\.app", origin):
        log.warning("Invalid update service origin")
        return
    if not _slots.acquire(blocking=False):
        log.warning("Update delivery queue full for %s", name)
        return
    try:
        Thread(target=_deliver, args=(origin, bucket.name, name), daemon=True).start()
    except RuntimeError:
        _slots.release()
        log.warning("Update delivery thread unavailable")
