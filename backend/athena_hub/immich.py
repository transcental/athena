"""Uploads originals to the Immich album in the background, with leases and backoff."""
import asyncio
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from . import db
from .auth import iso, now
from .notify import alert

log = logging.getLogger("athena.immich")
BACKOFF = [5, 15, 60, 300, 900]


async def worker(settings, db_path: Path, stop: asyncio.Event) -> None:
    last_alert = None
    while not stop.is_set():
        try:
            if settings.immich_enabled:
                await upload_pending(settings, db_path)
            last_alert = await maybe_alert(settings, db_path, last_alert)
            cleanup(settings, db_path)
        except Exception as exc:
            log.warning("immich worker error: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=5)
        except TimeoutError:
            pass


def claim(db_path: Path):
    with db.closing(db.connect(db_path)) as conn, db.transaction(conn):
        t = iso(now())
        row = conn.execute(
            "SELECT * FROM photos WHERE immich_status = 'pending' AND original_path IS NOT NULL"
            " AND (next_attempt_at IS NULL OR next_attempt_at <= ?) AND (lease_until IS NULL OR lease_until < ?)"
            " ORDER BY seq LIMIT 1", (t, t)).fetchone()
        if row:
            conn.execute("UPDATE photos SET lease_until = ? WHERE id = ?", (iso(now() + timedelta(minutes=5)), row["id"]))
        return row


async def upload_pending(settings, db_path: Path, transport=None) -> None:
    async with httpx.AsyncClient(transport=transport, timeout=120, headers={"x-api-key": settings.immich_upload_key, "Accept": "application/json",
                                                       "User-Agent": "athena-hub/0.1"}) as client:
        while (row := claim(db_path)) is not None:
            try:
                asset_id = row["immich_asset_id"] or await upload(client, settings, db_path, row)
                await add_to_album(client, settings, asset_id)
                with db.closing(db.connect(db_path)) as conn:
                    conn.execute("UPDATE photos SET immich_status='uploaded', immich_asset_id=?, uploaded_at=?, lease_until=NULL,"
                                 " last_error=NULL WHERE id=?", (asset_id, iso(now()), row["id"]))
                log.info(json.dumps({"event": "immich_uploaded", "photo": row["id"]}))
            except Exception as exc:
                attempts = row["attempts"] + 1
                code = getattr(getattr(exc, "response", None), "status_code", None) or type(exc).__name__
                with db.closing(db.connect(db_path)) as conn:
                    conn.execute("UPDATE photos SET attempts=?, next_attempt_at=?, lease_until=NULL, last_error=? WHERE id=?",
                                 (attempts, iso(now() + timedelta(seconds=BACKOFF[min(attempts, len(BACKOFF)) - 1])), str(code)[:40], row["id"]))
                log.warning(json.dumps({"event": "immich_failed", "photo": row["id"], "error": str(code)[:40]}))
                return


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
        raise RuntimeError(f"album add: {result[0].get('error')}")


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
    """Originals go 24 h after upload; display copies beyond the newest 50 go too."""
    with db.closing(db.connect(db_path)) as conn:
        cutoff = iso(now() - timedelta(hours=24))
        for row in conn.execute("SELECT id, original_path FROM photos WHERE immich_status='uploaded' AND original_path IS NOT NULL"
                                " AND uploaded_at < ?", (cutoff,)).fetchall():
            Path(row["original_path"]).unlink(missing_ok=True)
            conn.execute("UPDATE photos SET original_path=NULL WHERE id=?", (row["id"],))
        for row in conn.execute("SELECT id, display_path FROM photos WHERE display_path IS NOT NULL ORDER BY seq DESC LIMIT -1 OFFSET ?",
                                (settings.keep_display,)).fetchall():
            Path(row["display_path"]).unlink(missing_ok=True)
            conn.execute("UPDATE photos SET display_path=NULL WHERE id=?", (row["id"],))
