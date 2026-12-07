"""Uploads originals to the Immich album in the background, with leases and backoff. A photo from someone who set
their own Immich API key goes to their account (and still into the household album); anyone else's uses the household key."""
import asyncio
import hashlib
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
# A photo whose sender's own key can't be read waits this long between looks. It never counts as an attempt.
KEY_WAIT = timedelta(minutes=15)
# A photo refused this often, while its sender's key worked for other photos in between, is itself the problem
MAX_KEY_REFUSALS = 3
# Alerts about waiting photos, while it lasts
ALERT_EVERY = timedelta(hours=12)
ALERT_RETRY = timedelta(minutes=15)
# A refused key is checked again this often, in case the refusal was a passing one
KEY_RECHECK = timedelta(hours=6)
# SQL (photos p LEFT JOIN people pe): waiting on someone's own key, not on Immich
WAITING_ON_KEY = ("(coalesce(p.last_error, '') IN ('personal_key_rejected', 'personal_key_unreadable')"
                  " OR (pe.immich_key_enc IS NOT NULL AND pe.immich_key_status IS 'rejected'))")
OLDEST_PENDING = ("SELECT min(p.received_at) FROM photos p LEFT JOIN people pe ON pe.id = p.person_id"
                  f" WHERE p.immich_status = 'pending' AND NOT {WAITING_ON_KEY}")


class Permanent(Exception):
    """An upload that retrying won't fix."""


class NoPermission(Permanent):
    """The album add was refused for want of permission."""


class PersonalKeyRejected(Exception):
    """Immich turned the sender's own key away (401/403, or no permission to add to the album). Their photos stay
    pending with backoff; never sent with the household key instead."""


class PersonalAccountFull(PersonalKeyRejected):
    """The sender's own Immich account is over its quota: handled like a refused key, but never held against the photo."""


class PersonalKeyUnreadable(Exception):
    """The sender's own Immich key can't be decrypted. Retried with backoff; never sent with the household key instead."""


def client_for(key: str, transport=None, timeout: float = 120) -> httpx.AsyncClient:
    """One client per API key, so a person's key never sits in a client shared with anyone else's uploads."""
    return httpx.AsyncClient(transport=transport, timeout=timeout, headers={"x-api-key": key, "Accept": "application/json",
                                                                            "User-Agent": "athena-hub/0.1"})


