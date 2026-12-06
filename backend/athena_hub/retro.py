"""Friends' Retro posts on the frame.

Retro has no public API or feed, so this uses retro-sdk (unofficial, pinned in pyproject.toml) with one person's
Retro sign-in. That person signs in on their own machine with scripts/retro_login.py and puts the refresh token in
ATHENA_RETRO_REFRESH_TOKEN themselves: the hub only reads it from the environment, and never stores, logs or returns
it. The token can do anything that person can do on Retro, so only read calls are made here.

Photos from friends who gave that person their key are queued as they appear (videos skipped), then handed to the
frame one at a time, at most one every DELIVER_EVERY and never in the frame's night hours, as "From <name> on Retro".
They don't go to the Immich album; the hub keeps only the small display copy, like any other photo.
"""
import asyncio
import logging
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Awaitable, Callable, Protocol
from zoneinfo import ZoneInfo

from . import db
from .auth import iso, now
from .notify import alert

log = logging.getLogger("athena.retro")

FETCH_EVERY = timedelta(minutes=30)
DELIVER_EVERY = timedelta(minutes=5)
# The first fetch only queues recent posts, so turning this on doesn't replay months of photos
FIRST_WINDOW = timedelta(days=3)
MAX_QUEUED = 30
MAX_ATTEMPTS = 3
# retro-sdk makes requests without timeouts; a stuck call is abandoned (its thread finishes on its own)
CALL_TIMEOUT = 300
MAX_IMAGE_BYTES = 40 * 1024 * 1024
MAX_NAME = 40


@dataclass(frozen=True)
class Post:
    key: str           # "<friend uid>/<week>/<media id>", stable across fetches
    storage_path: str  # Firebase Storage path of the photo
    posted_at: float   # unix seconds


class Source(Protocol):
    def friends(self) -> list[tuple[str, str]]: ...       # (uid, display name) of friends who gave us their key
    def posts(self, uid: str) -> list[Post]: ...
    def image(self, storage_path: str) -> bytes: ...


def photo_posts(uid: str, week: str, items: list[dict]) -> list[Post]:
    """The photos among one friend's media items for a week: no videos, nothing without a stored file."""
    out = []
    for item in items:
        cloud_id = item.get("cloudId") or ""
        if (item.get("videoDurationSeconds") or 0) > 0 or item.get("videoURL") or not cloud_id or "/" in cloud_id:
            continue
        posted = item.get("uploadedAt") or item.get("createdAt") or 0
        out.append(Post(f"{uid}/{week}/{item.get('id') or cloud_id}", f"media/{uid}/{week}/{cloud_id}", float(posted)))
    return out


def display_name(user: dict | None) -> str:
    name = ((user or {}).get("fullName") or (user or {}).get("username") or "A friend").strip()
    name = "".join(ch for ch in name if ch.isprintable())[:MAX_NAME].strip() or "A friend"
    return f"{name} on Retro"


class SdkSource:
    """retro-sdk behind the read-only calls this module needs."""

    def __init__(self, refresh_token: str):
        from retro_sdk import FieldFilter, Retro  # imported here so the hub starts without it when Retro is off
        self._filter = FieldFilter
        self._retro = Retro(refresh_token=refresh_token)

    def friends(self) -> list[tuple[str, str]]:
        statuses = self._retro.get_friend_statuses(filter=self._filter("hasReceivedKey", "==", True))
        out = []
        for s in statuses:
            if s.get("status") == "accepted" and s.get("id"):
                out.append((s["id"], display_name(self._retro.get_user(s["id"]))))
        return out

    def posts(self, uid: str) -> list[Post]:
        weeks = sorted(w for w in (self._retro.profile_weeks(uid) or []) if isinstance(w, str))
        # Only the latest two weeks: new posts land in the current one, or the last one just after the week turns
        return [p for week in weeks[-2:] for p in photo_posts(uid, week, self._retro.get_week_media(uid, week))]

    def image(self, storage_path: str) -> bytes:
        import requests
        from urllib.parse import quote
        url = f"https://firebasestorage.googleapis.com/v0/b/retro-media-multi/o/{quote(storage_path, safe='')}?alt=media"
        with requests.get(url, headers=self._retro.get_auth_header(), timeout=60, stream=True) as r:
            r.raise_for_status()
            data = bytearray()
            for chunk in r.iter_content(64 * 1024):
                data += chunk
                if len(data) > MAX_IMAGE_BYTES:
                    raise ValueError("too_large")
            return bytes(data)


