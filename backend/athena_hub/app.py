"""HTTP API for phones, browsers, visitors, the frame, the Quick Share receiver and the feedback agent."""
import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import re
import secrets
import shutil
import sqlite3
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from PIL import Image
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from . import auth, db, images, immich, secretbox, web
from .config import Settings, from_env
from .notify import alert

log = logging.getLogger("athena.http")
STATIC = Path(__file__).parent / "static"
TOKEN_RE = re.compile(r"ath_[a-z]+_[A-Za-z0-9_-]+")
SESSION_COOKIE = "athena_session"
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
# The visitor page and the dashboard: nothing but our own files, never framed
PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; connect-src 'self'; img-src 'self' blob:; style-src 'self' 'unsafe-inline';"
                               " script-src 'self'; frame-ancestors 'none'",
    "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}
ASSET_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
# Over-the-air update files are content-addressed, so they never change. They are served from the hub's own origin,
# so whatever type CI gave them they must never run as a page here.
UPDATE_FILE_HEADERS = {"Cache-Control": "public, max-age=31536000, immutable", "X-Content-Type-Options": "nosniff",
                       "Content-Security-Policy": "default-src 'none'; sandbox"}
# Sent with every manifest response, update or not (Expo Updates protocol v1)
EXPO_HEADERS = {"expo-protocol-version": "1", "expo-sfv-version": "0", "cache-control": "private, max-age=0"}
UPDATE_KEY_RE = re.compile(r"[0-9a-f]{64}")
SHA1_RE = re.compile(r"[0-9a-f]{40}")
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
# The expo-signature header value CI computes. It goes back out verbatim as a part header, so no stray quotes or newlines.
SIGNATURE_RE = re.compile(r'sig="[A-Za-z0-9+/]+={0,2}", keyid="[A-Za-z0-9._-]{1,64}", alg="rsa-v1_5-sha256"')
CONTENT_TYPE_RE = re.compile(r"[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*(; ?charset=[a-z0-9_-]+)?", re.I)


class Redact(logging.Filter):
    """Backstop: never let a token reach the logs. Attached to handlers, so it sees every record."""

    def filter(self, record):
        record.msg, record.args = TOKEN_RE.sub("ath_[redacted]", record.getMessage()), None
        if record.exc_text:
            record.exc_text = TOKEN_RE.sub("ath_[redacted]", record.exc_text)
        return True


# Uploads from one client queue for their turn; past this many waiting, more are turned away at once
MAX_WAITING_UPLOADS = 8
# Request body caps, enforced before routing (so before auth and before anything is parsed)
BODY_CAPS = {"/v1/photos": 41 * 1024 * 1024, "/v1/feedback": 6 * 1024 * 1024, "/v1/me/calendar-snapshot": 512 * 1024,
             "/v1/updates": 1024 * 1024, "/v1/frame/aimor": 1024 * 1024}
# Routes with a parameter in the path: (method, path, cap)
PATTERN_BODY_CAPS = [("PUT", re.compile(r"/v1/updates/assets/[0-9a-f]{64}"), 50 * 1024 * 1024),
                     ("PUT", re.compile(r"/v1/frame/aimor/[0-9a-f]{40}"), 41 * 1024 * 1024)]
DEFAULT_BODY_CAP = 64 * 1024


def body_cap(method: str, path: str) -> int:
    for cap_method, pattern, cap in PATTERN_BODY_CAPS:
        if method == cap_method and pattern.fullmatch(path):
            return cap
    return BODY_CAPS.get(path, DEFAULT_BODY_CAP)