class KeyCheck(Exception):
    """Why a personal key was refused: invalid_key, album_not_shared, album_not_shared_as_editor or immich_unreachable."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


async def check_key(settings, key: str, transport=None) -> None:
    """A person's key must be a working Immich key whose user can add to the household album: its owner, or an
    editor of it (a viewer can see it but not add). Raises KeyCheck."""
    async with client_for(key, transport, timeout=10) as client:
        async def get(path: str, refused: str) -> dict:
            try:
                r = await client.get(f"{settings.immich_url}{path}")
            except httpx.HTTPError:
                raise KeyCheck("immich_unreachable") from None
            if r.status_code >= 500:
                raise KeyCheck("immich_unreachable")
            if r.status_code != 200:
                raise KeyCheck(refused)
            try:
                body = r.json()
            except ValueError:
                raise KeyCheck("immich_unreachable") from None
            if not isinstance(body, dict):
                raise KeyCheck("immich_unreachable")
            return body

        user = await get("/api/users/me", "invalid_key")
        album = await get(f"/api/albums/{settings.immich_album_id}", "album_not_shared")
    if not can_add(user.get("id"), album):
        raise KeyCheck("album_not_shared_as_editor")


def can_add(user_id, album: dict) -> bool:
    if not user_id:
        return False
    for member in album.get("albumUsers") or []:
        if isinstance(member, dict) and (member.get("user") or {}).get("id") == user_id and member.get("role") in ("owner", "editor"):
            return True
    # Immich before v3 names the owner outside albumUsers
    return user_id == (album.get("ownerId") or (album.get("owner") or {}).get("id"))


async def worker(settings, db_path: Path, stop: asyncio.Event) -> None:
    last_alert = last_key_alert = None
    while not stop.is_set():
        try:
            if settings.immich_enabled:
                await upload_pending(settings, db_path, stop=stop)
            last_alert = await maybe_alert(settings, db_path, last_alert)
            last_key_alert = await maybe_key_alert(settings, db_path, last_key_alert)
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
            # Photos of someone whose key Immich refused wait until it is replaced, removed or works again
            " AND (pe.immich_key_enc IS NULL OR pe.immich_key_status IS NOT 'rejected')"
            # A photo that got the key refused goes last, so if it is the photo's fault the others still get through
            " ORDER BY p.last_error IS 'personal_key_rejected', p.seq LIMIT 1", (t, t)).fetchone()
        if row:
            conn.execute("UPDATE photos SET lease_until = ? WHERE id = ?", (iso(now() + timedelta(minutes=5)), row["id"]))
        return row


def uploader_of(row) -> str:
    """Which key a photo goes up with: "household", or the sender's own key, named by their person id and a hash of
    the stored ciphertext (so replacing the key, even with the same one, counts as a different key)."""
    if not row["immich_key_enc"]:
        return "household"
    return f"person:{row['person_id']}:{hashlib.sha256(row['immich_key_enc'].encode()).hexdigest()[:16]}"


async def upload_pending(settings, db_path: Path, transport=None, stop: asyncio.Event | None = None) -> None:
    await recheck_keys(settings, db_path, transport)
    async with client_for(settings.immich_upload_key, transport) as household:
        while (stop is None or not stop.is_set()) and (row := claim(db_path)) is not None:
            uploader = uploader_of(row)
            asset_id = row["immich_asset_id"]
            # Uploaded with another key than the current one (removed or replaced since): that key may no longer be
            # able to add it to the album, so upload again as whoever sends it now. Rows from before this was recorded
            # were all uploaded with the household key.
            if asset_id and (row["immich_uploader"] or "household") != uploader:
                asset_id = None
                with db.closing(db.connect(db_path)) as conn:
                    conn.execute("UPDATE photos SET immich_asset_id=NULL, immich_uploader=NULL WHERE id=?", (row["id"],))
            try:
                if row["immich_key_enc"]:
                    # Their own account: upload and album add both as them, in a client of its own
                    try:
                        key = secretbox.decrypt(settings.secrets_key, row["immich_key_enc"])
                    except secretbox.Unreadable:
                        raise PersonalKeyUnreadable() from None
                    async with client_for(key, transport) as personal:
                        asset_id = await send_as_person(personal, settings, db_path, row, asset_id, uploader)
                else:
                    asset_id = await send(household, settings, db_path, row, asset_id, uploader)
                with db.closing(db.connect(db_path)) as conn:
                    conn.execute("UPDATE photos SET immich_status='uploaded', immich_asset_id=?, uploaded_at=?, lease_until=NULL,"
                                 " last_error=NULL WHERE id=?", (asset_id, iso(now()), row["id"]))
                log.info(json.dumps({"event": "immich_uploaded", "photo": row["id"]}))
            except Exception as exc:
                if isinstance(exc, (PersonalKeyRejected, PersonalKeyUnreadable)):
                    # Nothing wrong with the photo: it waits for the key, and this doesn't count towards giving up on it
                    key_failed(db_path, row, exc)
                    continue
                attempts = row["attempts"] + 1
                status = getattr(getattr(exc, "response", None), "status_code", None)
                code = status or type(exc).__name__
                # 4xx other than timeouts and rate limits, a missing file, or too many tries: give up on this photo
                refused = isinstance(exc, (Permanent, FileNotFoundError)) or (status and 400 <= status < 500 and status not in (408, 429))
                permanent = refused or attempts >= MAX_ATTEMPTS
                with db.closing(db.connect(db_path)) as conn:
                    conn.execute("UPDATE photos SET attempts=?, next_attempt_at=?, lease_until=NULL, last_error=?, immich_status=?, failed_at=? WHERE id=?",
                                 (attempts, iso(now() + timedelta(seconds=BACKOFF[min(attempts, len(BACKOFF)) - 1])), str(code)[:40],
                                  "failed" if permanent else "pending", iso(now()) if permanent else None, row["id"]))
                    if permanent and row["immich_key_enc"]:
                        # So that changing the key can tell whose refusal it was
                        conn.execute("UPDATE photos SET immich_uploader=? WHERE id=?", (uploader, row["id"]))
                log.warning(json.dumps({"event": "immich_failed", "photo": row["id"], "error": str(code)[:40], "permanent": bool(permanent)}))
                # One person's account refusing a photo says nothing about anyone else's; anything else may be Immich itself
                if not (row["immich_key_enc"] and refused):
                    return


def key_failed(db_path: Path, row, exc: Exception) -> None:
    """The sender's own key was refused or can't be read. Their photos wait, unless it is this one photo's fault."""
    rejected = isinstance(exc, PersonalKeyRejected)
    code = "personal_key_rejected" if rejected else "personal_key_unreadable"
    failed = False
    t = iso(now())
    with db.closing(db.connect(db_path)) as conn, db.transaction(conn):
        conn.execute("UPDATE photos SET next_attempt_at=?, lease_until=NULL, last_error=? WHERE id=?",
                     (iso(now() + KEY_WAIT), code, row["id"]))
        if rejected:
            # The album add may have failed because the asset was deleted since, so the next try starts from the upload
            conn.execute("UPDATE photos SET immich_asset_id=NULL, immich_uploader=NULL WHERE id=?", (row["id"],))
            # A key saved or removed while this was in flight starts afresh
            if conn.execute("SELECT 1 FROM people WHERE id = ? AND immich_key_enc = ?", (row["person_id"], row["immich_key_enc"])).fetchone():
                # It only counts against the photo again if the same key got another photo through in between. Passing
                # check_key isn't enough: a key without upload permission passes every time.
                full = isinstance(exc, PersonalAccountFull)
                counts = not full and (row["key_refused_at"] is None or conn.execute(
                    "SELECT 1 FROM photos WHERE immich_uploader = ? AND immich_status = 'uploaded' AND uploaded_at > ? LIMIT 1",
                    (uploader_of(row), row["key_refused_at"])).fetchone() is not None)
                refusals = row["key_refusals"] + counts
                failed = counts and refusals >= MAX_KEY_REFUSALS
                conn.execute("UPDATE photos SET key_refusals=?, key_refused_at=?, immich_status=?, failed_at=? WHERE id=?",
                             (refusals, row["key_refused_at"] if full else t, "failed" if failed else "pending", t if failed else None, row["id"]))
                if not failed:
                    conn.execute("UPDATE people SET immich_key_status = 'rejected', immich_key_checked_at = ? WHERE id = ?",
                                 (t, row["person_id"]))
    log.warning(json.dumps({"event": "immich_failed", "photo": row["id"], "error": code, "permanent": failed}))