def fetch(source: Source, db_path: Path, at: datetime) -> int:
    """Queues friends' new photos. Returns how many were queued."""
    found: list[tuple[Post, str]] = []
    for uid, name in source.friends():
        found += [(p, name) for p in source.posts(uid)]
    queued = 0
    with db.closing(db.connect(db_path)) as c, db.transaction(c):
        first = c.execute("SELECT count(*) FROM retro_posts").fetchone()[0] == 0
        cutoff = (at - FIRST_WINDOW).timestamp()
        for post, name in found:
            state = "skipped" if first and post.posted_at < cutoff else "queued"
            cur = c.execute("INSERT INTO retro_posts (key, friend_name, storage_path, posted_at, state, seen_at)"
                            " VALUES (?,?,?,?,?,?) ON CONFLICT (key) DO NOTHING",
                            (post.key, name, post.storage_path, post.posted_at, state, iso(at)))
            queued += cur.rowcount if state == "queued" else 0
        # A long backlog (the frame was off, or a friend posted a whole album): keep the newest
        c.execute("UPDATE retro_posts SET state = 'skipped' WHERE state = 'queued' AND key NOT IN"
                  " (SELECT key FROM retro_posts WHERE state = 'queued' ORDER BY posted_at DESC LIMIT ?)", (MAX_QUEUED,))
    return queued


def next_queued(db_path: Path) -> sqlite3.Row | None:
    with db.closing(db.connect(db_path)) as c:
        return c.execute("SELECT * FROM retro_posts WHERE state = 'queued' ORDER BY posted_at LIMIT 1").fetchone()


def mark(db_path: Path, key: str, state: str | None = None, failed: bool = False) -> None:
    with db.closing(db.connect(db_path)) as c, db.transaction(c):
        if failed:
            c.execute("UPDATE retro_posts SET attempts = attempts + 1,"
                      " state = CASE WHEN attempts + 1 >= ? THEN 'failed' ELSE state END WHERE key = ?", (MAX_ATTEMPTS, key))
        else:
            c.execute("UPDATE retro_posts SET state = ? WHERE key = ?", (state, key))


def is_night(frame: dict, tz: str, at: datetime) -> bool:
    """The frame's night hours, from its hub settings (or the frame's own defaults), in the frame's time zone."""
    def parse(value, default):
        try:
            return dtime.fromisoformat(value) if isinstance(value, str) else default
        except ValueError:
            return default
    start, end = parse(frame.get("nightStart"), dtime(23, 0)), parse(frame.get("nightEnd"), dtime(7, 0))
    try:
        zone = ZoneInfo(tz)
    except Exception:
        zone = ZoneInfo("UTC")
    t = at.astimezone(zone).time()
    return (start <= t < end) if start <= end else (t >= start or t < end)


async def deliver(source: Source, db_path: Path, ingest: Callable[[bytes, str], Awaitable[None]]) -> bool:
    """Hands the oldest queued photo to the frame. True if one was delivered."""
    row = next_queued(db_path)
    if row is None:
        return False
    try:
        data = await asyncio.wait_for(asyncio.to_thread(source.image, row["storage_path"]), CALL_TIMEOUT)
        await ingest(data, row["friend_name"])
    except Exception as exc:
        log.warning("retro photo failed: %s", type(exc).__name__)
        mark(db_path, row["key"], failed=True)
        return False
    mark(db_path, row["key"], "shown")
    return True


async def worker(settings, db_path: Path, stop: asyncio.Event, ingest: Callable[[bytes, str], Awaitable[None]],
                 frame_settings: Callable[[], dict], source_factory=None, tick: float = 60.0) -> None:
    if not settings.retro_enabled:
        return
    source: Source | None = None
    next_fetch = next_delivery = 0.0
    last_alert: datetime | None = None
    while not stop.is_set():
        try:
            if source is None:
                source = (source_factory or SdkSource)(settings.retro_refresh_token)
            mono = time.monotonic()
            if mono >= next_fetch:
                next_fetch = mono + FETCH_EVERY.total_seconds()
                queued = await asyncio.wait_for(asyncio.to_thread(fetch, source, db_path, now()), CALL_TIMEOUT)
                if queued:
                    log.info("retro: %d new photo(s) queued", queued)
                last_alert = None
            if mono >= next_delivery and not is_night(frame_settings(), settings.frame_tz, now()):
                if await deliver(source, db_path, ingest):
                    next_delivery = mono + DELIVER_EVERY.total_seconds()
        except Exception as exc:
            # The exception text can quote Retro's responses; the type is enough to go on
            log.warning("retro worker error: %s", type(exc).__name__)
            source = None  # signs in again next time, in case the token was refreshed
            if last_alert is None or now() - last_alert > timedelta(hours=12):
                last_alert = now()
                await alert(settings, "athena: Retro not working",
                            "The hub couldn't read friends' Retro posts. The Retro sign-in may have expired: whoever set it up "
                            "can run scripts/retro_login.py again and update ATHENA_RETRO_REFRESH_TOKEN.")
        try:
            await asyncio.wait_for(stop.wait(), timeout=tick)
        except TimeoutError:
            pass