class BodyCap:
    """Rejects bodies over the cap for their path, by Content-Length and while streaming."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        cap = body_cap(scope["method"], scope["path"])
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


class WindowLimit:
    """At most `limit` hits per key in any `window` seconds. Keys that have gone quiet are swept out once there are
    `max_keys` of them, so memory stays bounded however many addresses turn up."""

    def __init__(self, limit: int, window: float, max_keys: int = 10_000):
        self.limit, self.window, self.max_keys = limit, window, max_keys
        self.hits: dict[str, deque] = {}

    def hit(self, key: str) -> bool:
        """Counts a hit, or returns False (and counts nothing) if the key is over its limit."""
        now = time.monotonic()
        q = self.hits.get(key)
        if q is None:
            if len(self.hits) >= self.max_keys:
                self._sweep(now)
            q = self.hits[key] = deque()
        while q and q[0] <= now - self.window:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        return True

    def _sweep(self, now: float) -> None:
        for key in [k for k, q in self.hits.items() if not q or q[-1] <= now - self.window]:
            del self.hits[key]
        if len(self.hits) >= self.max_keys:
            # Every key is live: a flood from more addresses than we track. Forget them rather than grow.
            self.hits.clear()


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


class WebPairRequest(BaseModel):
    code: str = Field(max_length=20)
    personName: str = Field(min_length=1, max_length=40)
    deviceName: str = Field(min_length=1, max_length=60)


class LinkRequest(BaseModel):
    code: str = Field(max_length=20)
    deviceName: str = Field(min_length=1, max_length=60)
    platform: str = Field(pattern="^(ios|android)$")
    appVersion: str = Field(default="", max_length=20)


class WebLinkRequest(BaseModel):
    code: str = Field(max_length=20)
    deviceName: str = Field(min_length=1, max_length=60)


class CredentialRequest(BaseModel):
    credential: dict


class PublishUpdate(BaseModel):
    platform: str = Field(pattern="^(android|ios)$")
    runtimeVersion: str = Field(min_length=1, max_length=200)
    manifest: str = Field(min_length=2, max_length=512 * 1024)
    signature: str = Field(max_length=4096)


class PublishFrameRelease(BaseModel):
    # Android's own ceiling for versionCode
    versionCode: int = Field(gt=0, le=2_100_000_000)
    versionName: str = Field(min_length=1, max_length=40)
    key: str = Field(max_length=100)


class FeedbackStatus(BaseModel):
    status: str = Field(pattern="^(triaged|building|shipped|declined)$")
    note: str | None = Field(default=None, max_length=300)


class MeUpdate(BaseModel):
    deviceName: str | None = Field(default=None, min_length=1, max_length=60)
    personName: str | None = Field(default=None, min_length=1, max_length=40)


class ImmichKey(BaseModel):
    # Checked against IMMICH_KEY_RE after trimming; the looser cap here only stops absurd bodies
    key: str = Field(max_length=1000)


# Printable ASCII, no spaces: what Immich keys are, and all an HTTP header can carry
IMMICH_KEY_RE = re.compile(r"[\x21-\x7e]{1,200}")


class AimorItem(BaseModel):
    sha1: str = Field(pattern="^[0-9a-fA-F]{40}$")
    # A file name on the frame; cleaned to its base name (≤ 120 characters) before it is stored
    name: str = Field(max_length=255)
    bytes: int = Field(ge=1)


class AimorList(BaseModel):
    items: list[AimorItem] = Field(max_length=2000)


def aimor_name(value: str) -> str:
    """Base name only, no control characters, at most 120 characters."""
    return clean_name(re.split(r"[/\\]", value)[-1], 120)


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


def check_admins(c, admin_persons: frozenset[int]) -> None:
    """Person ids are handed out in order, so an admin id nobody has yet would make the next person to pair an admin.
    Refuse to start instead."""
    known = {r[0] for r in c.execute("SELECT id FROM people")}
    if missing := sorted(admin_persons - known):
        raise RuntimeError(f"ATHENA_ADMIN_PERSONS has person ids nobody has yet: {missing}. The next person to pair would get"
                           " that id and be an admin. Leave it empty until you have paired, then read your person id from"
                           " `python -m athena_hub.admin clients` or the dashboard's You tab.")
    # A merged id never comes back (its row stays), so naming one is harmless, but only the surviving id counts now
    for r in c.execute("SELECT id, merged_into FROM people WHERE merged_into IS NOT NULL"):
        if r["id"] in admin_persons:
            log.warning("ATHENA_ADMIN_PERSONS names person %s, who was merged into person %s. Only the surviving id counts:"
                        " list %s if they should be an admin, and drop %s.", r["id"], r["merged_into"], r["merged_into"], r["id"])


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or from_env()
    data = Path(settings.data_dir)
    db_path = data / "hub.db"
    dirs = {name: data / name for name in ("tmp", "originals", "display", "feedback", "updates", "aimor")}

    inbox_cond = asyncio.Condition()
    long_polls: dict[str, asyncio.Event] = {}
    # Per-client upload turns: {client id: [lock, requests holding or waiting for it]}. An entry goes when its last
    # request does, so only clients with an upload in flight take any memory.
    upload_turns: dict[str, list] = {}
    # One full-size decode at a time keeps peak memory to a single photo
    decode_slots = asyncio.Semaphore(1)
    failures_by_ip: dict[str, deque] = defaultdict(deque)
    all_failures: deque = deque()
    sending_feedback: set[str] = set()
    # Passkey login options need no auth, and each one is a challenge we hold for five minutes
    login_options_by_ip = WindowLimit(20, 300)
    # Update checks and update files need no auth either. A phone checks on launch and downloads only what changed.
    update_checks_by_ip = WindowLimit(60, 60)
    update_files_by_ip = WindowLimit(300, 3600)
    # Each personal Immich key that's set is checked against Immich
    immich_key_sets = WindowLimit(10, 3600)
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
        secretbox.check(settings.secrets_key)
        db.migrate(db_path)
        with db.closing(conn()) as c:
            check_admins(c, settings.admin_persons)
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
    # Tests swap in an httpx.MockTransport for the calls that check a personal Immich key
    app.state.immich_transport = None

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
        """A bearer token, or else the browser's session cookie."""
        def dependency(request: Request, authorization: str = Header(default="")):
            token = authorization.removeprefix("Bearer ").strip()
            cookie = request.cookies.get(SESSION_COOKIE, "")
            if not token and cookie:
                csrf(request)
            with db.closing(conn()) as c:
                if token:
                    client = auth.lookup(c, token)
                else:
                    client = auth.lookup_session(c, cookie) if cookie else None
                if client is None or not auth.has_scope(client, scope):
                    raise HTTPException(401, "unauthorized")
                c.execute("UPDATE clients SET last_seen_at = ? WHERE id = ?", (auth.iso(auth.now()), client["id"]))
            request.state.client_id = client["id"]
            request.state.kind = client["kind"]
            return client
        return dependency

    def csrf(request: Request) -> None:
        """Browsers send the cookie on cross-site requests too, but can't add a custom header to them without a CORS
        preflight, which this server never grants."""
        if request.method not in SAFE_METHODS and request.headers.get("x-athena") != "1":
            raise HTTPException(403, "csrf")

    def is_admin(client) -> bool:
        return client["person_id"] is not None and client["person_id"] in settings.admin_persons

    def require_admin(client=Depends(require("me"))):
        if not is_admin(client):
            raise HTTPException(403, "forbidden")
        return client

    def set_session(response: Response, token: str) -> None:
        response.set_cookie(SESSION_COOKIE, token, max_age=auth.SESSION_DAYS * 86400, path="/", secure=settings.secure_cookies,
                            httponly=True, samesite="strict")

    def clear_session(response: Response) -> None:
        response.delete_cookie(SESSION_COOKIE, path="/", secure=settings.secure_cookies, httponly=True, samesite="strict")

    def person_of(c, person_id):
        row = c.execute("SELECT id, name, colour FROM people WHERE id = ?", (person_id,)).fetchone()
        return dict(row) if row else None

    @asynccontextmanager
    async def upload_turn(cid: str):
        """One upload per client at a time. iOS background sessions can send several at once over HTTP/2, so a request
        that finds another in flight waits its turn (unread body and all) instead of failing."""
        entry = upload_turns.setdefault(cid, [asyncio.Lock(), 0])
        if entry[1] >= MAX_WAITING_UPLOADS:
            raise HTTPException(429, "one_at_a_time", headers={"Retry-After": "10"})
        entry[1] += 1
        try:
            try:
                await asyncio.wait_for(entry[0].acquire(), settings.upload_wait_seconds)
            except TimeoutError:
                raise HTTPException(429, "one_at_a_time", headers={"Retry-After": "10"})
            try:
                yield
            finally:
                entry[0].release()
        finally:
            entry[1] -= 1
            if entry[1] == 0:
                del upload_turns[cid]

    app.state.upload_turns = upload_turns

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

    def latest_seq(c) -> int:
        return c.execute("SELECT max(coalesce((SELECT max(seq) FROM photos), 0), coalesce((SELECT max(seq) FROM frame_events), 0))").fetchone()[0]

    def next_seq(c) -> int:
        # Milliseconds since the epoch, so it keeps increasing across restarts; shared by photos and frame events
        return max(int(time.time() * 1000), latest_seq(c) + 1)

    def frame_event(c, frame_id: str, kind: str, name: str | None = None) -> None:
        c.execute("INSERT INTO frame_events (seq, frame_client_id, type, name, at) VALUES (?,?,?,?,?)",
                  (next_seq(c), frame_id, kind, name, auth.iso(auth.now())))

    pending_alerts: set[asyncio.Task] = set()

    def notify_later(title: str, message: str) -> None:
        """Sends a Signal alert in the background so the request that caused it doesn't wait on Signal."""
        task = asyncio.create_task(alert(settings, title, message))
        pending_alerts.add(task)
        task.add_done_callback(pending_alerts.discard)

    async def wake_frames() -> None:
        async with inbox_cond:
            inbox_cond.notify_all()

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
            pending = c.execute("SELECT count(*) FROM photos WHERE immich_status = 'pending'").fetchone()[0]
            since = c.execute(immich.OLDEST_PENDING).fetchone()[0]
            failed = c.execute("SELECT count(*) FROM photos WHERE immich_status = 'failed'").fetchone()[0]
        oldest = int((auth.now() - datetime.fromisoformat(since)).total_seconds() // 60) if since else 0
        return {"ok": True, "pendingImmich": pending, "failedImmich": failed, "oldestPendingMinutes": oldest}

    @app.get("/p")
    def visitor_page():
        return FileResponse(STATIC / "p.html", headers=PAGE_HEADERS)

    @app.get("/p.js")
    def visitor_js():
        return FileResponse(STATIC / "p.js", media_type="text/javascript", headers=ASSET_HEADERS)

    @app.get("/dashboard")
    def dashboard_page():
        return FileResponse(STATIC / "dashboard.html", headers=PAGE_HEADERS)

    @app.get("/dashboard/app.js")
    def dashboard_js():
        return FileResponse(STATIC / "dashboard.js", media_type="text/javascript", headers=ASSET_HEADERS)

    @app.get("/dashboard/app.css")
    def dashboard_css():
        return FileResponse(STATIC / "dashboard.css", media_type="text/css", headers=ASSET_HEADERS)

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
                    person = person_of(c, person_id)
                    frame_event(c, frame_id, "joined", person["name"])
            except HTTPException:
                record_failure(request)
                raise
        await wake_frames()
        notify_later("athena: new phone paired",
                    f"New {body.platform or 'phone'} client {client_id} paired. Revoke: python -m athena_hub.admin revoke {client_id}")
        return {"token": token, "clientId": client_id, "person": person, "isAdmin": person_id in settings.admin_persons}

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
                    frame_event(c, frame_id, "visitor")
            except HTTPException:
                record_failure(request)
                raise
        await wake_frames()
        notify_later("athena: visitor upload session", "Someone opened the visitor upload page with the frame's code.")
        return {"token": token, "expiresAt": expires}

    # ---- Browsers -------------------------------------------------------------------

    @app.post("/v1/web/pair", status_code=201, dependencies=[Depends(csrf)])
    async def web_pair(body: WebPairRequest, request: Request, response: Response):
        check_guessing(request)
        with db.closing(conn()) as c:
            try:
                with db.transaction(c):
                    frame_id = redeem_code(c, body.code)
                    person_id = auth.create_person(c, clean_name(body.personName, 40))
                    # The bearer token is thrown away: browsers only ever hold a session cookie
                    client_id, _ = auth.create_client(c, "browser", clean_name(body.deviceName, 60), person_id, "web")
                    session = auth.create_session(c, client_id)
                    auth.audit(c, frame_id, "web_pair", client_id)
                    person = person_of(c, person_id)
                    frame_event(c, frame_id, "joined", person["name"])
            except HTTPException:
                record_failure(request)
                raise
        await wake_frames()
        set_session(response, session)
        notify_later("athena: new browser paired",
                    f"New browser client {client_id} paired. Revoke: python -m athena_hub.admin revoke {client_id}")
        return {"clientId": client_id, "person": person, "isAdmin": person_id in settings.admin_persons}

    @app.post("/v1/web/passkey/register/options")
    def passkey_register_options(client=Depends(require("dashboard"))):
        with db.closing(conn()) as c, db.transaction(c):
            person = c.execute("SELECT id, name, webauthn_user_id FROM people WHERE id = ?", (client["person_id"],)).fetchone()
            if person is None:
                raise HTTPException(400, "no_person")
            # One random WebAuthn user id per person, so re-registering on the same authenticator replaces the old passkey
            user_id = person["webauthn_user_id"]
            if not user_id:
                user_id = web.bytes_to_base64url(secrets.token_bytes(32))
                c.execute("UPDATE people SET webauthn_user_id = ? WHERE id = ?", (user_id, person["id"]))
            exclude = [r[0] for r in c.execute("SELECT credential_id FROM passkeys WHERE person_id = ?", (person["id"],))]
            challenge = web.store_challenge(c, "register", client["id"])
        return Response(web.registration_options(settings, challenge, user_id, person["name"], exclude),
                        media_type="application/json", headers={"Cache-Control": "no-store"})

    @app.post("/v1/web/passkey/register/verify", status_code=201)
    def passkey_register_verify(body: CredentialRequest, client=Depends(require("dashboard"))):
        with db.closing(conn()) as c:
            with db.transaction(c):
                challenge = web.take_challenge(c, body.credential, "register", client["id"])
            verified = web.verify_registration(settings, body.credential, challenge)
            try:
                with db.transaction(c):
                    # The passkey keeps the user handle its options carried, which is its person's. Should this browser
                    # have joined someone else meanwhile, that handle is no longer the one it would get.
                    row = c.execute("SELECT cl.person_id, pe.webauthn_user_id FROM clients cl JOIN people pe ON pe.id = cl.person_id"
                                    " WHERE cl.id = ?", (client["id"],)).fetchone()
                    if row is None or row["person_id"] != client["person_id"]:
                        raise web.bad_credential()
                    handle = row["webauthn_user_id"]
                    c.execute("INSERT INTO passkeys (credential_id, client_id, person_id, public_key, sign_count, created_at, user_handle)"
                              " VALUES (?,?,?,?,?,?,?)",
                              (web.bytes_to_base64url(verified.credential_id), client["id"], client["person_id"],
                               verified.credential_public_key, verified.sign_count, auth.iso(auth.now()), handle))
                    auth.audit(c, client["id"], "passkey_register", client["id"])
            except sqlite3.IntegrityError:
                raise HTTPException(409, "already_registered")
        return Response(status_code=201)

    @app.post("/v1/web/passkey/login/options", dependencies=[Depends(csrf)])
    def passkey_login_options(request: Request):
        if not login_options_by_ip.hit(ip_key(request)):
            raise HTTPException(429, "rate_limited", headers={"Retry-After": "60"})
        with db.closing(conn()) as c, db.transaction(c):
            challenge = web.store_challenge(c, "login")
        return Response(web.login_options(settings, challenge), media_type="application/json", headers={"Cache-Control": "no-store"})

    @app.post("/v1/web/passkey/login/verify", dependencies=[Depends(csrf)])
    def passkey_login_verify(body: CredentialRequest, response: Response):
        cred_id = web.credential_id(body.credential)
        with db.closing(conn()) as c:
            with db.transaction(c):
                challenge = web.take_challenge(c, body.credential, "login")
            # The session belongs to the browser that registered the passkey, so revoking that browser shuts this out too.
            # The user handle is the one the passkey was made with: a browser that joined another person since keeps
            # logging in with it, as that person.
            row = c.execute("SELECT pk.client_id, pk.public_key, pk.sign_count, pk.user_handle, cl.person_id FROM passkeys pk"
                            " JOIN clients cl ON cl.id = pk.client_id"
                            " WHERE pk.credential_id = ? AND cl.revoked_at IS NULL", (cred_id,)).fetchone()
            handle = web.user_handle(body.credential)
            if row is None or (handle is not None and handle != row["user_handle"]):
                raise web.bad_credential()
            sign_count = web.verify_login(settings, body.credential, challenge, row["public_key"], row["sign_count"])
            with db.transaction(c):
                c.execute("UPDATE passkeys SET sign_count = ?, last_used_at = ? WHERE credential_id = ?", (sign_count, auth.iso(auth.now()), cred_id))
                session = auth.create_session(c, row["client_id"])
                auth.audit(c, row["client_id"], "passkey_login", row["client_id"])
                person = person_of(c, row["person_id"])
        set_session(response, session)
        return {"clientId": row["client_id"], "person": person, "isAdmin": row["person_id"] in settings.admin_persons}

    @app.post("/v1/web/logout", status_code=204, dependencies=[Depends(csrf)])
    def logout(request: Request):
        if token := request.cookies.get(SESSION_COOKIE):
            with db.closing(conn()) as c:
                auth.end_session(c, token)
        response = Response(status_code=204)
        clear_session(response)
        return response

    # ---- Linking devices to one person ----------------------------------------------

    def take_link_code(c, code: str):
        """Uses up a link code and returns its row. Failures all look the same, and count as guesses."""
        row = auth.find_link_code(c, code)
        if row is None or not auth.use_link_code(c, row):
            raise HTTPException(400, "invalid_code")
        return row

    @app.post("/v1/me/link-code", status_code=201)
    def link_code(client=Depends(require("me"))):
        if client["person_id"] is None:
            raise HTTPException(400, "no_person")
        with db.closing(conn()) as c, db.transaction(c):
            recent = c.execute("SELECT count(*) FROM link_codes WHERE person_id = ? AND created_at > ?",
                               (client["person_id"], auth.iso(auth.now() - timedelta(hours=1)))).fetchone()[0]
            if recent >= 10:
                raise HTTPException(429, "rate_limited")
            code = auth.create_link_code(c, client)
            auth.audit(c, client["id"], "link_code", str(client["person_id"]))
        return {"code": code, "expiresInS": int(auth.LINK_CODE_TTL.total_seconds())}

    @app.post("/v1/link", status_code=201)
    async def link(body: LinkRequest, request: Request):
        """A new phone joins the person whose device made the code, instead of becoming someone new."""
        check_guessing(request)
        with db.closing(conn()) as c:
            try:
                with db.transaction(c):
                    code = take_link_code(c, body.code)
                    person_id = code["person_id"]
                    client_id, token = auth.create_client(c, "phone", clean_name(body.deviceName, 60), person_id, body.platform,
                                                          clean_name(body.appVersion, 20))
                    auth.audit(c, code["created_by_client"], "link", client_id)
                    person = person_of(c, person_id)
            except HTTPException:
                record_failure(request)
                raise
        notify_later("athena: new phone linked", f"New {body.platform} client {client_id} joined person {person_id} with a link code."
                                                 f" Revoke: python -m athena_hub.admin revoke {client_id}")
        return {"token": token, "clientId": client_id, "person": person, "isAdmin": person_id in settings.admin_persons}

    @app.post("/v1/web/link", status_code=201, dependencies=[Depends(csrf)])
    async def web_link(body: WebLinkRequest, request: Request, response: Response):
        """A new browser joins the person whose device made the code. It should then register a passkey."""
        check_guessing(request)
        with db.closing(conn()) as c:
            try:
                with db.transaction(c):
                    code = take_link_code(c, body.code)
                    person_id = code["person_id"]
                    client_id, _ = auth.create_client(c, "browser", clean_name(body.deviceName, 60), person_id, "web")
                    session = auth.create_session(c, client_id)
                    auth.audit(c, code["created_by_client"], "web_link", client_id)
                    person = person_of(c, person_id)
            except HTTPException:
                record_failure(request)
                raise
        set_session(response, session)
        notify_later("athena: new browser linked", f"New browser client {client_id} joined person {person_id} with a link code."
                                                   f" Revoke: python -m athena_hub.admin revoke {client_id}")
        return {"clientId": client_id, "person": person, "isAdmin": person_id in settings.admin_persons}

    @app.post("/v1/me/join")
    async def join(body: CodeRequest, request: Request, client=Depends(require("me"))):
        """The calling device moves to the code's person. If that leaves its old person with no active device, the old
        person is merged into the new one (see auth.merge_people); otherwise only this device moves."""
        if client["person_id"] is None:
            raise HTTPException(400, "no_person")
        check_guessing(request)
        with db.closing(conn()) as c:
            try:
                with db.transaction(c):
                    code = auth.find_link_code(c, body.code)
                    if code is None:
                        raise HTTPException(400, "invalid_code")
                    # Read again inside the transaction: another join from this device may have just moved it
                    old = c.execute("SELECT person_id FROM clients WHERE id = ?", (client["id"],)).fetchone()[0]
                    into = code["person_id"]
                    # Left unused, so the code still works for the device it was meant for
                    if old == into:
                        raise HTTPException(409, "same_person")
                    if not auth.use_link_code(c, code):
                        raise HTTPException(400, "invalid_code")
                    auth.move_client(c, client["id"], into)
                    auth.audit(c, client["id"], "client_joined", f"{client['id']}:{old}->{into}")
                    merged = c.execute("SELECT 1 FROM clients WHERE person_id = ? AND revoked_at IS NULL", (old,)).fetchone() is None
                    if merged:
                        auth.merge_people(c, old, into, client["id"])
                    person = person_of(c, into)
            except HTTPException as exc:
                if exc.detail == "invalid_code":
                    record_failure(request)
                raise
        notify_later("athena: device joined another person", f"Client {client['id']} moved from person {old} to person {into}"
                                                             + (f"; person {old} was merged into {into}." if merged else "."))
        return {"person": person, "isAdmin": into in settings.admin_persons, "merged": merged}

    # ---- Phones ---------------------------------------------------------------------

    def immich_key_state(c, person_id) -> dict:
        """Whether this person can set their own Immich key, and whether they have. Never the key itself."""
        row = c.execute("SELECT immich_key_enc, immich_key_status FROM people WHERE id = ?", (person_id,)).fetchone()
        status, is_set = "ok", bool(row and row["immich_key_enc"])
        if is_set:
            try:
                secretbox.decrypt(settings.secrets_key, row["immich_key_enc"])
                status = row["immich_key_status"] or "ok"
            except secretbox.Unreadable:
                status = "unreadable"
        return {"available": settings.personal_keys_enabled, "set": is_set, "status": status}

    @app.get("/v1/me")
    def me(client=Depends(require("me"))):
        with db.closing(conn()) as c:
            person = person_of(c, client["person_id"])
            key = immich_key_state(c, client["person_id"])
        return {"clientId": client["id"], "deviceName": client["name"], "person": person, "isAdmin": is_admin(client), "immichKey": key}

    @app.patch("/v1/me")
    def update_me(body: MeUpdate, client=Depends(require("me"))):
        with db.closing(conn()) as c, db.transaction(c):
            if body.deviceName:
                c.execute("UPDATE clients SET name = ? WHERE id = ?", (clean_name(body.deviceName, 60), client["id"]))
            if body.personName and client["person_id"]:
                c.execute("UPDATE people SET name = ? WHERE id = ?", (clean_name(body.personName, 40), client["person_id"]))
        return me(client)

    @app.put("/v1/me/immich-key")
    async def put_immich_key(body: ImmichKey, client=Depends(require("me"))):
        """The caller's own Immich API key: photos they send then upload to their account (and the household album).
        Checked against Immich first, then stored encrypted. Never returned, logged or echoed in an error."""
        if not settings.personal_keys_enabled:
            raise HTTPException(503, "not_configured")
        if client["person_id"] is None:
            raise HTTPException(400, "no_person")
        key = body.key.strip()
        if not IMMICH_KEY_RE.fullmatch(key):
            raise HTTPException(422, "invalid_key")
        if not immich_key_sets.hit(client["id"]):
            raise HTTPException(429, "rate_limited", headers={"Retry-After": "600"})
        try:
            await immich.check_key(settings, key, transport=app.state.immich_transport)
        except immich.KeyCheck as exc:
            raise HTTPException(502 if exc.code == "immich_unreachable" else 422, exc.code) from None
        sealed = secretbox.encrypt(settings.secrets_key, key)
        with db.closing(conn()) as c, db.transaction(c):
            # Read again: a device revoked while Immich was checking the key must not leave one behind
            fresh = c.execute("SELECT revoked_at, person_id FROM clients WHERE id = ?", (client["id"],)).fetchone()
            if fresh is None or fresh["revoked_at"] is not None:
                raise HTTPException(401, "unauthorized")
            # Or one that joined another person meanwhile: the key would land on someone it wasn't saved for
            if fresh["person_id"] != client["person_id"]:
                raise HTTPException(409, "person_changed")
            c.execute("UPDATE people SET immich_key_enc = ? WHERE id = ?", (sealed, client["person_id"]))
            auth.immich_key_changed(c, client["person_id"])
            auth.audit(c, client["id"], "immich_key_set", str(client["person_id"]))
            return {"immichKey": immich_key_state(c, client["person_id"])}

    @app.delete("/v1/me/immich-key", status_code=204)
    def delete_immich_key(client=Depends(require("me"))):
        if client["person_id"] is None:
            raise HTTPException(400, "no_person")
        with db.closing(conn()) as c, db.transaction(c):
            if c.execute("UPDATE people SET immich_key_enc = NULL WHERE id = ? AND immich_key_enc IS NOT NULL",
                         (client["person_id"],)).rowcount:
                auth.immich_key_changed(c, client["person_id"])
                auth.audit(c, client["id"], "immich_key_clear", str(client["person_id"]))
        return Response(status_code=204)

    @app.delete("/v1/me", status_code=204)
    def unpair(client=Depends(require("me"))):
        with db.closing(conn()) as c, db.transaction(c):
            auth.revoke_client(c, client["id"], client["id"], "unpair")
        response = Response(status_code=204)
        if client["kind"] == "browser":
            clear_session(response)
        return response

    def my_photo(c, client, photo_id: str):
        """A photo the caller may manage: sent from any of their person's devices, or any photo for an admin.
        Anything else looks missing."""
        row = c.execute("SELECT * FROM photos WHERE id = ?", (photo_id,)).fetchone()
        if row is None or not (is_admin(client) or (client["person_id"] is not None and row["person_id"] == client["person_id"])):
            raise HTTPException(404, "not_found")
        return row

    @app.get("/v1/me/photos")
    def my_photos(limit: int = 50, client=Depends(require("me"))):
        with db.closing(conn()) as c:
            # AiMOR photos an admin added to Immich were never sent from their devices, and have no preview
            rows = c.execute("SELECT id, seq, received_at, immich_status, hidden_at FROM photos WHERE person_id = ? AND source != 'aimor'"
                             " ORDER BY seq DESC LIMIT ?",
                             (client["person_id"], max(1, min(limit, 200)))).fetchall()
        return {"items": [{"id": r["id"], "seq": r["seq"], "receivedAt": r["received_at"], "immich": r["immich_status"],
                           "hidden": r["hidden_at"] is not None, "thumbUrl": f"/v1/me/photos/{r['id']}/thumb.jpg"} for r in rows]}

    @app.get("/v1/me/photos/{photo_id}/thumb.jpg")
    async def my_photo_thumb(photo_id: str, client=Depends(require("me"))):
        with db.closing(conn()) as c:
            row = my_photo(c, client, photo_id)
        # Display copies beyond the newest few are deleted by retention, and the thumbnail goes with them
        if not row["display_path"] or not Path(row["display_path"]).exists():
            raise HTTPException(404, "not_found")
        try:
            jpeg = await run_in_threadpool(images.thumbnail, row["display_path"])
        except Exception:
            raise HTTPException(404, "not_found")
        return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})

    @app.post("/v1/me/photos/{photo_id}/hide", status_code=204)
    def my_photo_hide(photo_id: str, client=Depends(require("me"))):
        with db.closing(conn()) as c, db.transaction(c):
            my_photo(c, client, photo_id)
            c.execute("UPDATE photos SET hidden_at = coalesce(hidden_at, ?) WHERE id = ?", (auth.iso(auth.now()), photo_id))
            auth.audit(c, client["id"], "hide", photo_id)
        return Response(status_code=204)

    @app.get("/v1/me/feedback")
    def my_feedback(client=Depends(require("me"))):
        with db.closing(conn()) as c:
            rows = c.execute("SELECT f.* FROM feedback f JOIN clients cl ON cl.id = f.client_id WHERE cl.person_id = ?"
                             " ORDER BY f.received_at DESC LIMIT 100", (client["person_id"],)).fetchall()
        return {"items": [{"id": r["id"], "receivedAt": r["received_at"], "category": r["category"], "text": r["text"],
                           "status": r["status"], "statusNote": r["status_note"], "statusUpdatedAt": r["status_updated_at"]} for r in rows]}

    @app.post("/v1/photos", status_code=201)
    async def upload_photo(request: Request, response: Response, client=Depends(require("photos:upload")),
                           idempotency_key: str | None = Header(default=None, max_length=100)):
        async with upload_turn(client["id"]):
            return await store_upload(request, response, client, idempotency_key)

    async def store_upload(request: Request, response: Response, client, idempotency_key: str | None):
        """Runs in the client's upload turn, so the checks below see every earlier upload from it."""
        cid = client["id"]
        with db.closing(conn()) as c:
            if idempotency_key:
                row = c.execute("SELECT id, seq, sha1 FROM photos WHERE client_id = ? AND idempotency_key = ?", (cid, idempotency_key)).fetchone()
                if row:
                    response.status_code = 200
                    return dict(row)
            # Read again: the row from auth predates any uploads this request waited behind, or a revoke while it waited
            fresh = c.execute("SELECT uploads_left, revoked_at FROM clients WHERE id = ?", (cid,)).fetchone()
            if fresh is None or fresh["revoked_at"] is not None:
                raise HTTPException(401, "unauthorized")
            today = c.execute("SELECT count(*) FROM photos WHERE client_id = ? AND received_at > ?",
                              (cid, auth.iso(auth.now() - timedelta(days=1)))).fetchone()[0]
            web_today = 0
            if client["kind"] == "web":
                # All visitors together get a daily budget per frame
                web_today = c.execute("SELECT count(*) FROM photos p JOIN clients cl ON cl.id = p.client_id WHERE cl.kind = 'web'"
                                      " AND cl.issued_by = ? AND p.received_at > ?",
                                      (client["issued_by"], auth.iso(auth.now() - timedelta(days=1)))).fetchone()[0]
        if (today >= settings.photos_per_day or web_today >= settings.web_photos_per_day
                or (fresh["uploads_left"] is not None and fresh["uploads_left"] <= 0)):
            raise HTTPException(429, "daily_limit")
        floor = settings.min_free_bytes * (2 if client["kind"] == "web" else 1)
        if shutil.disk_usage(data).free < floor:
            raise HTTPException(507, "low_disk")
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
                        seq = next_seq(c)
                        display = dirs["display"] / f"{seq}.jpg"
                        display.write_bytes(jpeg)
                        # The person as of now, in this transaction: the device may have joined another person while the
                        # upload waited its turn or streamed in (a merge already moved this person's earlier photos)
                        person_id = c.execute("SELECT person_id FROM clients WHERE id = ?", (cid,)).fetchone()["person_id"]
                        c.execute("INSERT INTO photos (id, seq, sha1, client_id, person_id, source, mime, bytes, received_at, taken_at,"
                                  " idempotency_key, original_path, display_path, immich_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'pending')",
                                  (photo_id, seq, sha1.hexdigest(), cid, person_id, source, mime, size, auth.iso(auth.now()), taken,
                                   idempotency_key, str(original), str(display)))
                        if fresh["uploads_left"] is not None:
                            c.execute("UPDATE clients SET uploads_left = uploads_left - 1 WHERE id = ?", (cid,))
                    inbox_cond.notify_all()
            except BaseException:
                original.unlink(missing_ok=True)
                if display is not None:
                    display.unlink(missing_ok=True)
                raise
            return {"id": photo_id, "seq": seq, "sha1": sha1.hexdigest()}
        finally:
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
            # Read in the transaction, not from auth: a join may have moved this device since the request started
            person_id = c.execute("SELECT person_id FROM clients WHERE id = ?", (client["id"],)).fetchone()["person_id"]
            for cal in body.calendars:
                cur = c.execute("INSERT INTO calendars (client_id, person_id, external_id, name, colour, mode, last_synced_at) VALUES (?,?,?,?,?,?,?)",
                                (client["id"], person_id, cal.id, cal.name, cal.colour, cal.mode, stamp))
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

    # ---- Over-the-air updates for the companion app ---------------------------------

    @app.put("/v1/updates/assets/{key}", status_code=201)
    async def put_update_file(key: str, request: Request, response: Response, client=Depends(require("updates:publish"))):
        """One file of an update, named by the hex SHA-256 of its bytes. Sending a file the hub already has is a no-op."""
        if not UPDATE_KEY_RE.fullmatch(key):
            raise HTTPException(400, "bad_key")
        content_type = request.headers.get("content-type") or "application/octet-stream"
        if len(content_type) > 100 or not CONTENT_TYPE_RE.fullmatch(content_type):
            raise HTTPException(400, "bad_content_type")
        path = dirs["updates"] / key
        with db.closing(conn()) as c:
            if c.execute("SELECT 1 FROM update_assets WHERE key = ?", (key,)).fetchone() and path.exists():
                response.status_code = 200
                return {"key": key}
        if shutil.disk_usage(data).free < settings.min_free_bytes:
            raise HTTPException(507, "low_disk")
        tmp = dirs["tmp"] / secrets.token_hex(8)
        try:
            digest, size = hashlib.sha256(), 0
            with tmp.open("wb") as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > settings.max_update_asset_bytes:
                        raise HTTPException(413, "too_large")
                    digest.update(chunk)
                    f.write(chunk)
            if digest.hexdigest() != key:
                raise HTTPException(400, "hash_mismatch")
            # Two uploads of one key carry the same bytes, so it doesn't matter whose rename lands last
            tmp.rename(path)
            with db.closing(conn()) as c, db.transaction(c):
                added = c.execute("INSERT INTO update_assets (key, content_type, size, created_at) VALUES (?,?,?,?)"
                                  " ON CONFLICT (key) DO NOTHING", (key, content_type, size, auth.iso(auth.now()))).rowcount == 1
                if added:
                    auth.audit(c, client["id"], "update_asset", key)
        finally:
            tmp.unlink(missing_ok=True)
        response.status_code = 201 if added else 200
        return {"key": key}

    @app.post("/v1/updates", status_code=201)
    def publish_update(body: PublishUpdate, client=Depends(require("updates:publish"))):
        """Stores a manifest CI built and signed. The hub never signs or changes it; the app checks the signature."""
        if len(body.signature) > 2048 or not SIGNATURE_RE.fullmatch(body.signature):
            raise HTTPException(400, "bad_signature")
        update_id, keys = check_manifest(body.manifest, body.runtimeVersion)
        with db.closing(conn()) as c, db.transaction(c):
            for key in keys:
                if c.execute("SELECT 1 FROM update_assets WHERE key = ?", (key,)).fetchone() is None or not (dirs["updates"] / key).exists():
                    raise HTTPException(400, "unknown_asset")
            try:
                c.execute("INSERT INTO updates (id, platform, runtime_version, manifest, signature, created_at) VALUES (?,?,?,?,?,?)",
                          (update_id, body.platform, body.runtimeVersion, body.manifest, body.signature, auth.iso(auth.now())))
            except sqlite3.IntegrityError:
                raise HTTPException(409, "already_published")
            auth.audit(c, client["id"], "update_publish", update_id)
        return {"id": update_id}

    @app.get("/v1/updates/manifest")
    def update_manifest(request: Request):
        """What expo-updates asks for on launch. No auth: the app checks before it is paired."""
        if not update_checks_by_ip.hit(ip_key(request)):
            raise HTTPException(429, "rate_limited", headers={"Retry-After": "60"})
        platform = request.headers.get("expo-platform") or request.query_params.get("platform")
        runtime = request.headers.get("expo-runtime-version") or request.query_params.get("runtime-version")
        if platform not in ("android", "ios"):
            raise HTTPException(400, "bad_platform")
        if not runtime or len(runtime) > 200:
            raise HTTPException(400, "bad_runtime_version")
        with db.closing(conn()) as c:
            # created_at is to the second, so two quick publishes can tie; rowid keeps them in publish order
            row = c.execute("SELECT manifest, signature FROM updates WHERE platform = ? AND runtime_version = ?"
                            " ORDER BY created_at DESC, rowid DESC LIMIT 1", (platform, runtime)).fetchone()
        if row is None:
            return Response(status_code=204, headers=EXPO_HEADERS)
        content, boundary = update_multipart(row["manifest"], row["signature"])
        return Response(content, media_type=f"multipart/mixed; boundary={boundary}", headers=EXPO_HEADERS)

    @app.get("/v1/updates/assets/{key}")
    def update_file(key: str, request: Request):
        if not update_files_by_ip.hit(ip_key(request)):
            raise HTTPException(429, "rate_limited", headers={"Retry-After": "60"})
        row = None
        if UPDATE_KEY_RE.fullmatch(key):
            with db.closing(conn()) as c:
                row = c.execute("SELECT content_type FROM update_assets WHERE key = ?", (key,)).fetchone()
        if row is None or not (dirs["updates"] / key).exists():
            raise HTTPException(404, "not_found")
        return FileResponse(dirs["updates"] / key, media_type=row["content_type"], headers=UPDATE_FILE_HEADERS)

    # ---- Frame app releases ---------------------------------------------------------

    def newest_frame_release(c) -> dict | None:
        row = c.execute("SELECT r.version_code, r.version_name, r.asset_key, a.size FROM frame_releases r"
                        " JOIN update_assets a ON a.key = r.asset_key ORDER BY r.version_code DESC LIMIT 1").fetchone()
        if row is None:
            return None
        return {"versionCode": row["version_code"], "versionName": row["version_name"], "sha256": row["asset_key"],
                "size": row["size"], "url": f"/v1/updates/assets/{row['asset_key']}"}

    @app.post("/v1/frame/releases", status_code=201)
    def publish_frame_release(body: PublishFrameRelease, client=Depends(require("updates:publish"))):
        """A frame APK CI built and signed, already sent with PUT /v1/updates/assets. Android itself refuses an APK signed
        with another key or a downgrade, so the hub only checks that it has the file and that the version goes up."""
        if not UPDATE_KEY_RE.fullmatch(body.key):
            raise HTTPException(400, "bad_key")
        with db.closing(conn()) as c, db.transaction(c):
            if c.execute("SELECT 1 FROM update_assets WHERE key = ?", (body.key,)).fetchone() is None or not (dirs["updates"] / body.key).exists():
                raise HTTPException(400, "unknown_asset")
            newest = c.execute("SELECT max(version_code) FROM frame_releases").fetchone()[0]
            if newest is not None and body.versionCode <= newest:
                raise HTTPException(409, "not_newer")
            c.execute("INSERT INTO frame_releases (version_code, version_name, asset_key, created_at) VALUES (?,?,?,?)",
                      (body.versionCode, body.versionName, body.key, auth.iso(auth.now())))
            auth.audit(c, client["id"], "frame_release", str(body.versionCode))
            return newest_frame_release(c)

    @app.get("/v1/frame/release")
    def frame_release(client=Depends(require("release:read"))):
        with db.closing(conn()) as c:
            release = newest_frame_release(c)
        if release is None:
            return Response(status_code=204, headers={"Cache-Control": "no-store"})
        return JSONResponse(release, headers={"Cache-Control": "no-store"})

    # ---- Admin (an admin person's phone or browser) ---------------------------------

    @app.get("/v1/admin/clients")
    def admin_clients(client=Depends(require_admin)):
        with db.closing(conn()) as c:
            # Visitor sessions that have ended can't do anything any more, so they're only noise here
            rows = c.execute("SELECT cl.id, cl.kind, cl.name, cl.platform, cl.last_seen_at, cl.created_at, cl.revoked_at,"
                             " pe.id AS pid, pe.name AS pname, pe.colour AS pcolour FROM clients cl LEFT JOIN people pe ON pe.id = cl.person_id"
                             " WHERE NOT (cl.kind = 'web' AND (cl.revoked_at IS NOT NULL OR cl.expires_at < ?))"
                             " ORDER BY cl.created_at DESC LIMIT 500", (auth.iso(auth.now()),)).fetchall()
        return {"items": [{"id": r["id"], "kind": r["kind"], "name": r["name"], "platform": r["platform"],
                           "person": {"id": r["pid"], "name": r["pname"], "colour": r["pcolour"]} if r["pid"] else None,
                           "lastSeenAt": r["last_seen_at"], "createdAt": r["created_at"], "revoked": r["revoked_at"] is not None}
                          for r in rows]}

    @app.post("/v1/admin/clients/{target}/revoke", status_code=204)
    def admin_revoke(target: str, client=Depends(require_admin)):
        with db.closing(conn()) as c, db.transaction(c):
            if c.execute("SELECT 1 FROM clients WHERE id = ?", (target,)).fetchone() is None:
                raise HTTPException(404, "not_found")
            auth.revoke_client(c, target, client["id"], "admin_revoke")
        return Response(status_code=204)

    def frame_settings(c) -> dict:
        row = c.execute("SELECT value FROM settings WHERE key = 'frame'").fetchone()
        return json.loads(row[0]) if row else {}

    @app.get("/v1/admin/frame-settings")
    def admin_frame_settings(client=Depends(require_admin)):
        with db.closing(conn()) as c:
            return frame_settings(c)

    @app.put("/v1/admin/frame-settings")
    def admin_put_frame_settings(body: web.FrameSettings, client=Depends(require_admin)):
        value = body.model_dump(exclude_none=True)
        with db.closing(conn()) as c, db.transaction(c):
            c.execute("INSERT INTO settings (key, value, updated_at) VALUES ('frame', ?, ?)"
                      " ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                      (json.dumps(value), auth.iso(auth.now())))
            auth.audit(c, client["id"], "frame_settings")
        return value

    # ---- AiMOR photos (admin) -------------------------------------------------------

    def aimor_row(c, sha1: str):
        row = c.execute("SELECT * FROM aimor_photos WHERE sha1 = ?", (sha1,)).fetchone() if SHA1_RE.fullmatch(sha1) else None
        if row is None:
            raise HTTPException(404, "not_found")
        return row

    @app.get("/v1/admin/aimor")
    def admin_aimor(client=Depends(require_admin)):
        """The photos in the frame's AiMOR app that the hub has a copy of: newly seen first, then in the frame's order."""
        with db.closing(conn()) as c:
            rows = c.execute("SELECT a.sha1, a.name, a.bytes, p.immich_status FROM aimor_photos a LEFT JOIN photos p ON p.id = a.photo_id"
                             " WHERE a.original_path IS NOT NULL ORDER BY a.reported_at DESC, a.rowid").fetchall()
        return {"items": [{"sha1": r["sha1"], "name": r["name"], "bytes": r["bytes"], "thumbUrl": f"/v1/admin/aimor/{r['sha1']}/thumb.jpg",
                           "immich": r["immich_status"]} for r in rows]}

    @app.get("/v1/admin/aimor/{sha1}/thumb.jpg")
    def admin_aimor_thumb(sha1: str, client=Depends(require_admin)):
        with db.closing(conn()) as c:
            row = aimor_row(c, sha1)
        if not row["thumb_path"] or not Path(row["thumb_path"]).is_file():
            raise HTTPException(404, "not_found")
        return FileResponse(row["thumb_path"], media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})

    async def retry_aimor(client, row, photo) -> dict:
        """A failed upload from the start, with its original copied again from the AiMOR one if retention deleted it."""
        original = Path(photo["original_path"] or dirs["originals"] / f"{photo['id']}.{images.EXTENSIONS.get(photo['mime'], 'jpg')}")
        if not original.is_file():
            if not row["original_path"] or not Path(row["original_path"]).is_file():
                raise HTTPException(404, "not_found")
            if shutil.disk_usage(data).free < settings.min_free_bytes:
                raise HTTPException(507, "low_disk")
            tmp = dirs["tmp"] / secrets.token_hex(8)
            try:
                await run_in_threadpool(shutil.copyfile, row["original_path"], tmp)
                tmp.rename(original)
            finally:
                tmp.unlink(missing_ok=True)
        with db.closing(conn()) as c, db.transaction(c):
            # Only once, if two clicks land together
            if c.execute("UPDATE photos SET immich_status = 'pending', original_path = ?, attempts = 0, next_attempt_at = NULL, last_error = NULL,"
                         " failed_at = NULL, immich_asset_id = NULL, immich_uploader = NULL, key_refusals = 0, key_refused_at = NULL"
                         " WHERE id = ? AND immich_status = 'failed'", (str(original), photo["id"])).rowcount:
                auth.audit(c, client["id"], "aimor_immich_retry", row["sha1"])
            status = c.execute("SELECT immich_status FROM photos WHERE id = ?", (photo["id"],)).fetchone()[0]
        return {"photoId": photo["id"], "immich": status}

    @app.post("/v1/admin/aimor/{sha1}/immich")
    async def admin_aimor_to_immich(sha1: str, response: Response, client=Depends(require_admin)):
        """Copies an AiMOR photo into the upload queue as the admin's own photo. It never reaches the frame's inbox
        (it has no display copy). Adding one that was already added returns its status, after retrying it if it failed."""
        with db.closing(conn()) as c:
            row = aimor_row(c, sha1)
            photo = c.execute("SELECT id, immich_status, original_path, mime FROM photos WHERE id = ?", (row["photo_id"],)).fetchone()
        if row["photo_id"] and (photo is None or photo["immich_status"] != "failed"):
            response.status_code = 200
            return {"photoId": row["photo_id"], "immich": photo["immich_status"] if photo else None}
        if not settings.immich_enabled:
            raise HTTPException(503, "not_configured")
        if photo:
            response.status_code = 200
            return await retry_aimor(client, row, photo)
        if not row["original_path"] or not Path(row["original_path"]).is_file():
            raise HTTPException(404, "not_found")
        if shutil.disk_usage(data).free < settings.min_free_bytes:
            raise HTTPException(507, "low_disk")
        photo_id = "p_" + secrets.token_hex(8)
        original = dirs["originals"] / f"{photo_id}.{images.EXTENSIONS.get(row['mime'], 'jpg')}"
        stored = False
        try:
            await run_in_threadpool(shutil.copyfile, row["original_path"], original)
            taken = await run_in_threadpool(images.capture_time, original)
            with db.closing(conn()) as c, db.transaction(c):
                # Another admin's click (or a sync dropping the photo) may have landed while this one copied
                fresh = c.execute("SELECT photo_id FROM aimor_photos WHERE sha1 = ?", (sha1,)).fetchone()
                if fresh is None:
                    raise HTTPException(404, "not_found")
                if fresh["photo_id"]:
                    status = c.execute("SELECT immich_status FROM photos WHERE id = ?", (fresh["photo_id"],)).fetchone()
                    response.status_code = 200
                    return {"photoId": fresh["photo_id"], "immich": status[0] if status else None}
                c.execute("INSERT INTO photos (id, seq, sha1, client_id, person_id, source, mime, bytes, received_at, taken_at,"
                          " original_path, display_path, immich_status) VALUES (?,?,?,?,?,'aimor',?,?,?,?,?,NULL,'pending')",
                          (photo_id, next_seq(c), sha1, client["id"], client["person_id"], row["mime"], row["bytes"],
                           auth.iso(auth.now()), taken, str(original)))
                c.execute("UPDATE aimor_photos SET photo_id = ? WHERE sha1 = ?", (photo_id, sha1))
                auth.audit(c, client["id"], "aimor_immich", sha1)
            stored = True
        finally:
            if not stored:
                original.unlink(missing_ok=True)
        response.status_code = 201
        return {"photoId": photo_id, "immich": "pending"}

    # ---- Frame ----------------------------------------------------------------------

    @app.get("/v1/frame/settings")
    def frame_settings_for_frame(client=Depends(require("settings:read"))):
        with db.closing(conn()) as c:
            return JSONResponse(frame_settings(c), headers={"Cache-Control": "no-store"})

    @app.get("/v1/frame/feedback")
    def frame_feedback(client=Depends(require("settings:read"))):
        """What the frame shows about feedback: that some arrived, and what's being built or has shipped. Only the status
        and the agent's own note: never the text, who sent it, or anything declined."""
        day, week = (auth.iso(auth.now() - timedelta(days=d)) for d in (1, 7))
        with db.closing(conn()) as c:
            rows = c.execute("SELECT id, status, status_note, COALESCE(status_updated_at, received_at) AS at FROM feedback"
                             " WHERE (status IN ('received', 'shipped') AND COALESCE(status_updated_at, received_at) > ?)"
                             " OR (status = 'building' AND status_updated_at > ?) ORDER BY at DESC LIMIT 20", (day, week)).fetchall()
        return JSONResponse({"items": [{"id": r["id"], "status": r["status"], "note": r["status_note"]} for r in rows]},
                            headers={"Cache-Control": "no-store"})

    def inbox_items(c, after: int, frame_id: str):
        rows = c.execute("SELECT p.seq, p.sha1, p.source, p.received_at, pe.name, pe.colour FROM photos p LEFT JOIN people pe ON pe.id = p.person_id"
                         " WHERE p.seq > ? AND p.hidden_at IS NULL AND p.display_path IS NOT NULL ORDER BY p.seq LIMIT 50", (after,)).fetchall()
        items = [{"seq": r["seq"], "type": "photo", "sha1": r["sha1"], "url": f"/v1/frame/photos/{r['seq']}.jpg", "source": r["source"],
                  "from": {"name": r["name"], "colour": r["colour"]} if r["name"] else None,
                  "ageS": int((auth.now() - datetime.fromisoformat(r["received_at"])).total_seconds())} for r in rows]
        # Events only go to the frame whose code was used
        events = c.execute("SELECT seq, type, name, at FROM frame_events WHERE seq > ? AND frame_client_id = ? ORDER BY seq LIMIT 50",
                           (after, frame_id)).fetchall()
        items += [{"seq": e["seq"], "type": e["type"], "name": e["name"],
                   "ageS": int((auth.now() - datetime.fromisoformat(e["at"])).total_seconds())} for e in events]
        return sorted(items, key=lambda i: i["seq"])[:50]

    @app.get("/v1/frame/inbox")
    async def frame_inbox(after: int = -1, client=Depends(require("inbox:read"))):
        with db.closing(conn()) as c:
            latest = latest_seq(c)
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
                    items = inbox_items(c, after, client["id"])
                    latest = latest_seq(c)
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

    @app.put("/v1/frame/aimor")
    async def frame_aimor_list(body: AimorList, client=Depends(require("aimor:write"))):
        """The frame's full list of AiMOR photos. New ones are recorded; ones no longer listed are forgotten with their
        files, except those added to Immich, which keep their row (so the link stays) and lose only the files.
        Returns the listed photos the hub has no original of, for the frame to upload. Admins hear about new ones."""
        missing, added = await run_in_threadpool(reconcile_aimor, body)
        # Not on the frame's first report, which lists everything already in AiMOR
        if added:
            notify_later("athena: new photos in AiMOR",
                         f"{added} new photo{'s' if added != 1 else ''} in the frame's AiMOR app. To add them to Immich, use the "
                         f"AiMOR tab on the dashboard: {settings.public_url}/dashboard")
        return {"missing": missing}

    def reconcile_aimor(body: AimorList) -> tuple[list[str], int]:
        """(listed photos without an original here, how many are new since an earlier report)"""
        listed: dict[str, AimorItem] = {}
        for item in body.items:
            if item.bytes > settings.max_photo_bytes:
                raise HTTPException(422, "too_large")
            listed.setdefault(item.sha1.lower(), item)
        stamp = auth.iso(auth.now())
        gone: list[str] = []
        with db.closing(conn()) as c, db.transaction(c):
            stored = {r["sha1"]: r for r in c.execute("SELECT sha1, original_path, thumb_path, photo_id FROM aimor_photos")}
            # New means never seen in any report, from any frame; the very first report only sets the baseline
            seen = {r[0] for r in c.execute("SELECT sha1 FROM aimor_seen")}
            added = sum(1 for sha1 in listed if sha1 not in seen) if seen else 0
            c.executemany("INSERT OR IGNORE INTO aimor_seen (sha1, first_seen) VALUES (?, ?)", [(sha1, stamp) for sha1 in listed])
            for sha1, item in listed.items():
                if sha1 in stored:
                    c.execute("UPDATE aimor_photos SET name = ? WHERE sha1 = ?", (aimor_name(item.name), sha1))
                else:
                    c.execute("INSERT INTO aimor_photos (sha1, name, bytes, reported_at) VALUES (?,?,?,?)",
                              (sha1, aimor_name(item.name), item.bytes, stamp))
            for sha1, row in stored.items():
                if sha1 in listed:
                    continue
                gone += [p for p in (row["original_path"], row["thumb_path"]) if p]
                if row["photo_id"]:
                    c.execute("UPDATE aimor_photos SET original_path = NULL, thumb_path = NULL, mime = NULL, uploaded_at = NULL"
                              " WHERE sha1 = ?", (sha1,))
                else:
                    c.execute("DELETE FROM aimor_photos WHERE sha1 = ?", (sha1,))
            have = dict(c.execute("SELECT sha1, original_path FROM aimor_photos WHERE original_path IS NOT NULL").fetchall())
        for path in gone:
            Path(path).unlink(missing_ok=True)
        return [sha1 for sha1 in listed if not (path := have.get(sha1)) or not Path(path).is_file()], added

    @app.put("/v1/frame/aimor/{sha1}", status_code=201)
    async def frame_aimor_upload(sha1: str, request: Request, response: Response, client=Depends(require("aimor:write"))):
        """The original of one listed AiMOR photo, named by the hex SHA-1 of its bytes. Sending one the hub has is a no-op."""
        if not SHA1_RE.fullmatch(sha1):
            raise HTTPException(400, "bad_sha1")
        with db.closing(conn()) as c:
            row = c.execute("SELECT original_path, bytes FROM aimor_photos WHERE sha1 = ?", (sha1,)).fetchone()
        if row is None:
            raise HTTPException(404, "not_listed")
        if row["original_path"] and Path(row["original_path"]).is_file():
            response.status_code = 200
            return {"sha1": sha1}
        def check_room(size: int) -> None:
            # A cap on all the AiMOR copies together, so a stolen frame token can't fill the disk
            with db.closing(conn()) as c:
                held = c.execute("SELECT coalesce(sum(bytes), 0) FROM aimor_photos WHERE original_path IS NOT NULL").fetchone()[0]
            if held + size > settings.max_aimor_bytes:
                raise HTTPException(507, "aimor_full")

        async with upload_turn(client["id"]):
            if shutil.disk_usage(data).free < settings.min_free_bytes:
                raise HTTPException(507, "low_disk")
            check_room(row["bytes"])
            tmp = dirs["tmp"] / secrets.token_hex(8)
            original = thumb = None
            stored = False
            try:
                digest, size, head = hashlib.sha1(), 0, b""
                with tmp.open("wb") as f:
                    async for chunk in request.stream():
                        size += len(chunk)
                        if size > settings.max_photo_bytes:
                            raise HTTPException(413, "too_large")
                        if len(head) < 16:
                            head = (head + chunk)[:16]
                        digest.update(chunk)
                        f.write(chunk)
                if digest.hexdigest() != sha1:
                    raise HTTPException(400, "hash_mismatch")
                check_room(size)
                mime = images.sniff(head)
                if mime is None:
                    raise HTTPException(415, "unsupported_type")
                async with decode_slots:
                    try:
                        jpeg = await run_in_threadpool(images.thumbnail, tmp, 480, None)
                    except (images.TooManyPixels, Image.DecompressionBombError, Image.DecompressionBombWarning):
                        raise HTTPException(422, "too_many_pixels")
                    except Exception:
                        raise HTTPException(422, "unreadable_image")
                original = dirs["aimor"] / f"{sha1}.{images.EXTENSIONS[mime]}"
                thumb = dirs["aimor"] / f"{sha1}.thumb.jpg"
                # Two uploads of one sha1 carry the same bytes, so it doesn't matter whose rename lands last
                tmp.rename(original)
                thumb.write_bytes(jpeg)
                with db.closing(conn()) as c, db.transaction(c):
                    # The photo may have left the list while it uploaded
                    n = c.execute("UPDATE aimor_photos SET mime = ?, bytes = ?, original_path = ?, thumb_path = ?, uploaded_at = ?"
                                  " WHERE sha1 = ?", (mime, size, str(original), str(thumb), auth.iso(auth.now()), sha1)).rowcount
                    if n != 1:
                        raise HTTPException(404, "not_listed")
                stored = True
            finally:
                tmp.unlink(missing_ok=True)
                if not stored:
                    for path in (original, thumb):
                        if path is not None:
                            path.unlink(missing_ok=True)
        return {"sha1": sha1}

    # ---- Feedback agent -------------------------------------------------------------

    @app.get("/v1/agent/feedback")
    def agent_feedback(limit: int = 50, client=Depends(require("feedback:read"))):
        with db.closing(conn()) as c:
            rows = c.execute("SELECT f.*, cl.person_id AS sender_person FROM feedback f LEFT JOIN clients cl ON cl.id = f.client_id"
                             " WHERE f.acked_at IS NULL ORDER BY f.received_at LIMIT ?", (max(1, min(limit, 50)),)).fetchall()
        # fromAdmin: sent by an admin (Amber), so the agent treats it as her decision rather than a housemate's suggestion
        return {"items": [{"id": r["id"], "receivedAt": r["received_at"], "deviceLabel": r["device_label"], "platform": r["platform"],
                           "appVersion": r["app_version"], "category": r["category"], "text": r["text"],
                           "hasScreenshot": bool(r["screenshot_path"]),
                           "fromAdmin": r["sender_person"] is not None and r["sender_person"] in settings.admin_persons}
                          for r in rows]}

    @app.get("/v1/agent/feedback/{fid}/screenshot")
    def agent_screenshot(fid: str, client=Depends(require("feedback:read"))):
        with db.closing(conn()) as c:
            row = c.execute("SELECT screenshot_path FROM feedback WHERE id = ?", (fid,)).fetchone()
        # A path whose file is gone (moved data dir, cleanup) is a 404 too, not FileResponse's 500: the feedback poller
        # retries 5xx forever but saves the item without its screenshot on a 404
        if row is None or not row["screenshot_path"] or not Path(row["screenshot_path"]).is_file():
            raise HTTPException(404, "not_found")
        return FileResponse(row["screenshot_path"], media_type="image/jpeg")

    @app.post("/v1/agent/feedback/{fid}/ack", status_code=204)
    def agent_ack(fid: str, client=Depends(require("feedback:ack"))):
        with db.closing(conn()) as c:
            c.execute("UPDATE feedback SET acked_at = ? WHERE id = ? AND acked_at IS NULL", (auth.iso(auth.now()), fid))
        return Response(status_code=204)

    @app.post("/v1/agent/feedback/{fid}/status", status_code=204)
    async def agent_status(fid: str, body: FeedbackStatus, client=Depends(require("feedback:status"))):
        # Shown to the person who sent the feedback, so keep it to one plain line
        note = " ".join("".join(ch if ch.isprintable() else " " for ch in body.note or "").split()) or None
        with db.closing(conn()) as c, db.transaction(c):
            old = c.execute("SELECT category, status, status_note FROM feedback WHERE id = ?", (fid,)).fetchone()
            if old is None:
                raise HTTPException(404, "not_found")
            c.execute("UPDATE feedback SET status = ?, status_note = ?, status_updated_at = ? WHERE id = ?",
                      (body.status, note, auth.iso(auth.now()), fid))
            auth.audit(c, client["id"], "feedback_status", fid)
        # Amber hears about every change the agent makes. A retry of the same call stays quiet, but a new note under the same
        # status ("Ready for Amber to review") is news. Never the feedback text or who sent it: only the agent's own note.
        if (old["status"], old["status_note"]) != (body.status, note):
            notify_later(f"athena: feedback {body.status}", f"{fid[:11]} ({old['category']}): {note or 'no note'}")
        return Response(status_code=204)

    return app