async def recheck_keys(settings, db_path: Path, transport=None) -> None:
    """Tries refused keys again every few hours: a 401 or 403 can come from a proxy, or the album be shared again."""
    with db.closing(db.connect(db_path)) as conn:
        people = conn.execute("SELECT id, immich_key_enc FROM people WHERE immich_key_status = 'rejected' AND immich_key_enc IS NOT NULL"
                              " AND (immich_key_checked_at IS NULL OR immich_key_checked_at <= ?)", (iso(now() - KEY_RECHECK),)).fetchall()
    for person in people:
        with db.closing(db.connect(db_path)) as conn:
            conn.execute("UPDATE people SET immich_key_checked_at = ? WHERE id = ?", (iso(now()), person["id"]))
        try:
            await check_key(settings, secretbox.decrypt(settings.secrets_key, person["immich_key_enc"]), transport)
        except Exception as exc:
            log.info(json.dumps({"event": "immich_key_recheck", "person": person["id"], "error": getattr(exc, "code", type(exc).__name__)}))
            continue
        with db.closing(db.connect(db_path)) as conn, db.transaction(conn):
            if conn.execute("UPDATE people SET immich_key_status = NULL WHERE id = ? AND immich_key_enc = ?",
                            (person["id"], person["immich_key_enc"])).rowcount:
                conn.execute("UPDATE photos SET next_attempt_at = NULL, attempts = 0 WHERE person_id = ? AND immich_status = 'pending'",
                             (person["id"],))


async def send(client, settings, db_path: Path, row, asset_id: str | None, uploader: str) -> str:
    asset_id = asset_id or await upload(client, settings, db_path, row, uploader)
    await add_to_album(client, settings, asset_id)
    return asset_id


def over_quota(response: httpx.Response) -> bool:
    """Immich's 400 {"message": "Quota has been exceeded!"}."""
    try:
        return "quota" in str(response.json()["message"]).lower()
    except (ValueError, KeyError, TypeError):
        return False


async def send_as_person(client, settings, db_path: Path, row, asset_id: str | None, uploader: str) -> str:
    """send(), telling a refusal of the person's key or account apart from a problem with the photo."""
    try:
        asset_id = asset_id or await upload(client, settings, db_path, row, uploader)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403):
            raise PersonalKeyRejected() from None
        if exc.response.status_code == 400 and over_quota(exc.response):
            raise PersonalAccountFull() from None
        raise
    try:
        await add_to_album(client, settings, asset_id)
    except NoPermission:
        raise PersonalKeyRejected() from None
    except httpx.HTTPStatusError as exc:
        # Immich answers 400 ("not found or no access") when the album isn't shared with them, or only to view
        if exc.response.status_code in (400, 401, 403):
            raise PersonalKeyRejected() from None
        raise
    return asset_id


