"""Friends' Retro posts on the frame.

Retro has no public API or feed, so this uses retro-sdk (unofficial, pinned in pyproject.toml) with one person's
Retro sign-in. That person signs in on their own machine with scripts/retro_login.py and puts the refresh token in
ATHENA_RETRO_REFRESH_TOKEN themselves: the hub only reads it from the environment, and never stores, logs or returns
it. The token can do anything that person can do on Retro, so only read calls are made with it.

The SDK runs in a short-lived child process (retro_child.py) that gets the token and nothing else from the hub:
its calls have no timeouts and it pulls in gRPC, so a stuck or misbehaving call is killed rather than left to hold
up the hub, its other workers or a shutdown.

Photos from friends who gave that person their key are queued as they appear (videos skipped), then handed to the
frame one at a time, at most one every DELIVER_EVERY and never in the night hours from the hub's frame settings,
as "From <name> on Retro". They don't go to the Immich album; the hub keeps only a short-lived display copy.
"""
import asyncio
import contextlib
import json
import logging
import os
import sqlite3
import sys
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
RETRY_EVERY = timedelta(minutes=5)
DELIVER_EVERY = timedelta(minutes=5)
# The first fetch only queues recent posts, so turning this on doesn't replay months of photos
FIRST_WINDOW = timedelta(days=3)
# After the first run, a post older than this is news to nobody: it's recorded but not shown. That matters because
# a quiet friend's "latest two weeks" can be months old.
STALE = timedelta(days=14)
# Seen rows are forgotten this long after they were last fetched; a post fetched again is re-recorded, still stale
KEEP_SEEN = timedelta(days=60)
# The child's exit code for a photo that's gone (403/404) or too large: that post's problem, not Retro's
EXIT_UNAVAILABLE = 4
# This many different posts unavailable in a row is Retro's doing (storage rules, a renamed bucket), not theirs
UNAVAILABLE_IN_A_ROW = 3
MAX_QUEUED = 30
MAX_ATTEMPTS = 3
FETCH_TIMEOUT = 300
IMAGE_TIMEOUT = 120
MAX_IMAGE_BYTES = 40 * 1024 * 1024
MAX_NAME = 40
ALERT_AFTER = 2
ALERT_EVERY = timedelta(hours=12)


class SourceError(Exception):
    """Retro couldn't be reached or read: worth retrying later, not a reason to give up on a post."""


class PostUnavailable(ValueError):
    """This one photo can't be had (deleted, key taken back, too large): counts toward giving up on it."""


@dataclass(frozen=True)
class Post:
    key: str           # "<friend uid>/<week>/<media id>", stable across fetches
    storage_path: str  # Firebase Storage path of the photo
    posted_at: float   # unix seconds


class Source(Protocol):
    async def fetch(self) -> list[tuple[Post, str]]: ...   # (post, "<name> on Retro") for every friend's recent photo
    async def image(self, storage_path: str) -> bytes: ...


def photo_posts(uid: str, week: str, items: list[dict]) -> list[Post]:
    """The photos among one friend's media items for a week: no videos, nothing without a stored file."""
    out = []
    for item in items:
        cloud_id = item.get("cloudId") or ""
        if (item.get("videoDurationSeconds") or 0) > 0 or item.get("videoURL") or not cloud_id or "/" in cloud_id:
            continue
        posted = float(item.get("uploadedAt") or item.get("createdAt") or 0)
        if posted > 1e11:  # milliseconds, not seconds
            posted /= 1000
        out.append(Post(f"{uid}/{week}/{item.get('id') or cloud_id}", f"media/{uid}/{week}/{cloud_id}", float(posted)))
    return out


def display_name(user: dict | None) -> str:
    name = ((user or {}).get("fullName") or (user or {}).get("username") or "A friend").strip()
    name = "".join(ch for ch in name if ch.isprintable())[:MAX_NAME].strip() or "A friend"
    return f"{name} on Retro"


