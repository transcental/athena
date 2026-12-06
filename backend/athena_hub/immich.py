"""Uploads originals to the Immich album in the background, with leases and backoff. A photo from someone who set
their own Immich API key goes to their account (and still into the household album); anyone else's uses the household key."""
import asyncio
import json
import logging
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from . import db, secretbox
from .auth import iso, now
from .notify import alert

log = logging.getLogger("athena.immich")
BACKOFF = [5, 15, 60, 300, 900]
MAX_ATTEMPTS = 20


class Permanent(Exception):
    """An upload that retrying won't fix."""


class PersonalKeyUnreadable(Exception):
    """The sender's own Immich key can't be decrypted. Retried with backoff; never sent with the household key instead."""


def client_for(key: str, transport=None, timeout: float = 120) -> httpx.AsyncClient:
    """One client per API key, so a person's key never sits in a client shared with anyone else's uploads."""
    return httpx.AsyncClient(transport=transport, timeout=timeout, headers={"x-api-key": key, "Accept": "application/json",
                                                                            "User-Agent": "athena-hub/0.1"})


class KeyCheck(Exception):
    """Why a personal key was refused: invalid_key, album_not_shared or immich_unreachable."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


async def check_key(settings, key: str, transport=None) -> None:
    """A person's key must be a working Immich key that can see the household album. Raises KeyCheck."""
    async with client_for(key, transport, timeout=10) as client:
        for path, refused in (("/api/users/me", "invalid_key"),
                              (f"/api/albums/{settings.immich_album_id}?withoutAssets=true", "album_not_shared")):
            try:
                r = await client.get(f"{settings.immich_url}{path}")
            except httpx.HTTPError:
                raise KeyCheck("immich_unreachable") from None
            if r.status_code >= 500:
                raise KeyCheck("immich_unreachable")
            if r.status_code != 200:
                raise KeyCheck(refused)