def check_manifest(manifest: str, runtime_version: str) -> tuple[str, list[str]]:
    """Checks the shape of a manifest CI published. Returns its update id and the keys of its files, launch asset first."""
    try:
        m = json.loads(manifest)
        manifest.encode()  # served as UTF-8: a lone surrogate would otherwise only fail on a phone's request
    except (ValueError, UnicodeEncodeError):
        raise HTTPException(400, "bad_manifest")
    if not isinstance(m, dict) or not isinstance(m.get("id"), str) or not UUID_RE.fullmatch(m["id"]):
        raise HTTPException(400, "bad_manifest")
    try:
        parse_instant(m["createdAt"])
    except (KeyError, AttributeError, ValueError, HTTPException):
        raise HTTPException(400, "bad_manifest")
    if m.get("runtimeVersion") != runtime_version:
        raise HTTPException(400, "runtime_mismatch")
    if not isinstance(m.get("launchAsset"), dict) or not isinstance(m.get("assets"), list):
        raise HTTPException(400, "bad_manifest")
    keys = []
    for asset in [m["launchAsset"], *m["assets"]]:
        key = asset.get("key") if isinstance(asset, dict) else None
        if not isinstance(key, str) or not UPDATE_KEY_RE.fullmatch(key):
            raise HTTPException(400, "bad_manifest")
        # The app checks each downloaded file against `hash`: the same SHA-256 as the key, as base64url without padding
        if asset.get("hash") != base64.urlsafe_b64encode(bytes.fromhex(key)).rstrip(b"=").decode():
            raise HTTPException(400, "bad_asset_hash")
        url = asset.get("url")
        if not isinstance(url, str) or urlsplit(url).scheme not in ("http", "https") or not url.endswith(f"/v1/updates/assets/{key}"):
            raise HTTPException(400, "bad_asset_url")
        keys.append(key)
    return m["id"].lower(), keys


def update_multipart(manifest: str, signature: str) -> tuple[bytes, str]:
    """The body of an update response: the manifest exactly as published (the signature covers those bytes), then the
    extensions. Returns (body, boundary)."""
    boundary = secrets.token_hex(16)
    head = (f"--{boundary}\r\ncontent-disposition: form-data; name=\"manifest\"\r\n"
            f"content-type: application/json; charset=utf-8\r\nexpo-signature: {signature}\r\n\r\n")
    tail = (f"\r\n--{boundary}\r\ncontent-disposition: form-data; name=\"extensions\"\r\ncontent-type: application/json\r\n\r\n"
            f"{{\"assetRequestHeaders\":{{}}}}\r\n--{boundary}--\r\n")
    return head.encode() + manifest.encode() + tail.encode(), boundary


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