class ChildSource:
    """Runs `python -m athena_hub.retro_child` for each call, killed on a timeout or when the hub stops."""

    def __init__(self, refresh_token: str, stop: asyncio.Event, command: list[str] | None = None):
        self._env = {"ATHENA_RETRO_REFRESH_TOKEN": refresh_token, "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                     "PYTHONDONTWRITEBYTECODE": "1"}
        self._stop = stop
        self._cwd = str(Path(__file__).resolve().parent.parent)
        self._command = command or [sys.executable, "-m", "athena_hub.retro_child"]

    async def _run(self, args: list[str], timeout: float) -> bytes:
        proc = await asyncio.create_subprocess_exec(
            *self._command, *args, cwd=self._cwd, env=self._env,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            # The SDK prints Retro's error responses; they stay out of the hub's logs
            stderr=asyncio.subprocess.DEVNULL)
        output = asyncio.ensure_future(proc.communicate())
        stopped = asyncio.ensure_future(self._stop.wait())
        try:
            done, _ = await asyncio.wait({output, stopped}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            # Cancelled: never leave a child holding the token behind
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            output.cancel()
            raise
        finally:
            stopped.cancel()
        if output not in done:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await output
            raise SourceError("stopped" if self._stop.is_set() else "timeout")
        out, _ = output.result()
        if proc.returncode == EXIT_UNAVAILABLE:
            raise PostUnavailable("unavailable")
        if proc.returncode != 0:
            raise SourceError(f"exit {proc.returncode}")
        return out

    async def fetch(self) -> list[tuple[Post, str]]:
        try:
            data = json.loads(await self._run(["fetch"], FETCH_TIMEOUT))
            return [(Post(str(p["key"]), str(p["storagePath"]), float(p["postedAt"])), str(p["name"])) for p in data["posts"]]
        except (ValueError, KeyError, TypeError) as exc:
            raise SourceError(f"bad output: {type(exc).__name__}") from None

    async def image(self, storage_path: str) -> bytes:
        data = await self._run(["image", storage_path], IMAGE_TIMEOUT)
        if not data or len(data) > MAX_IMAGE_BYTES:
            raise PostUnavailable("bad image size")
        return data


def queue_posts(db_path: Path, found: list[tuple[Post, str]], at: datetime) -> int:
    """Queues friends' new photos and forgets long-past ones. Returns how many were queued."""
    queued = 0
    with db.closing(db.connect(db_path)) as c, db.transaction(c):
        # Recorded once, so the "first run" doesn't come round again after old rows are pruned
        first = c.execute("SELECT 1 FROM settings WHERE key = 'retro'").fetchone() is None
        if first:
            c.execute("INSERT INTO settings (key, value, updated_at) VALUES ('retro', ?, ?)",
                      (json.dumps({"started": iso(at)}), iso(at)))
        cutoff = (at - (FIRST_WINDOW if first else STALE)).timestamp()
        for post, name in found:
            # A post without a time counts from when it was first seen
            posted_at = post.posted_at if post.posted_at > 0 else at.timestamp()
            state = "skipped" if posted_at < cutoff else "queued"
            # Seen again: keep it remembered (and so never re-queued) while Retro still lists it
            c.execute("UPDATE retro_posts SET seen_at = ? WHERE key = ?", (iso(at), post.key))
            cur = c.execute("INSERT INTO retro_posts (key, friend_name, storage_path, posted_at, state, seen_at)"
                            " VALUES (?,?,?,?,?,?) ON CONFLICT (key) DO NOTHING",
                            (post.key, name[:MAX_NAME + 10], post.storage_path, posted_at, state, iso(at)))
            queued += cur.rowcount if state == "queued" else 0
        # A long backlog (a friend posted a whole album): keep the newest
        c.execute("UPDATE retro_posts SET state = 'skipped' WHERE state = 'queued' AND key NOT IN"
                  " (SELECT key FROM retro_posts WHERE state = 'queued' ORDER BY posted_at DESC LIMIT ?)", (MAX_QUEUED,))
        c.execute("DELETE FROM retro_posts WHERE state != 'queued' AND seen_at < ?", (iso(at - KEEP_SEEN),))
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
    """The frame's night hours, from its hub settings (or the frame's own defaults), in ATHENA_FRAME_TZ."""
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


async def deliver(source: Source, db_path: Path, ingest: Callable[[bytes, str], Awaitable[None]],
                  unavailable: set[str] | None = None) -> bool | None:
    """Hands the oldest queued photo to the frame: True if delivered, False if that photo was unusable, None if
    nothing was queued. Trouble reaching Retro or on the hub's side is raised, so the photo stays queued.
    [unavailable] collects posts found unavailable since the last delivery, to tell one gone post from Retro-wide trouble."""
    row = await asyncio.to_thread(next_queued, db_path)
    if row is None:
        return None
    try:
        await ingest(await source.image(row["storage_path"]), row["friend_name"])
    except PostUnavailable:
        if unavailable is not None:
            unavailable.add(row["key"])
            if len(unavailable) >= UNAVAILABLE_IN_A_ROW:
                raise SourceError("many posts unavailable") from None
        log.warning("retro photo unavailable")
        await asyncio.to_thread(mark, db_path, row["key"], failed=True)
        return False
    except ValueError as exc:
        # The photo itself: gone, too large, or not an image we can read
        log.warning("retro photo unusable: %s", str(exc)[:80])
        await asyncio.to_thread(mark, db_path, row["key"], failed=True)
        return False
    await asyncio.to_thread(mark, db_path, row["key"], "shown")
    if unavailable is not None:
        unavailable.clear()
    return True


async def worker(settings, db_path: Path, stop: asyncio.Event, ingest: Callable[[bytes, str], Awaitable[None]],
                 frame_settings: Callable[[], dict], source_factory=None, tick: float = 60.0) -> None:
    if not settings.retro_enabled:
        return
    source: Source = (source_factory or ChildSource)(settings.retro_refresh_token, stop)
    next_fetch = next_delivery = 0.0
    failures = 0
    unavailable: set[str] = set()
    last_alert: datetime | None = None
    while not stop.is_set():
        mono = time.monotonic()
        try:
            if mono >= next_fetch:
                next_fetch = mono + RETRY_EVERY.total_seconds()
                queued = await asyncio.to_thread(queue_posts, db_path, await source.fetch(), now())
                next_fetch = mono + FETCH_EVERY.total_seconds()
                if queued:
                    log.info("retro: %d new photo(s) queued", queued)
                failures = 0
            if mono >= next_delivery and not is_night(await asyncio.to_thread(frame_settings), settings.frame_tz, now()):
                if await deliver(source, db_path, ingest, unavailable) is not None:
                    next_delivery = mono + DELIVER_EVERY.total_seconds()
        except Exception as exc:
            if stop.is_set():
                break
            # The exception text can quote Retro's responses; the type is enough to go on
            log.warning("retro worker error: %s", type(exc).__name__)
            next_delivery = max(next_delivery, mono + RETRY_EVERY.total_seconds())
            failures += 1
            if failures >= ALERT_AFTER and (last_alert is None or now() - last_alert > ALERT_EVERY):
                last_alert = now()
                await alert(settings, "athena: Retro not working",
                            f"The hub couldn't read friends' Retro posts for a while ({type(exc).__name__}). If it keeps "
                            "happening the Retro sign-in may have expired: whoever set it up can run scripts/retro_login.py "
                            "again and update ATHENA_RETRO_REFRESH_TOKEN.")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=tick)