async def worker(settings, db_path: Path, stop: asyncio.Event) -> None:
    last_alert = None
    while not stop.is_set():
        try:
            if settings.immich_enabled:
                await upload_pending(settings, db_path, stop=stop)
            last_alert = await maybe_alert(settings, db_path, last_alert)
            cleanup(settings, db_path)
        except sqlite3.OperationalError as exc:
            # "database is locked", "disk I/O error" and the like: the message says which, and holds nothing secret
            log.warning("immich worker error: OperationalError: %s", str(exc)[:200])
        except Exception as exc:
            log.warning("immich worker error: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=5)
        except TimeoutError:
            pass


def claim(db_path: Path):
    with db.closing(db.connect(db_path)) as conn, db.transaction(conn):
        t = iso(now())
        # The sender's own encrypted key comes along, if they set one
        row = conn.execute(
            "SELECT p.*, pe.immich_key_enc FROM photos p LEFT JOIN people pe ON pe.id = p.person_id"
            " WHERE p.immich_status = 'pending' AND p.original_path IS NOT NULL"
            " AND (p.next_attempt_at IS NULL OR p.next_attempt_at <= ?) AND (p.lease_until IS NULL OR p.lease_until < ?)"
            " ORDER BY p.seq LIMIT 1", (t, t)).fetchone()
        if row:
            conn.execute("UPDATE photos SET lease_until = ? WHERE id = ?", (iso(now() + timedelta(minutes=5)), row["id"]))
        return row


async def upload_pending(settings, db_path: Path, transport=None, stop: asyncio.Event | None = None) -> None:
    async with client_for(settings.immich_upload_key, transport) as household:
        while (stop is None or not stop.is_set()) and (row := claim(db_path)) is not None:
            try:
                if row["immich_key_enc"]:
                    # Their own account: upload and album add both as them, in a client of its own
                    try:
                        key = secretbox.decrypt(settings.secrets_key, row["immich_key_enc"])
                    except secretbox.Unreadable:
                        raise PersonalKeyUnreadable() from None
                    async with client_for(key, transport) as personal:
                        asset_id = await send(personal, settings, db_path, row)
                else:
                    asset_id = await send(household, settings, db_path, row)
                with db.closing(db.connect(db_path)) as conn:
                    conn.execute("UPDATE photos SET immich_status='uploaded', immich_asset_id=?, uploaded_at=?, lease_until=NULL,"
                                 " last_error=NULL WHERE id=?", (asset_id, iso(now()), row["id"]))
                log.info(json.dumps({"event": "immich_uploaded", "photo": row["id"]}))
            except Exception as exc:
                attempts = row["attempts"] + 1
                status = getattr(getattr(exc, "response", None), "status_code", None)
                code = "personal_key_unreadable" if isinstance(exc, PersonalKeyUnreadable) else (status or type(exc).__name__)
                # 4xx other than timeouts and rate limits, a missing file, or too many tries: give up on this photo
                permanent = (isinstance(exc, (Permanent, FileNotFoundError)) or (status and 400 <= status < 500 and status not in (408, 429))
                             or attempts >= MAX_ATTEMPTS)
                with db.closing(db.connect(db_path)) as conn:
                    conn.execute("UPDATE photos SET attempts=?, next_attempt_at=?, lease_until=NULL, last_error=?, immich_status=? WHERE id=?",
                                 (attempts, iso(now() + timedelta(seconds=BACKOFF[min(attempts, len(BACKOFF)) - 1])), str(code)[:40],
                                  "failed" if permanent else "pending", row["id"]))
                log.warning(json.dumps({"event": "immich_failed", "photo": row["id"], "error": str(code)[:40], "permanent": bool(permanent)}))
                return


async def send(client, settings, db_path: Path, row) -> str:
    asset_id = row["immich_asset_id"] or await upload(client, settings, db_path, row)
    await add_to_album(client, settings, asset_id)
    return asset_id


async def upload(client, settings, db_path: Path, row) -> str:
    path = Path(row["original_path"])
    stamp = row["taken_at"] or row["received_at"]
    files = {"assetData": (f"{row['id']}{path.suffix}", path.read_bytes(), row["mime"])}
    data = {"fileCreatedAt": stamp, "fileModifiedAt": stamp, "filename": f"athena-{row['id']}{path.suffix}"}
    r = await client.post(f"{settings.immich_url}/api/assets", files=files, data=data)
    r.raise_for_status()
    asset_id = r.json()["id"]  # status is "created" or "duplicate"; both are fine
    # Remember the asset straight away so a failed album add doesn't upload it twice
    with db.closing(db.connect(db_path)) as conn:
        conn.execute("UPDATE photos SET immich_asset_id=? WHERE id=?", (asset_id, row["id"]))
    return asset_id


async def add_to_album(client, settings, asset_id: str) -> None:
    r = await client.put(f"{settings.immich_url}/api/albums/{settings.immich_album_id}/assets", json={"ids": [asset_id]})
    r.raise_for_status()
    result = r.json()
    if result and not result[0].get("success") and result[0].get("error") != "duplicate":
        raise Permanent(f"album add: {result[0].get('error')}")


async def maybe_alert(settings, db_path: Path, last_alert):
    with db.closing(db.connect(db_path)) as conn:
        oldest = conn.execute("SELECT min(received_at) FROM photos WHERE immich_status='pending'").fetchone()[0]
    if not oldest or (now() - datetime.fromisoformat(oldest)) < timedelta(hours=1):
        return last_alert
    if last_alert and now() - last_alert < timedelta(hours=12):
        return last_alert
    await alert(settings, "athena: photos not reaching Immich", "Photos have been waiting over an hour to upload to the album.")
    return now()


def cleanup(settings, db_path: Path) -> None:
    """Retention: originals 24 h after upload (7 days if the upload failed for good), display copies beyond
    the newest 50, feedback 30 days after it was handled, calendars from phones that stopped syncing a week ago,
    and dead browser sessions and passkey challenges."""
    tmp = Path(settings.data_dir) / "tmp"
    if tmp.exists():
        for f in tmp.iterdir():
            if f.stat().st_mtime < now().timestamp() - 3600:
                f.unlink(missing_ok=True)
    with db.closing(db.connect(db_path)) as conn:
        for row in conn.execute("SELECT id, original_path FROM photos WHERE immich_status='failed' AND original_path IS NOT NULL"
                                " AND received_at < ?", (iso(now() - timedelta(days=7)),)).fetchall():
            Path(row["original_path"]).unlink(missing_ok=True)
            conn.execute("UPDATE photos SET original_path=NULL WHERE id=?", (row["id"],))
        for row in conn.execute("SELECT id, screenshot_path FROM feedback WHERE acked_at < ? AND (text IS NOT NULL OR screenshot_path IS NOT NULL)",
                                (iso(now() - timedelta(days=30)),)).fetchall():
            if row["screenshot_path"]:
                Path(row["screenshot_path"]).unlink(missing_ok=True)
            conn.execute("UPDATE feedback SET text=NULL, screenshot_path=NULL WHERE id=?", (row["id"],))
        conn.execute("DELETE FROM calendars WHERE last_synced_at < ?", (iso(now() - timedelta(days=7)),))
        conn.execute("DELETE FROM frame_events WHERE at < ?", (iso(now() - timedelta(days=1)),))
        conn.execute("DELETE FROM sessions WHERE expires_at < ? OR revoked_at < ?", (iso(now()), iso(now() - timedelta(days=1))))
        conn.execute("DELETE FROM webauthn_challenges WHERE expires_at < ?", (iso(now()),))
        cutoff = iso(now() - timedelta(hours=24))
        for row in conn.execute("SELECT id, original_path FROM photos WHERE immich_status='uploaded' AND original_path IS NOT NULL"
                                " AND uploaded_at < ?", (cutoff,)).fetchall():
            Path(row["original_path"]).unlink(missing_ok=True)
            conn.execute("UPDATE photos SET original_path=NULL WHERE id=?", (row["id"],))
        for row in conn.execute("SELECT id, display_path FROM photos WHERE display_path IS NOT NULL ORDER BY seq DESC LIMIT -1 OFFSET ?",
                                (settings.keep_display,)).fetchall():
            Path(row["display_path"]).unlink(missing_ok=True)
            conn.execute("UPDATE photos SET display_path=NULL WHERE id=?", (row["id"],))