async def upload(client, settings, db_path: Path, row, uploader: str) -> str:
    path = Path(row["original_path"])
    stamp = row["taken_at"] or row["received_at"]
    files = {"assetData": (f"{row['id']}{path.suffix}", path.read_bytes(), row["mime"])}
    data = {"fileCreatedAt": stamp, "fileModifiedAt": stamp, "filename": f"athena-{row['id']}{path.suffix}"}
    r = await client.post(f"{settings.immich_url}/api/assets", files=files, data=data)
    r.raise_for_status()
    asset_id = r.json()["id"]  # status is "created" or "duplicate"; both are fine
    # Remember the asset (and whose key it went up with) straight away, so a failed album add doesn't upload it twice
    with db.closing(db.connect(db_path)) as conn:
        conn.execute("UPDATE photos SET immich_asset_id=?, immich_uploader=? WHERE id=?", (asset_id, uploader, row["id"]))
    return asset_id


async def add_to_album(client, settings, asset_id: str) -> None:
    r = await client.put(f"{settings.immich_url}/api/albums/{settings.immich_album_id}/assets", json={"ids": [asset_id]})
    r.raise_for_status()
    result = r.json()
    if result and not result[0].get("success") and result[0].get("error") != "duplicate":
        error = result[0].get("error")
        if error == "no_permission":
            raise NoPermission("album add: no_permission")
        raise Permanent(f"album add: {error}")


async def maybe_alert(settings, db_path: Path, last_alert):
    with db.closing(db.connect(db_path)) as conn:
        # Not photos waiting on someone's own key: Immich is fine, and maybe_key_alert covers those
        oldest = conn.execute(OLDEST_PENDING).fetchone()[0]
    if not oldest or (now() - datetime.fromisoformat(oldest)) < timedelta(hours=1):
        return last_alert
    if last_alert and now() - last_alert < ALERT_EVERY:
        return last_alert
    await alert(settings, "athena: photos not reaching Immich", "Photos have been waiting over an hour to upload to the album.")
    return now()


async def maybe_key_alert(settings, db_path: Path, last_alert):
    """While photos wait on someone's own key, says so every 12 hours. A send that failed is tried again sooner."""
    if last_alert and now() - last_alert < ALERT_EVERY:
        return last_alert
    with db.closing(db.connect(db_path)) as conn:
        waiting = conn.execute("SELECT 1 FROM photos p LEFT JOIN people pe ON pe.id = p.person_id"
                               f" WHERE p.immich_status = 'pending' AND {WAITING_ON_KEY} LIMIT 1").fetchone()
    if not waiting:
        return last_alert
    sent = await alert(settings, "athena: photos waiting on a personal Immich key",
                       "Someone's own Immich key stopped working. Their photos wait until they set a new key or remove it.")
    return now() if sent else now() - ALERT_EVERY + ALERT_RETRY


def cleanup(settings, db_path: Path) -> None:
    """Retention: originals 24 h after upload (7 days after an upload fails for good), display copies beyond
    the newest 50, feedback 30 days after it was handled, calendars from phones that stopped syncing a week ago,
    and dead browser sessions, passkey challenges and link codes."""
    tmp = Path(settings.data_dir) / "tmp"
    if tmp.exists():
        for f in tmp.iterdir():
            if f.stat().st_mtime < now().timestamp() - 3600:
                f.unlink(missing_ok=True)
    with db.closing(db.connect(db_path)) as conn:
        for row in conn.execute("SELECT id, original_path FROM photos WHERE immich_status='failed' AND original_path IS NOT NULL"
                                " AND coalesce(failed_at, received_at) < ?", (iso(now() - timedelta(days=7)),)).fetchall():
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
        # Kept a day past expiry: the hourly cap on making them counts recent ones
        conn.execute("DELETE FROM link_codes WHERE expires_at < ?", (iso(now() - timedelta(days=1)),))
        cutoff = iso(now() - timedelta(hours=24))
        for row in conn.execute("SELECT id, original_path FROM photos WHERE immich_status='uploaded' AND original_path IS NOT NULL"
                                " AND uploaded_at < ?", (cutoff,)).fetchall():
            Path(row["original_path"]).unlink(missing_ok=True)
            conn.execute("UPDATE photos SET original_path=NULL WHERE id=?", (row["id"],))
        for row in conn.execute("SELECT id, display_path FROM photos WHERE display_path IS NOT NULL ORDER BY seq DESC LIMIT -1 OFFSET ?",
                                (settings.keep_display,)).fetchall():
            Path(row["display_path"]).unlink(missing_ok=True)
            conn.execute("UPDATE photos SET display_path=NULL WHERE id=?", (row["id"],))
