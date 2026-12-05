"""HTTP API for phones, visitors, the frame, the Quick Share receiver and the feedback agent."""
import asyncio
import hashlib
import ipaddress
import json
import logging
import re
import secrets
import shutil
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from PIL import Image
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from . import auth, db, images, immich
from .config import Settings, from_env
from .notify import alert

log = logging.getLogger("athena.http")
STATIC = Path(__file__).parent / "static"
TOKEN_RE = re.compile(r"ath_[a-z]+_[A-Za-z0-9_-]+")


class Redact(logging.Filter):
    """Backstop: never let a token reach the logs. Attached to handlers, so it sees every record."""

    def filter(self, record):
        record.msg, record.args = TOKEN_RE.sub("ath_[redacted]", record.getMessage()), None
        if record.exc_text:
            record.exc_text = TOKEN_RE.sub("ath_[redacted]", record.exc_text)
        return True


# Request body caps, enforced before routing (so before auth and before anything is parsed)
BODY_CAPS = {"/v1/photos": 41 * 1024 * 1024, "/v1/feedback": 6 * 1024 * 1024, "/v1/me/calendar-snapshot": 512 * 1024}
DEFAULT_BODY_CAP = 64 * 1024


class BodyCap:
    """Rejects bodies over the cap for their path, by Content-Length and while streaming."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        cap = BODY_CAPS.get(scope["path"], DEFAULT_BODY_CAP)
        length = dict(scope.get("headers") or []).get(b"content-length")
        if length is not None and (not length.isdigit() or int(length) > cap):
            return await self._reject(send)
        seen = 0

        async def capped_receive():
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > cap:
                    raise BodyTooLarge()
            return message

        try:
            await self.app(scope, capped_receive, send)
        except BodyTooLarge:
            await self._reject(send)

    @staticmethod
    async def _reject(send):
        try:
            await send({"type": "http.response.start", "status": 413, "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": b'{"detail":"too_large"}'})
        except Exception:
            pass


class BodyTooLarge(Exception):
    pass


def ip_key(request: Request) -> str:
    """Rate-limit key: the client address, or its /64 for IPv6 (one home or phone gets a whole /64)."""
    host = request.client.host if request.client else "?"
    try:
        addr = ipaddress.ip_address(host)
        if addr.version == 6:
            return str(ipaddress.ip_network(f"{host}/64", strict=False))
    except ValueError:
        pass
    return host


def clean_name(value: str, limit: int) -> str:
    return "".join(ch for ch in value if ch.isprintable()).strip()[:limit] or "?"


class PairRequest(BaseModel):
    code: str = Field(max_length=20)
    deviceName: str = Field(min_length=1, max_length=60)
    personName: str = Field(min_length=1, max_length=40)
    platform: str = Field(default="", pattern="^(ios|android|web|)$")
    appVersion: str = Field(default="", max_length=20)


class CodeRequest(BaseModel):
    code: str = Field(max_length=20)


class MeUpdate(BaseModel):
    deviceName: str | None = Field(default=None, min_length=1, max_length=60)
    personName: str | None = Field(default=None, min_length=1, max_length=40)


class SnapshotCalendar(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    name: str = Field(min_length=1, max_length=100)
    colour: str | None = Field(default=None, max_length=20)
    mode: str = Field(pattern="^(busy|titles)$")


class SnapshotEvent(BaseModel):
    calendarId: str = Field(max_length=200)
    allDay: bool
    start: str = Field(max_length=40)
    end: str = Field(max_length=40)
    title: str | None = Field(default=None, max_length=2000)


class Snapshot(BaseModel):
    windowStart: str
    windowEnd: str
    calendars: list[SnapshotCalendar] = Field(max_length=20)
    events: list[SnapshotEvent] = Field(max_length=500)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or from_env()
    data = Path(settings.data_dir)
    db_path = data / "hub.db"
    dirs = {name: data / name for name in ("tmp", "originals", "display", "feedback")}

    inbox_cond = asyncio.Condition()
    long_polls: dict[str, asyncio.Event] = {}
    uploading: set[str] = set()
    # One full-size decode at a time keeps peak memory to a single photo
    decode_slots = asyncio.Semaphore(1)
    failures_by_ip: dict[str, deque] = defaultdict(deque)
    all_failures: deque = deque()
    sending_feedback: set[str] = set()
    stop = asyncio.Event()

    @asynccontextmanager
    async def lifespan(app):
        for d in dirs.values():
            d.mkdir(parents=True, exist_ok=True)
        # Leftovers from a crash: partial uploads, with EXIF and GPS
        for f in dirs["tmp"].iterdir():
            f.unlink(missing_ok=True)
        for h in logging.getLogger().handlers + logging.getLogger("uvicorn.error").handlers:
            h.addFilter(Redact())
        db.migrate(db_path)
        with db.closing(conn()) as c, db.transaction(c):
            auth.bootstrap(c, settings.bootstrap_clients)
        task = asyncio.create_task(immich.worker(settings, db_path, stop))
        yield
        stop.set()
        async with inbox_cond:
            inbox_cond.notify_all()
        await task

    app = FastAPI(title="athena-hub", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(BodyCap)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # Never echo the submitted values back (they can be calendar titles or feedback)
        return JSONResponse({"detail": "invalid_request"}, status_code=422)

    def conn():
        return db.connect(db_path)

    @app.middleware("http")
    async def access_log(request: Request, call_next):
        started = time.monotonic()
        response = await call_next(request)
        route = request.scope.get("route")
        log.info(json.dumps({"route": getattr(route, "path", "?"), "method": request.method, "status": response.status_code,
                             "ms": int((time.monotonic() - started) * 1000), "client": getattr(request.state, "client_id", None),
                             "kind": getattr(request.state, "kind", None)}))
        return response

    def require(scope: str):
        def dependency(request: Request, authorization: str = Header(default="")):
            token = authorization.removeprefix("Bearer ").strip()
            with db.closing(conn()) as c:
                client = auth.lookup(c, token)
                if client is None or not auth.has_scope(client, scope):
                    raise HTTPException(401, "unauthorized")
                c.execute("UPDATE clients SET last_seen_at = ? WHERE id = ?", (auth.iso(auth.now()), client["id"]))
            request.state.client_id = client["id"]
            request.state.kind = client["kind"]
            return client
        return dependency

    def prune(q: deque, window: float) -> None:
        cutoff = time.monotonic() - window
        while q and q[0] < cutoff:
            q.popleft()

    def check_guessing(request: Request) -> None:
        """Wrong codes are limited per address (10/h) and overall (50 per 10 min, then a 60 s pause)."""
        key = ip_key(request)
        q = failures_by_ip.get(key)
        if q is not None:
            prune(q, 3600)
            if not q:
                del failures_by_ip[key]
            elif len(q) >= 10:
                raise HTTPException(429, "rate_limited")
        prune(all_failures, 600)
        if len(all_failures) >= 50 and time.monotonic() - all_failures[-1] < 60:
            raise HTTPException(429, "rate_limited")

    def record_failure(request: Request) -> None:
        failures_by_ip[ip_key(request)].append(time.monotonic())
        all_failures.append(time.monotonic())
        if len(failures_by_ip) > 10_000:
            failures_by_ip.clear()

    def redeem_code(c, code: str) -> str:
        """Uses up a pairing code (once, for either flow) and returns the frame that issued it. Failures all look the same."""
        h = auth.sha256(auth.normalise_code(code))
        row = c.execute("SELECT pc.frame_client_id FROM pairing_codes pc JOIN clients f ON f.id = pc.frame_client_id"
                        " WHERE pc.code_sha256 = ? AND pc.used_at IS NULL AND pc.expires_at > ? AND f.revoked_at IS NULL",
                        (h, auth.iso(auth.now()))).fetchone()
        if row is None or c.execute("UPDATE pairing_codes SET used_at = ? WHERE code_sha256 = ? AND used_at IS NULL",
                                    (auth.iso(auth.now()), h)).rowcount != 1:
            raise HTTPException(400, "invalid_code")
        return row["frame_client_id"]

    # ---- Public ---------------------------------------------------------------------

    @app.get("/healthz")
    def healthz():
        with db.closing(conn()) as c:
            pending = c.execute("SELECT count(*), min(received_at) FROM photos WHERE immich_status = 'pending'").fetchone()
            failed = c.execute("SELECT count(*) FROM photos WHERE immich_status = 'failed'").fetchone()[0]
        oldest = int((auth.now() - datetime.fromisoformat(pending[1])).total_seconds() // 60) if pending[1] else 0
        return {"ok": True, "pendingImmich": pending[0], "failedImmich": failed, "oldestPendingMinutes": oldest}

    @app.get("/p")
    def visitor_page():
        return FileResponse(STATIC / "p.html", headers={
            "Content-Security-Policy": "default-src 'self'; connect-src 'self'; img-src 'self' blob:; style-src 'self' 'unsafe-inline';"
                                       " script-src 'self'; frame-ancestors 'none'",
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @app.get("/p.js")
    def visitor_js():
        return FileResponse(STATIC / "p.js", media_type="text/javascript", headers={"Cache-Control": "no-store"})

    @app.post("/v1/pair", status_code=201)
    async def pair(body: PairRequest, request: Request):
        check_guessing(request)
        with db.closing(conn()) as c:
            try:
                with db.transaction(c):
                    frame_id = redeem_code(c, body.code)
                    person_id = auth.create_person(c, clean_name(body.personName, 40))
                    client_id, token = auth.create_client(c, "phone", clean_name(body.deviceName, 60), person_id, body.platform,
                                                          clean_name(body.appVersion, 20))
                    auth.audit(c, frame_id, "pair", client_id)
                    person = c.execute("SELECT id, name, colour FROM people WHERE id = ?", (person_id,)).fetchone()
            except HTTPException:
                record_failure(request)
                raise
        await alert(settings, "athena: new phone paired",
                    f"New {body.platform or 'phone'} client {client_id} paired. Revoke: python -m athena_hub.admin revoke {client_id}")
        return {"token": token, "clientId": client_id, "person": dict(person)}

    @app.post("/v1/web/session", status_code=201)
    async def web_session(body: CodeRequest, request: Request):
        check_guessing(request)
        with db.closing(conn()) as c:
            try:
                with db.transaction(c):
                    frame_id = redeem_code(c, body.code)
                    client_id, token = auth.create_client(c, "web", "Visitor", expires_in=timedelta(hours=24), uploads_left=settings.web_uploads)
                    c.execute("UPDATE clients SET issued_by = ? WHERE id = ?", (frame_id, client_id))
                    auth.audit(c, frame_id, "web_session", client_id)
                    expires = c.execute("SELECT expires_at FROM clients WHERE id = ?", (client_id,)).fetchone()[0]
            except HTTPException:
                record_failure(request)
                raise
        await alert(settings, "athena: visitor upload session", "Someone opened the visitor upload page with the frame's code.")
        return {"token": token, "expiresAt": expires}

    # ---- Phones ---------------------------------------------------------------------

    @app.get("/v1/me")
    def me(client=Depends(require("me"))):
        with db.closing(conn()) as c:
            person = c.execute("SELECT id, name, colour FROM people WHERE id = ?", (client["person_id"],)).fetchone()
        return {"clientId": client["id"], "deviceName": client["name"], "person": dict(person) if person else None}

    @app.patch("/v1/me")
    def update_me(body: MeUpdate, client=Depends(require("me"))):
        with db.closing(conn()) as c, db.transaction(c):
            if body.deviceName:
                c.execute("UPDATE clients SET name = ? WHERE id = ?", (clean_name(body.deviceName, 60), client["id"]))
            if body.personName and client["person_id"]:
                c.execute("UPDATE people SET name = ? WHERE id = ?", (clean_name(body.personName, 40), client["person_id"]))
        return me(client)

    @app.delete("/v1/me", status_code=204)
    def unpair(client=Depends(require("me"))):
        with db.closing(conn()) as c, db.transaction(c):
            c.execute("DELETE FROM calendars WHERE client_id = ?", (client["id"],))
            c.execute("UPDATE clients SET revoked_at = ? WHERE id = ?", (auth.iso(auth.now()), client["id"]))
            auth.audit(c, client["id"], "unpair", client["id"])
        return Response(status_code=204)

    @app.post("/v1/photos", status_code=201)
    async def upload_photo(request: Request, response: Response, client=Depends(require("photos:upload")),
                           idempotency_key: str | None = Header(default=None, max_length=100)):
        cid = client["id"]
        with db.closing(conn()) as c:
            if idempotency_key:
                row = c.execute("SELECT id, seq, sha1 FROM photos WHERE client_id = ? AND idempotency_key = ?", (cid, idempotency_key)).fetchone()
                if row:
                    response.status_code = 200
                    return dict(row)
            today = c.execute("SELECT count(*) FROM photos WHERE client_id = ? AND received_at > ?",
                              (cid, auth.iso(auth.now() - timedelta(days=1)))).fetchone()[0]
            web_today = 0
            if client["kind"] == "web":
                # All visitors together get a daily budget per frame
                web_today = c.execute("SELECT count(*) FROM photos p JOIN clients cl ON cl.id = p.client_id WHERE cl.kind = 'web'"
                                      " AND cl.issued_by = ? AND p.received_at > ?",
                                      (client["issued_by"], auth.iso(auth.now() - timedelta(days=1)))).fetchone()[0]
        if (today >= settings.photos_per_day or web_today >= settings.web_photos_per_day
                or (client["uploads_left"] is not None and client["uploads_left"] <= 0)):
            raise HTTPException(429, "daily_limit")
        floor = settings.min_free_bytes * (2 if client["kind"] == "web" else 1)
        if shutil.disk_usage(data).free < floor:
            raise HTTPException(507, "low_disk")
        if cid in uploading:
            raise HTTPException(429, "one_at_a_time", headers={"Retry-After": "2"})
        uploading.add(cid)
        tmp = dirs["tmp"] / secrets.token_hex(8)
        try:
            sha1, size, head = hashlib.sha1(), 0, b""
            with tmp.open("wb") as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > settings.max_photo_bytes:
                        raise HTTPException(413, "too_large")
                    if len(head) < 16:
                        head = (head + chunk)[:16]
                    sha1.update(chunk)
                    f.write(chunk)
            mime = images.sniff(head)
            if mime is None:
                raise HTTPException(415, "unsupported_type")
            async with decode_slots:
                try:
                    jpeg, taken = await run_in_threadpool(images.display_copy, tmp)
                except (images.TooManyPixels, Image.DecompressionBombError, Image.DecompressionBombWarning):
                    raise HTTPException(422, "too_many_pixels")
                except Exception:
                    raise HTTPException(422, "unreadable_image")
            photo_id = "p_" + secrets.token_hex(8)
            original = dirs["originals"] / f"{photo_id}.{images.EXTENSIONS[mime]}"
            display = None
            source = {"receiver": "quickshare", "web": "web"}.get(client["kind"], "app")
            try:
                tmp.rename(original)
                async with inbox_cond:
                    with db.closing(conn()) as c, db.transaction(c):
                        last = c.execute("SELECT coalesce(max(seq), 0) FROM photos").fetchone()[0]
                        seq = max(int(time.time() * 1000), last + 1)
                        display = dirs["display"] / f"{seq}.jpg"
                        display.write_bytes(jpeg)
                        c.execute("INSERT INTO photos (id, seq, sha1, client_id, person_id, source, mime, bytes, received_at, taken_at,"
                                  " idempotency_key, original_path, display_path, immich_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'pending')",
                                  (photo_id, seq, sha1.hexdigest(), cid, client["person_id"], source, mime, size, auth.iso(auth.now()), taken,
                                   idempotency_key, str(original), str(display)))
                        if client["uploads_left"] is not None:
                            c.execute("UPDATE clients SET uploads_left = uploads_left - 1 WHERE id = ?", (cid,))
                    inbox_cond.notify_all()
            except BaseException:
                original.unlink(missing_ok=True)
                if display is not None:
                    display.unlink(missing_ok=True)
                raise
            return {"id": photo_id, "seq": seq, "sha1": sha1.hexdigest()}
        finally:
            uploading.discard(cid)
            tmp.unlink(missing_ok=True)

    @app.get("/v1/photos/{photo_id}")
    def photo_status(photo_id: str, client=Depends(require("photos:upload"))):
        with db.closing(conn()) as c:
            row = c.execute("SELECT immich_status FROM photos WHERE id = ? AND client_id = ?", (photo_id, client["id"])).fetchone()
        if row is None:
            raise HTTPException(404, "not_found")
        return {"immich": row["immich_status"]}

    @app.put("/v1/me/calendar-snapshot", status_code=204)
    async def put_snapshot(request: Request, client=Depends(require("calendar:write"))):
        raw = await request.body()
        try:
            body = Snapshot.model_validate_json(raw)
            start, end = parse_instant(body.windowStart), parse_instant(body.windowEnd)
            for ev in body.events:
                if ev.allDay:
                    date.fromisoformat(ev.start[:10]), date.fromisoformat(ev.end[:10])
                else:
                    parse_instant(ev.start), parse_instant(ev.end)
        except (ValidationError, ValueError, HTTPException):
            raise HTTPException(422, "invalid_snapshot")
        if end <= start or end - start > timedelta(days=7, hours=1):
            raise HTTPException(400, "bad_window")
        ids = {cal.id for cal in body.calendars}
        stamp = auth.iso(auth.now())
        with db.closing(conn()) as c, db.transaction(c):
            c.execute("DELETE FROM calendars WHERE client_id = ?", (client["id"],))
            row_ids = {}
            for cal in body.calendars:
                cur = c.execute("INSERT INTO calendars (client_id, person_id, external_id, name, colour, mode, last_synced_at) VALUES (?,?,?,?,?,?,?)",
                                (client["id"], client["person_id"], cal.id, cal.name, cal.colour, cal.mode, stamp))
                row_ids[cal.id] = (cur.lastrowid, cal.mode)
            for ev in body.events:
                if ev.calendarId not in ids:
                    continue
                cal_row, mode = row_ids[ev.calendarId]
                title = ev.title[:200] if (mode == "titles" and ev.title) else None
                if ev.allDay:
                    c.execute("INSERT INTO events (calendar_id, all_day, start_date, end_date, title) VALUES (?,?,?,?,?)",
                              (cal_row, 1, date.fromisoformat(ev.start[:10]).isoformat(), date.fromisoformat(ev.end[:10]).isoformat(), title))
                else:
                    c.execute("INSERT INTO events (calendar_id, all_day, start_utc, end_utc, title) VALUES (?,?,?,?,?)",
                              (cal_row, 0, auth.iso(parse_instant(ev.start)), auth.iso(parse_instant(ev.end)), title))
        return Response(status_code=204)

    @app.delete("/v1/me/calendar-snapshot", status_code=204)
    def delete_snapshot(client=Depends(require("calendar:write"))):
        with db.closing(conn()) as c:
            c.execute("DELETE FROM calendars WHERE client_id = ?", (client["id"],))
        return Response(status_code=204)

    @app.post("/v1/feedback", status_code=201)
    async def feedback(text: str = Form(min_length=1, max_length=4000), category: str = Form(default="idea", pattern="^(idea|bug|other)$"),
                       screenshot: UploadFile | None = File(default=None), client=Depends(require("feedback:write"))):
        with db.closing(conn()) as c:
            today = c.execute("SELECT count(*) FROM feedback WHERE client_id = ? AND received_at > ?",
                              (client["id"], auth.iso(auth.now() - timedelta(days=1)))).fetchone()[0]
        if today >= 10:
            raise HTTPException(429, "daily_limit")
        if client["id"] in sending_feedback:
            raise HTTPException(429, "one_at_a_time", headers={"Retry-After": "2"})
        sending_feedback.add(client["id"])
        try:
            fid = "fb_" + "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz234567") for _ in range(16))
            shot_path = None
            if screenshot is not None:
                raw = await screenshot.read(5 * 1024 * 1024 + 1)
                if len(raw) > 5 * 1024 * 1024:
                    raise HTTPException(413, "too_large")
                async with decode_slots:
                    try:
                        jpeg = await run_in_threadpool(images.screenshot_copy, raw)
                    except Exception:
                        raise HTTPException(422, "unreadable_image")
                shot_path = dirs["feedback"] / f"{fid}.jpg"
                shot_path.write_bytes(jpeg)
            with db.closing(conn()) as c:
                c.execute("INSERT INTO feedback (id, client_id, received_at, platform, app_version, device_label, category, text, screenshot_path)"
                          " VALUES (?,?,?,?,?,?,?,?,?)", (fid, client["id"], auth.iso(auth.now()), client["platform"], client["app_version"],
                                                           client["name"], category, text.strip(), str(shot_path) if shot_path else None))
            return {"id": fid}
        finally:
            sending_feedback.discard(client["id"])

    # ---- Frame ----------------------------------------------------------------------

    def inbox_items(c, after: int):
        rows = c.execute("SELECT p.seq, p.sha1, p.source, p.received_at, pe.name, pe.colour FROM photos p LEFT JOIN people pe ON pe.id = p.person_id"
                         " WHERE p.seq > ? AND p.hidden_at IS NULL AND p.display_path IS NOT NULL ORDER BY p.seq LIMIT 50", (after,)).fetchall()
        return [{"seq": r["seq"], "type": "photo", "sha1": r["sha1"], "url": f"/v1/frame/photos/{r['seq']}.jpg", "source": r["source"],
                 "from": {"name": r["name"], "colour": r["colour"]} if r["name"] else None,
                 "ageS": int((auth.now() - datetime.fromisoformat(r["received_at"])).total_seconds())} for r in rows]

    @app.get("/v1/frame/inbox")
    async def frame_inbox(after: int = -1, client=Depends(require("inbox:read"))):
        with db.closing(conn()) as c:
            latest = c.execute("SELECT coalesce(max(seq), 0) FROM photos").fetchone()[0]
        if after < 0:
            return {"seq": latest, "items": []}
        # One long-poll per frame: a new request ends the previous one
        if (old := long_polls.get(client["id"])) is not None:
            old.set()
            async with inbox_cond:
                inbox_cond.notify_all()
        mine = long_polls[client["id"]] = asyncio.Event()
        deadline = time.monotonic() + settings.inbox_hold_seconds
        try:
            while True:
                with db.closing(conn()) as c:
                    items = inbox_items(c, after)
                    latest = c.execute("SELECT coalesce(max(seq), 0) FROM photos").fetchone()[0]
                if items or mine.is_set() or stop.is_set() or time.monotonic() >= deadline:
                    # A full page means there is more: resume from its last item, not the latest
                    seq = items[-1]["seq"] if len(items) == 50 else max([latest] + [i["seq"] for i in items])
                    return {"seq": seq, "items": items}
                async with inbox_cond:
                    try:
                        # Re-check every 5 s as well, in case another container took the upload
                        await asyncio.wait_for(inbox_cond.wait(), timeout=min(5.0, max(0.1, deadline - time.monotonic())))
                    except TimeoutError:
                        pass
        finally:
            if long_polls.get(client["id"]) is mine:
                del long_polls[client["id"]]

    @app.get("/v1/frame/photos/{seq}.jpg")
    def frame_photo(seq: int, client=Depends(require("inbox:read"))):
        with db.closing(conn()) as c:
            row = c.execute("SELECT display_path FROM photos WHERE seq = ? AND hidden_at IS NULL", (seq,)).fetchone()
        if row is None or not row["display_path"] or not Path(row["display_path"]).exists():
            raise HTTPException(404, "not_found")
        return FileResponse(row["display_path"], media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.post("/v1/frame/photos/{seq}/hide", status_code=204)
    def hide_photo(seq: int, client=Depends(require("inbox:hide"))):
        with db.closing(conn()) as c:
            c.execute("UPDATE photos SET hidden_at = ? WHERE seq = ?", (auth.iso(auth.now()), seq))
            auth.audit(c, client["id"], "hide", str(seq))
        return Response(status_code=204)

    @app.post("/v1/frame/pairing-codes", status_code=201)
    def pairing_code(client=Depends(require("pairing:create"))):
        with db.closing(conn()) as c, db.transaction(c):
            recent = c.execute("SELECT count(*) FROM pairing_codes WHERE frame_client_id = ? AND created_at > ?",
                               (client["id"], auth.iso(auth.now() - timedelta(hours=1)))).fetchone()[0]
            if recent >= 6:
                raise HTTPException(429, "rate_limited")
            # One live code per frame
            c.execute("UPDATE pairing_codes SET expires_at = ? WHERE frame_client_id = ? AND used_at IS NULL", (auth.iso(auth.now()), client["id"]))
            code = auth.new_code()
            c.execute("INSERT INTO pairing_codes (code_sha256, frame_client_id, created_at, expires_at) VALUES (?,?,?,?)",
                      (auth.sha256(code), client["id"], auth.iso(auth.now()), auth.iso(auth.now() + timedelta(minutes=10))))
        return {"code": code, "url": f"{settings.public_url}/p#{code}", "expiresInS": 600}

    @app.get("/v1/frame/calendar")
    def frame_calendar(start: str | None = None, end: str | None = None, client=Depends(require("agenda:read"))):
        tz = ZoneInfo(settings.frame_tz)
        today = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            w_start = parse_instant(start) if start else today
            w_end = parse_instant(end) if end else today + timedelta(days=2)
        except (ValueError, HTTPException):
            raise HTTPException(400, "bad_window")
        stale = auth.iso(auth.now() - timedelta(days=7))
        with db.closing(conn()) as c:
            people = c.execute("SELECT pe.id, pe.name, pe.colour, max(ca.last_synced_at) AS synced FROM calendars ca JOIN people pe ON pe.id = ca.person_id"
                               " GROUP BY pe.id HAVING synced > ?", (stale,)).fetchall()
            keep = {p["id"] for p in people}
            rows = c.execute("SELECT e.*, ca.person_id FROM events e JOIN calendars ca ON ca.id = e.calendar_id").fetchall()
        events = []
        for r in rows:
            if r["person_id"] not in keep:
                continue
            if r["all_day"]:
                s, e = date.fromisoformat(r["start_date"]), date.fromisoformat(r["end_date"])
                last_day = (w_end - timedelta(microseconds=1)).astimezone(tz).date()
                if e <= w_start.astimezone(tz).date() or s > last_day:
                    continue
                events.append({"person": r["person_id"], "start": {"date": s.isoformat()}, "end": {"date": e.isoformat()}, "title": r["title"]})
            else:
                s, e = datetime.fromisoformat(r["start_utc"]), datetime.fromisoformat(r["end_utc"])
                if e <= w_start or s >= w_end:
                    continue
                events.append({"person": r["person_id"], "start": {"dateTime": s.astimezone(tz).isoformat()},
                               "end": {"dateTime": e.astimezone(tz).isoformat()}, "title": r["title"]})
        return JSONResponse({"people": [{"id": p["id"], "name": p["name"], "colour": p["colour"], "lastSyncedAt": p["synced"]} for p in people],
                             "events": events}, headers={"Cache-Control": "no-store"})

    # ---- Feedback agent -------------------------------------------------------------

    @app.get("/v1/agent/feedback")
    def agent_feedback(limit: int = 50, client=Depends(require("feedback:read"))):
        with db.closing(conn()) as c:
            rows = c.execute("SELECT * FROM feedback WHERE acked_at IS NULL ORDER BY received_at LIMIT ?", (max(1, min(limit, 50)),)).fetchall()
        return {"items": [{"id": r["id"], "receivedAt": r["received_at"], "deviceLabel": r["device_label"], "platform": r["platform"],
                           "appVersion": r["app_version"], "category": r["category"], "text": r["text"],
                           "hasScreenshot": bool(r["screenshot_path"])} for r in rows]}

    @app.get("/v1/agent/feedback/{fid}/screenshot")
    def agent_screenshot(fid: str, client=Depends(require("feedback:read"))):
        with db.closing(conn()) as c:
            row = c.execute("SELECT screenshot_path FROM feedback WHERE id = ?", (fid,)).fetchone()
        if row is None or not row["screenshot_path"]:
            raise HTTPException(404, "not_found")
        return FileResponse(row["screenshot_path"], media_type="image/jpeg")

    @app.post("/v1/agent/feedback/{fid}/ack", status_code=204)
    def agent_ack(fid: str, client=Depends(require("feedback:ack"))):
        with db.closing(conn()) as c:
            c.execute("UPDATE feedback SET acked_at = ? WHERE id = ? AND acked_at IS NULL", (auth.iso(auth.now()), fid))
        return Response(status_code=204)

    return app


def parse_instant(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise HTTPException(400, "time_without_zone")
    return dt


app = None


def main():
    import uvicorn
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn.run(create_app(), host="0.0.0.0", port=8000, workers=1, access_log=False, proxy_headers=True,
                forwarded_allow_ips="10.0.0.0/8,172.16.0.0/12,192.168.0.0/16", timeout_graceful_shutdown=5)
