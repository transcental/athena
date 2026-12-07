"""Browser sessions, passkeys, the dashboard's endpoints and admin rules.

Passkeys use a software authenticator (a P-256 key with "none" attestation), so the real webauthn verification runs.
"""
import asyncio
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import cbor2
import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from PIL import Image

from athena_hub import admin, auth, db, notify, web
from athena_hub.app import STATIC, WindowLimit, create_app
from athena_hub.config import Settings, parse_ids
from conftest import bearer, jpeg_bytes, make_token, pair_phone

X = {"X-Athena": "1"}
LOCAL = "http://localhost:8000"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class SoftAuthenticator:
    def __init__(self, origin=LOCAL, rp_id="localhost"):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(16)
        self.origin, self.rp_id = origin, rp_id
        self.user_handle = None
        self.count = 0

    def _client_data(self, kind, challenge):
        return json.dumps({"type": kind, "challenge": challenge, "origin": self.origin, "crossOrigin": False}).encode()

    def _rp_hash(self):
        return hashlib.sha256(self.rp_id.encode()).digest()

    def create(self, options: dict) -> dict:
        self.user_handle = options["user"]["id"]
        nums = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: nums.x.to_bytes(32, "big"), -3: nums.y.to_bytes(32, "big")})
        # Flags: user present, user verified, attested credential data included
        auth_data = (self._rp_hash() + bytes([0x01 | 0x04 | 0x40]) + (0).to_bytes(4, "big") + bytes(16)
                     + len(self.cred_id).to_bytes(2, "big") + self.cred_id + cose)
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
        return {"id": b64(self.cred_id), "rawId": b64(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64(self._client_data("webauthn.create", options["challenge"])),
                             "attestationObject": b64(attestation)}}

    def get(self, options: dict, verified=True) -> dict:
        self.count += 1
        client_data = self._client_data("webauthn.get", options["challenge"])
        auth_data = self._rp_hash() + bytes([0x01 | (0x04 if verified else 0)]) + self.count.to_bytes(4, "big")
        signature = self.key.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": b64(self.cred_id), "rawId": b64(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": b64(client_data), "authenticatorData": b64(auth_data),
                             "signature": b64(signature), "userHandle": self.user_handle}}


@pytest.fixture
def web_settings(tmp_path: Path) -> Settings:
    # Person 1 (Amber, see admin_session) is the admin
    return Settings(data_dir=tmp_path, public_url=LOCAL, min_free_bytes=0, inbox_hold_seconds=1.0, admin_persons=frozenset({1}))


@pytest.fixture
def admin_session(web_settings) -> str:
    """Amber's browser session. She pairs on a hub with no admins, and only then is the hub started naming her: the real
    order, since the hub refuses to start with an admin id nobody has."""
    with TestClient(create_app(replace(web_settings, admin_persons=frozenset()))) as c:
        setup_frame = make_token(web_settings, "frame", "setup frame")
        assert pair_browser(c, setup_frame, person="Amber", device="Amber's laptop").json()["person"]["id"] == 1
        return session_of(c)


@pytest.fixture
def hub(web_settings, admin_session):
    with TestClient(create_app(web_settings)) as c:
        yield c


@pytest.fixture
def frame(web_settings, hub):
    return make_token(web_settings, "frame", "frame")


def new_code(c, frame_token) -> str:
    return c.post("/v1/frame/pairing-codes", headers=bearer(frame_token)).json()["code"]


def pair_browser(c, frame_token, person="Amber", device="Laptop"):
    r = c.post("/v1/web/pair", json={"code": new_code(c, frame_token), "personName": person, "deviceName": device}, headers=X)
    assert r.status_code == 201, r.text
    return r


def session_of(c) -> str:
    return c.cookies.get("athena_session")


def use_session(c, token: str | None) -> None:
    c.cookies.clear()
    if token:
        c.cookies.set("athena_session", token)


def db_path(settings) -> Path:
    return Path(settings.data_dir) / "hub.db"


def register_passkey(c, authenticator: SoftAuthenticator):
    options = c.post("/v1/web/passkey/register/options", headers=X).json()
    return c.post("/v1/web/passkey/register/verify", json={"credential": authenticator.create(options)}, headers=X)


def login(c, authenticator: SoftAuthenticator, **kw):
    options = c.post("/v1/web/passkey/login/options", headers=X).json()
    return c.post("/v1/web/passkey/login/verify", json={"credential": authenticator.get(options, **kw)}, headers=X)


# ---- Pairing and sessions ------------------------------------------------------------

def test_web_pair_sets_session_cookie(hub, frame):
    r = pair_browser(hub, frame)
    body = r.json()
    # Pairing makes a new person, and a new person is never an admin
    assert body["person"]["name"] == "Amber" and body["person"]["id"] == 2 and body["isAdmin"] is False and "token" not in body
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("athena_session=ath_session_")
    lowered = cookie.lower()
    assert "httponly" in lowered and "samesite=strict" in lowered and "path=/" in lowered and "max-age=2592000" in lowered
    assert "secure" not in lowered  # plain http only because the public URL is http://localhost
    me = hub.get("/v1/me").json()
    assert me["clientId"] == body["clientId"] and me["deviceName"] == "Laptop" and me["isAdmin"] is False


def test_session_token_is_stored_hashed(hub, frame, web_settings):
    client_id = pair_browser(hub, frame).json()["clientId"]
    token = session_of(hub)
    with db.closing(db.connect(db_path(web_settings))) as c:
        rows = c.execute("SELECT token_sha256, expires_at FROM sessions WHERE client_id = ?", (client_id,)).fetchall()
        kind = c.execute("SELECT kind FROM clients WHERE id = ?", (client_id,)).fetchone()[0]
    assert [r["token_sha256"] for r in rows] == [auth.sha256(token)] and kind == "browser"
    days = (datetime.fromisoformat(rows[0]["expires_at"]) - datetime.now(UTC)).days
    assert 29 <= days <= 30


def test_cookie_is_secure_on_https(client, frame_token):
    code = client.post("/v1/frame/pairing-codes", headers=bearer(frame_token)).json()["code"]
    r = client.post("/v1/web/pair", json={"code": code, "personName": "A", "deviceName": "B"}, headers=X)
    assert r.status_code == 201 and "secure" in r.headers["set-cookie"].lower()


def test_web_pair_shares_the_code_and_limits(hub, frame):
    code = new_code(hub, frame)
    assert hub.post("/v1/web/pair", json={"code": code, "personName": "A", "deviceName": "B"}, headers=X).status_code == 201
    assert hub.post("/v1/pair", json={"code": code, "deviceName": "x", "personName": "x"}).status_code == 400
    assert hub.post("/v1/web/pair", json={"code": code, "personName": "A", "deviceName": "B"}, headers=X).status_code == 400
    code = new_code(hub, frame)
    assert hub.post("/v1/web/session", json={"code": code}).status_code == 201
    assert hub.post("/v1/web/pair", json={"code": code, "personName": "A", "deviceName": "B"}, headers=X).status_code == 400
    # Wrong codes from /v1/web/pair count towards the same per-address limit
    for _ in range(7):
        hub.post("/v1/web/pair", json={"code": "WRONG234", "personName": "A", "deviceName": "B"}, headers=X)
    assert hub.post("/v1/web/pair", json={"code": new_code(hub, frame), "personName": "A", "deviceName": "B"}, headers=X).status_code == 429


def test_cookie_requests_need_the_csrf_header(hub, frame):
    pair_browser(hub, frame)
    assert hub.get("/v1/me").status_code == 200  # reads don't
    r = hub.post("/v1/photos", content=jpeg_bytes((800, 600)))
    assert r.status_code == 403 and r.json()["detail"] == "csrf"
    assert hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers={"X-Athena": "yes"}).status_code == 403
    assert hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=X).status_code == 201
    assert hub.post("/v1/feedback", data={"text": "hi"}).status_code == 403
    assert hub.post("/v1/feedback", data={"text": "hi"}, headers=X).status_code == 201
    assert hub.delete("/v1/me").status_code == 403
    # Endpoints that set the cookie need it too
    assert hub.post("/v1/web/pair", json={"code": new_code(hub, frame), "personName": "A", "deviceName": "B"}).status_code == 403
    assert hub.post("/v1/web/passkey/login/options").status_code == 403
    assert hub.post("/v1/web/logout").status_code == 403


def test_bearer_requests_ignore_the_cookie(hub, frame):
    pair_browser(hub, frame)
    phone = pair_phone(hub, frame, person="Sam")
    # A bearer token wins over the cookie and needs no CSRF header
    me = hub.get("/v1/me", headers=bearer(phone)).json()
    assert me["person"]["name"] == "Sam" and me["isAdmin"] is False
    assert hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=bearer(phone)).status_code == 201
    assert hub.get("/v1/me", headers=bearer("ath_phone_nope")).status_code == 401


def test_browser_scopes(hub, frame):
    pair_browser(hub, frame)
    assert hub.get("/v1/frame/inbox?after=-1").status_code == 401
    assert hub.get("/v1/agent/feedback").status_code == 401
    assert hub.get("/v1/frame/settings").status_code == 401
    assert hub.put("/v1/me/calendar-snapshot", json={}, headers=X).status_code == 401


def test_session_expiry_and_garbage_cookies(hub, frame, web_settings):
    pair_browser(hub, frame)
    with db.closing(db.connect(db_path(web_settings))) as c:
        c.execute("UPDATE sessions SET expires_at = ?", (auth.iso(auth.now() - timedelta(seconds=1)),))
    assert hub.get("/v1/me").status_code == 401
    use_session(hub, "ath_session_forged")
    assert hub.get("/v1/me").status_code == 401
    use_session(hub, "not-a-token")
    assert hub.get("/v1/me").status_code == 401


def test_logout_ends_only_that_session(hub, frame):
    pair_browser(hub, frame)
    first = session_of(hub)
    auth_ = SoftAuthenticator()
    assert register_passkey(hub, auth_).status_code == 201
    use_session(hub, None)
    assert login(hub, auth_).status_code == 200
    second = session_of(hub)
    r = hub.post("/v1/web/logout", headers=X)
    assert r.status_code == 204 and "max-age=0" in r.headers["set-cookie"].lower()
    use_session(hub, second)
    assert hub.get("/v1/me").status_code == 401
    use_session(hub, first)
    assert hub.get("/v1/me").status_code == 200


def test_unpair_from_browser_clears_everything(hub, frame):
    pair_browser(hub, frame)
    auth_ = SoftAuthenticator()
    register_passkey(hub, auth_)
    token = session_of(hub)
    r = hub.delete("/v1/me", headers=X)
    assert r.status_code == 204 and "athena_session" in r.headers["set-cookie"]
    use_session(hub, token)
    assert hub.get("/v1/me").status_code == 401
    use_session(hub, None)
    assert login(hub, auth_).status_code == 400


# ---- Passkeys ------------------------------------------------------------------------

def test_passkey_register_then_login(hub, admin_session, web_settings):
    use_session(hub, admin_session)
    client_id = hub.get("/v1/me").json()["clientId"]
    options = hub.post("/v1/web/passkey/register/options", headers=X).json()
    assert options["rp"]["id"] == "localhost"
    assert options["authenticatorSelection"]["residentKey"] == "required"
    assert options["authenticatorSelection"]["userVerification"] == "required"
    a = SoftAuthenticator()
    assert hub.post("/v1/web/passkey/register/verify", json={"credential": a.create(options)}, headers=X).status_code == 201

    use_session(hub, None)
    assert hub.get("/v1/me").status_code == 401
    login_options = hub.post("/v1/web/passkey/login/options", headers=X).json()
    assert login_options["rpId"] == "localhost" and login_options.get("allowCredentials", []) == []
    r = hub.post("/v1/web/passkey/login/verify", json={"credential": a.get(login_options)}, headers=X)
    assert r.status_code == 200, r.text
    assert r.json() == {"clientId": client_id, "person": r.json()["person"], "isAdmin": True}
    assert "httponly" in r.headers["set-cookie"].lower()
    assert hub.get("/v1/me").json()["clientId"] == client_id
    with db.closing(db.connect(db_path(web_settings))) as c:
        assert c.execute("SELECT sign_count FROM passkeys").fetchone()[0] == 1

    # A second login re-registers nothing and moves the counter on
    use_session(hub, None)
    assert login(hub, a).status_code == 200


def test_passkey_challenges_are_single_use_and_expire(hub, frame, web_settings):
    pair_browser(hub, frame)
    a = SoftAuthenticator()
    register_passkey(hub, a)
    use_session(hub, None)
    options = hub.post("/v1/web/passkey/login/options", headers=X).json()
    credential = a.get(options)
    assert hub.post("/v1/web/passkey/login/verify", json={"credential": credential}, headers=X).status_code == 200
    use_session(hub, None)
    assert hub.post("/v1/web/passkey/login/verify", json={"credential": credential}, headers=X).status_code == 400

    options = hub.post("/v1/web/passkey/login/options", headers=X).json()
    with db.closing(db.connect(db_path(web_settings))) as c:
        c.execute("UPDATE webauthn_challenges SET expires_at = ?", (auth.iso(auth.now() - timedelta(seconds=1)),))
    assert hub.post("/v1/web/passkey/login/verify", json={"credential": a.get(options)}, headers=X).status_code == 400


def test_passkey_login_rejects_bad_credentials(hub, frame):
    pair_browser(hub, frame)
    a = SoftAuthenticator()
    register_passkey(hub, a)
    use_session(hub, None)
    # Wrong origin, unverified user, an unknown key, and a challenge we never issued
    assert login(hub, SoftAuthenticator(origin="https://evil.example")).status_code == 400
    wrong_origin = SoftAuthenticator(origin="https://evil.example")
    wrong_origin.key, wrong_origin.cred_id, wrong_origin.user_handle = a.key, a.cred_id, a.user_handle
    assert login(hub, wrong_origin).status_code == 400
    assert login(hub, a, verified=False).status_code == 400
    assert login(hub, SoftAuthenticator()).status_code == 400
    assert hub.post("/v1/web/passkey/login/verify", json={"credential": a.get({"challenge": b64(os.urandom(32))})}, headers=X).status_code == 400
    assert hub.post("/v1/web/passkey/login/verify", json={"credential": {"rawId": "x"}}, headers=X).status_code == 400
    assert hub.get("/v1/me").status_code == 401
    assert login(hub, a).status_code == 200


def test_login_challenge_cannot_register_and_vice_versa(hub, frame):
    pair_browser(hub, frame)
    a = SoftAuthenticator()
    login_options = hub.post("/v1/web/passkey/login/options", headers=X).json()
    fake = {"user": {"id": b64(b"u")}, "challenge": login_options["challenge"]}
    assert hub.post("/v1/web/passkey/register/verify", json={"credential": a.create(fake)}, headers=X).status_code == 400


def test_passkey_registration_needs_a_session(hub, frame):
    assert hub.post("/v1/web/passkey/register/options", headers=X).status_code == 401
    phone = pair_phone(hub, frame)
    # Phones have no dashboard scope
    assert hub.post("/v1/web/passkey/register/options", headers=bearer(phone)).status_code == 401


def test_registration_challenge_is_bound_to_its_browser(hub, frame):
    pair_browser(hub, frame, person="A")
    options = hub.post("/v1/web/passkey/register/options", headers=X).json()
    pair_browser(hub, frame, person="B")
    assert register_passkey_with(hub, options).status_code == 400


def register_passkey_with(c, options):
    return c.post("/v1/web/passkey/register/verify", json={"credential": SoftAuthenticator().create(options)}, headers=X)


def test_registering_the_same_passkey_twice_conflicts(hub, frame):
    pair_browser(hub, frame)
    a = SoftAuthenticator()
    assert register_passkey(hub, a).status_code == 201
    options = hub.post("/v1/web/passkey/register/options", headers=X).json()
    assert [e["id"] for e in options["excludeCredentials"]] == [b64(a.cred_id)]
    assert hub.post("/v1/web/passkey/register/verify", json={"credential": a.create(options)}, headers=X).status_code == 409


def test_passkey_login_refuses_a_user_handle_that_isnt_the_persons(hub, frame):
    pair_browser(hub, frame, person="Jo")
    a = SoftAuthenticator()
    assert register_passkey(hub, a).status_code == 201
    use_session(hub, None)
    pair_browser(hub, frame, person="Sam")
    b = SoftAuthenticator()
    assert register_passkey(hub, b).status_code == 201
    use_session(hub, None)
    own = a.user_handle
    # Jo's passkey, claiming to be Sam's account, or nobody's
    for handle in (b.user_handle, b64(os.urandom(32))):
        a.user_handle = handle
        assert login(hub, a).status_code == 400
        assert hub.get("/v1/me").status_code == 401
    a.user_handle = own
    assert login(hub, a).json()["person"]["name"] == "Jo"


def test_passkey_login_refuses_a_sign_count_that_didnt_go_up(hub, frame, web_settings):
    pair_browser(hub, frame)
    a = SoftAuthenticator()
    register_passkey(hub, a)
    use_session(hub, None)
    assert login(hub, a).status_code == 200
    assert login(hub, a).status_code == 200  # stored count is now 2
    # A cloned authenticator: its counter is behind (1) or level with (2) the stored one
    for behind in (0, 1):
        use_session(hub, None)
        a.count = behind
        assert login(hub, a).status_code == 400
        assert hub.get("/v1/me").status_code == 401
    with db.closing(db.connect(db_path(web_settings))) as c:
        assert c.execute("SELECT sign_count FROM passkeys").fetchone()[0] == 2
    a.count = 2
    assert login(hub, a).status_code == 200


def other_address(hub, host: str) -> TestClient:
    """Requests to the same running hub from another client address."""
    return TestClient(hub.app, base_url=str(hub.base_url), client=(host, 40000))


def test_login_options_are_rate_limited_per_address(hub, frame):
    pair_browser(hub, frame)
    for _ in range(20):
        assert hub.post("/v1/web/passkey/login/options", headers=X).status_code == 200
    r = hub.post("/v1/web/passkey/login/options", headers=X)
    assert r.status_code == 429 and r.json()["detail"] == "rate_limited" and r.headers["retry-after"]
    # Only that address: others can still log in, and the limited one can still register a passkey
    assert other_address(hub, "203.0.113.7").post("/v1/web/passkey/login/options", headers=X).status_code == 200
    assert register_passkey(hub, SoftAuthenticator()).status_code == 201
    # An IPv6 /64 counts as one address
    first = other_address(hub, "2001:db8:1:2::1")
    for _ in range(20):
        assert first.post("/v1/web/passkey/login/options", headers=X).status_code == 200
    assert other_address(hub, "2001:db8:1:2::ffff").post("/v1/web/passkey/login/options", headers=X).status_code == 429
    assert other_address(hub, "2001:db8:1:3::1").post("/v1/web/passkey/login/options", headers=X).status_code == 200


def fill_challenges(settings, purpose: str, n: int, client_id: str | None = None) -> None:
    expires = auth.iso(auth.now() + timedelta(minutes=5))
    with db.closing(db.connect(db_path(settings))) as c, db.transaction(c):
        c.executemany("INSERT INTO webauthn_challenges (challenge_sha256, purpose, client_id, expires_at) VALUES (?,?,?,?)",
                      [(os.urandom(16).hex(), purpose, client_id, expires) for _ in range(n)])


def test_full_login_challenge_store_never_blocks_registration(hub, frame, web_settings):
    pair_browser(hub, frame)
    # Lots of live registration challenges don't count against login
    fill_challenges(web_settings, "register", web.MAX_LIVE_LOGIN_CHALLENGES, "c_someone")
    assert hub.post("/v1/web/passkey/login/options", headers=X).status_code == 200
    # A full login store (many addresses at once) is the backstop, and still leaves registration working
    fill_challenges(web_settings, "login", web.MAX_LIVE_LOGIN_CHALLENGES)
    assert other_address(hub, "203.0.113.8").post("/v1/web/passkey/login/options", headers=X).status_code == 429
    assert register_passkey(hub, SoftAuthenticator()).status_code == 201


def test_registration_challenges_are_capped_per_browser(hub, frame, web_settings):
    client_id = pair_browser(hub, frame).json()["clientId"]
    options = [hub.post("/v1/web/passkey/register/options", headers=X).json() for _ in range(web.REGISTER_CHALLENGES_PER_CLIENT + 2)]
    with db.closing(db.connect(db_path(web_settings))) as c:
        live = c.execute("SELECT count(*) FROM webauthn_challenges WHERE purpose = 'register' AND client_id = ?", (client_id,)).fetchone()[0]
    assert live == web.REGISTER_CHALLENGES_PER_CLIENT
    # The oldest were dropped; the newest still work
    assert register_passkey_with(hub, options[0]).status_code == 400
    assert register_passkey_with(hub, options[-1]).status_code == 201


def test_window_limit_counts_per_key_and_stays_bounded(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("athena_hub.app.time.monotonic", lambda: clock[0])
    limit = WindowLimit(2, 60, max_keys=3)
    assert limit.hit("a") and limit.hit("a") and not limit.hit("a") and limit.hit("b")
    clock[0] += 61
    assert limit.hit("a")
    for i in range(100):
        limit.hit(f"k{i}")
        assert len(limit.hits) <= 3


# ---- People and their things ---------------------------------------------------------

def test_me_photos_thumbs_and_hide(hub, frame, admin_session):
    sam = pair_phone(hub, frame, person="Sam")
    pid = hub.post("/v1/photos", content=jpeg_bytes((1600, 1200)), headers=bearer(sam)).json()["id"]

    items = hub.get("/v1/me/photos", headers=bearer(sam)).json()["items"]
    assert [(i["id"], i["immich"], i["hidden"], i["thumbUrl"]) for i in items] == [(pid, "pending", False, f"/v1/me/photos/{pid}/thumb.jpg")]
    thumb = hub.get(items[0]["thumbUrl"], headers=bearer(sam))
    assert thumb.status_code == 200 and thumb.headers["content-type"] == "image/jpeg"
    with Image.open(io.BytesIO(thumb.content)) as im:
        assert im.size[0] <= 480 and not im.getexif()

    # Another non-admin person can't see or hide it, and it doesn't show in their list
    jo = pair_phone(hub, frame, person="Jo")
    assert hub.get("/v1/me/photos", headers=bearer(jo)).json()["items"] == []
    assert hub.get(items[0]["thumbUrl"], headers=bearer(jo)).status_code == 404
    assert hub.post(f"/v1/me/photos/{pid}/hide", headers=bearer(jo)).status_code == 404
    assert hub.post("/v1/me/photos/p_nope/hide", headers=bearer(sam)).status_code == 404

    # The admin can, from the browser
    use_session(hub, admin_session)
    assert hub.get(items[0]["thumbUrl"]).status_code == 200
    assert hub.post(f"/v1/me/photos/{pid}/hide").status_code == 403  # CSRF header missing
    assert hub.post(f"/v1/me/photos/{pid}/hide", headers=X).status_code == 204
    assert hub.get("/v1/me/photos", headers=bearer(sam)).json()["items"][0]["hidden"] is True
    assert [i for i in hub.get("/v1/frame/inbox?after=0", headers=bearer(frame)).json()["items"] if i["type"] == "photo"] == []


def test_owner_hides_own_photo_from_another_device(hub, frame):
    pair_browser(hub, frame, person="Amber")
    sam = pair_phone(hub, frame, person="Sam")
    pid = hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=bearer(sam)).json()["id"]
    assert hub.post(f"/v1/me/photos/{pid}/hide", headers=bearer(sam)).status_code == 204


def test_browser_uploads_show_in_my_photos(hub, frame):
    pair_browser(hub, frame)
    assert hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=X | {"Idempotency-Key": "k"}).status_code == 201
    items = hub.get("/v1/me/photos").json()["items"]
    assert len(items) == 1 and hub.get(items[0]["thumbUrl"]).status_code == 200


def test_thumb_gone_with_display_copy(hub, frame, web_settings):
    pair_browser(hub, frame)
    hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=X)
    with db.closing(db.connect(db_path(web_settings))) as c:
        c.execute("UPDATE photos SET display_path = NULL")
    item = hub.get("/v1/me/photos").json()["items"][0]
    assert hub.get(item["thumbUrl"]).status_code == 404


def test_feedback_status_reaches_the_sender(hub, frame, web_settings):
    pair_browser(hub, frame)
    fid = hub.post("/v1/feedback", data={"text": "Bigger clock", "category": "idea"}, headers=X).json()["id"]
    mine = hub.get("/v1/me/feedback").json()["items"]
    assert [(i["id"], i["status"], i["statusNote"], i["statusUpdatedAt"]) for i in mine] == [(fid, "received", None, None)]

    agent = make_token(web_settings, "agent", "poller")
    r = hub.post(f"/v1/agent/feedback/{fid}/status", json={"status": "building", "note": "On it.\nSoon"}, headers=bearer(agent))
    assert r.status_code == 204
    item = hub.get("/v1/me/feedback").json()["items"][0]
    assert item["status"] == "building" and item["statusNote"] == "On it. Soon" and item["statusUpdatedAt"]

    assert hub.post(f"/v1/agent/feedback/{fid}/status", json={"status": "received"}, headers=bearer(agent)).status_code == 422
    assert hub.post(f"/v1/agent/feedback/{fid}/status", json={"status": "shipped", "note": "x" * 301}, headers=bearer(agent)).status_code == 422
    assert hub.post("/v1/agent/feedback/fb_nope/status", json={"status": "shipped"}, headers=bearer(agent)).status_code == 404
    phone = pair_phone(hub, frame, person="Sam")
    assert hub.post(f"/v1/agent/feedback/{fid}/status", json={"status": "shipped"}, headers=bearer(phone)).status_code == 401
    # Someone else's feedback isn't in their list
    assert hub.get("/v1/me/feedback", headers=bearer(phone)).json()["items"] == []


def test_frame_sees_feedback_progress_but_never_what_was_sent(hub, frame, web_settings):
    pair_browser(hub, frame, person="Sam")
    fids = [hub.post("/v1/feedback", data={"text": f"Secret wish {i}", "category": "idea"}, headers=X).json()["id"] for i in range(5)]
    agent = make_token(web_settings, "agent", "poller")
    for fid, status in zip(fids[1:], ("triaged", "building", "shipped", "declined")):
        hub.post(f"/v1/agent/feedback/{fid}/status", json={"status": status, "note": f"note {status}"}, headers=bearer(agent))

    def shown():
        r = hub.get("/v1/frame/feedback", headers=bearer(frame))
        assert r.status_code == 200 and "Secret wish" not in r.text and "Sam" not in r.text
        return {i["id"]: (i["status"], i["note"]) for i in r.json()["items"]}

    received, _, building, shipped, _ = fids
    assert shown() == {received: ("received", None), building: ("building", "note building"), shipped: ("shipped", "note shipped")}
    # Old news drops off after a day; something still being built stays up to a week
    for days, left in ((2, {building}), (8, set())):
        at = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")
        with db.closing(db.connect(db_path(web_settings))) as c:
            c.execute("UPDATE feedback SET received_at = ?, status_updated_at = CASE WHEN status = 'received' THEN NULL ELSE ? END", (at, at))
        assert set(shown()) == left
    assert hub.get("/v1/frame/feedback", headers=bearer(agent)).status_code == 401


def test_feedback_status_changes_alert_amber(hub, frame, web_settings, monkeypatch):
    sent = []

    def fake_alert(settings, title, message):
        sent.append((title, message))
        return asyncio.sleep(0)

    monkeypatch.setattr("athena_hub.app.alert", fake_alert)
    pair_browser(hub, frame, person="Sam", device="Sam's Laptop")
    fid = hub.post("/v1/feedback", data={"text": "The clock is too small", "category": "bug"}, headers=X).json()["id"]
    agent = make_token(web_settings, "agent", "poller")

    def set_status(status, note=None, target=fid):
        return hub.post(f"/v1/agent/feedback/{target}/status", json={"status": status, "note": note}, headers=bearer(agent)).status_code

    sent.clear()
    assert set_status("triaged", "Making the\nclock bigger.") == 204
    assert sent == [("athena: feedback triaged", f"{fid[:11]} (bug): Making the clock bigger.")]
    # A retry of the same call says nothing new; a new note under the same status does
    assert set_status("triaged", "Making the clock bigger.") == 204
    assert set_status("triaged", "Ready for review") == 204
    assert set_status("building") == 204
    assert [m for _, m in sent[1:]] == [f"{fid[:11]} (bug): Ready for review", f"{fid[:11]} (bug): no note"]
    # Failed calls change nothing, so they say nothing
    assert set_status("shipped", target="fb_nope") == 404
    assert set_status("shipped", "x" * 301) == 422
    assert len(sent) == 3
    # Never the feedback text, the sender's name or their device
    assert not any(word in title + message for title, message in sent for word in ("clock is too small", "Sam", "Laptop"))


def test_feedback_alert_failure_does_not_fail_the_status(admin_session, web_settings, monkeypatch):
    seen = []

    def down(request):
        seen.append(json.loads(request.content)["message"])
        raise httpx.ConnectError("signal is down")

    real_alert = notify.alert
    # No waits between retries here: alerts go out one at a time, so the pairing alert's retries come first
    monkeypatch.setattr("athena_hub.app.alert",
                        lambda s, title, message: real_alert(s, title, message, transport=httpx.MockTransport(down), delays=(0, 0)))
    settings = replace(web_settings, signal_url="https://signal.test", signal_token="t", signal_to="+2")
    with TestClient(create_app(settings)) as c:
        pair_browser(c, make_token(settings, "frame", "frame"), person="Sam")
        fid = c.post("/v1/feedback", data={"text": "hi", "category": "idea"}, headers=X).json()["id"]
        agent = make_token(settings, "agent", "poller")
        r = c.post(f"/v1/agent/feedback/{fid}/status", json={"status": "declined", "note": "Asked Amber"}, headers=bearer(agent))
        assert r.status_code == 204
        deadline = time.monotonic() + 5
        while not any(m.startswith("athena: feedback") for m in seen) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert f"athena: feedback declined\n{fid[:11]} (idea): Asked Amber" in seen
        assert c.get("/v1/me/feedback").json()["items"][0]["status"] == "declined"


# ---- Admin ---------------------------------------------------------------------------

def test_admin_endpoints_need_an_admin(hub, frame, admin_session):
    use_session(hub, admin_session)
    assert hub.get("/v1/admin/clients").status_code == 200
    sam = pair_phone(hub, frame, person="Sam")
    for method, path in [("get", "/v1/admin/clients"), ("get", "/v1/admin/frame-settings"), ("post", "/v1/admin/clients/c_x/revoke")]:
        assert getattr(hub, method)(path, headers=bearer(sam)).status_code == 403
    assert hub.put("/v1/admin/frame-settings", json={}, headers=bearer(sam)).status_code == 403
    use_session(hub, None)
    assert hub.get("/v1/admin/clients").status_code == 401
    assert hub.get("/v1/admin/clients", headers=bearer(frame)).status_code == 401


def test_admin_phone_counts_too(hub, frame, web_settings):
    # Admin belongs to the person, so a phone of Amber's (person 1) is an admin too
    with db.closing(db.connect(db_path(web_settings))) as c, db.transaction(c):
        amber_phone = auth.create_client(c, "phone", "Amber's phone", 1, "ios")[1]
    assert hub.get("/v1/admin/clients", headers=bearer(amber_phone)).status_code == 200
    assert hub.get("/v1/me", headers=bearer(amber_phone)).json()["isAdmin"] is True


def test_admin_lists_and_revokes_clients(hub, frame, web_settings, admin_session):
    use_session(hub, admin_session)
    me = hub.get("/v1/me").json()
    sam = pair_phone(hub, frame, person="Sam")
    hub.post("/v1/web/session", json={"code": new_code(hub, frame)})
    items = hub.get("/v1/admin/clients").json()["items"]
    assert {i["kind"] for i in items} == {"browser", "phone", "frame", "web"}
    assert set(items[0]) == {"id", "kind", "name", "person", "platform", "lastSeenAt", "createdAt", "revoked"}
    assert "ath_" not in json.dumps(items)
    phone_row = next(i for i in items if i["kind"] == "phone")
    assert phone_row["person"]["name"] == "Sam" and phone_row["revoked"] is False

    assert hub.post(f"/v1/admin/clients/{phone_row['id']}/revoke", headers=X).status_code == 204
    assert hub.get("/v1/me", headers=bearer(sam)).status_code == 401
    assert next(i for i in hub.get("/v1/admin/clients").json()["items"] if i["id"] == phone_row["id"])["revoked"] is True
    assert hub.post("/v1/admin/clients/c_nope/revoke", headers=X).status_code == 404

    # Revoking a frame kills its live code
    code = new_code(hub, frame)
    frame_row = next(i for i in items if i["kind"] == "frame" and i["name"] == "frame")
    assert hub.post(f"/v1/admin/clients/{frame_row['id']}/revoke", headers=X).status_code == 204
    assert hub.post("/v1/pair", json={"code": code, "deviceName": "x", "personName": "x"}).status_code == 400
    assert me["clientId"] in {i["id"] for i in items}


def test_revoking_a_browser_voids_its_sessions_and_passkeys(hub, frame, admin_session):
    other = pair_browser(hub, frame, person="Sam", device="Sam's laptop").json()
    a = SoftAuthenticator()
    assert register_passkey(hub, a).status_code == 201
    sam_session = session_of(hub)

    use_session(hub, admin_session)
    assert hub.post(f"/v1/admin/clients/{other['clientId']}/revoke", headers=X).status_code == 204
    use_session(hub, sam_session)
    assert hub.get("/v1/me").status_code == 401
    use_session(hub, None)
    assert login(hub, a).status_code == 400


def test_frame_settings_round_trip(hub, frame, admin_session):
    use_session(hub, admin_session)
    assert hub.get("/v1/admin/frame-settings").json() == {}
    assert hub.get("/v1/frame/settings", headers=bearer(frame)).json() == {}
    value = {"slideSeconds": 30, "dashboardSeconds": 60, "nightStart": "23:00", "nightEnd": "07:00", "zone": "Europe/London",
             "zoneLabel": "UK", "mixAimor": False, "roomTemperature": "sensor.room_temp", "roomHumidity": "sensor.room_rh",
             "weather": "weather.home", "calendars": ["calendar.family", "calendar.bins"]}
    r = hub.put("/v1/admin/frame-settings", json=value, headers=X)
    assert r.status_code == 200 and r.json() == value
    assert hub.get("/v1/admin/frame-settings").json() == value
    framed = hub.get("/v1/frame/settings", headers=bearer(frame))
    assert framed.json() == value and framed.headers["cache-control"] == "no-store"
    # PUT replaces: missing fields go back to the frame's own config
    assert hub.put("/v1/admin/frame-settings", json={"slideSeconds": 45}, headers=X).json() == {"slideSeconds": 45}
    assert hub.get("/v1/frame/settings", headers=bearer(frame)).json() == {"slideSeconds": 45}
    assert hub.put("/v1/admin/frame-settings", json={"slideSeconds": 45}).status_code == 403  # CSRF


@pytest.mark.parametrize("bad", [
    {"slideSeconds": 9}, {"slideSeconds": 601}, {"slideSeconds": "30"}, {"dashboardSeconds": 5}, {"dashboardSeconds": 30.5},
    {"nightStart": "24:00"}, {"nightEnd": "7:00"}, {"nightStart": "23:60"}, {"zone": "Mars/Olympus"}, {"zone": "../../etc/passwd"},
    {"zoneLabel": ""}, {"zoneLabel": "x" * 13}, {"mixAimor": "yes"}, {"roomTemperature": "light.kitchen"},
    {"weather": "weather.Home"}, {"roomHumidity": "sensor.x; drop"}, {"calendars": [f"calendar.c{i}" for i in range(11)]},
    {"calendars": ["switch.x"]}, {"somethingElse": 1},
    # Each field takes only its own domain
    {"roomTemperature": "weather.home"}, {"roomHumidity": "calendar.family"}, {"weather": "sensor.outside_temp"},
    {"calendars": ["sensor.x"]}, {"calendars": ["calendar.family", "weather.home"]},
])
def test_frame_settings_validation(hub, frame, admin_session, bad):
    use_session(hub, admin_session)
    r = hub.put("/v1/admin/frame-settings", json=bad, headers=X)
    assert r.status_code == 422 and r.json() == {"detail": "invalid_request"}


# ---- Migrations, config, pages -------------------------------------------------------

def test_existing_frame_and_agent_rows_get_new_scopes(tmp_path, monkeypatch):
    path = tmp_path / "hub.db"
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:2])
    db.migrate(path)
    frame_token, agent_token = auth.new_token("frame"), auth.new_token("agent")
    phone_scopes = json.dumps(["photos:upload"])
    with db.closing(db.connect(path)) as c:
        for kind, token, scopes in [("frame", frame_token, ["inbox:read", "inbox:hide", "agenda:read", "pairing:create"]),
                                    ("agent", agent_token, ["feedback:read", "feedback:ack"]), ("phone", "ath_phone_x", ["photos:upload"])]:
            c.execute("INSERT INTO clients (id, kind, name, scopes, token_sha256, created_at) VALUES (?,?,?,?,?,?)",
                      (auth.new_client_id(), kind, kind, json.dumps(scopes), auth.sha256(token), auth.iso(auth.now())))
        c.execute("INSERT INTO feedback (id, client_id, received_at, category) VALUES ('fb_old', 'c', '2026-01-01', 'idea')")
    monkeypatch.undo()
    db.migrate(path)
    with db.closing(db.connect(path)) as c:
        scopes = {r["kind"]: json.loads(r["scopes"]) for r in c.execute("SELECT kind, scopes FROM clients")}
        status = c.execute("SELECT status FROM feedback WHERE id = 'fb_old'").fetchone()[0]
    assert scopes["frame"] == auth.SCOPES["frame"] and scopes["agent"] == auth.SCOPES["agent"]
    assert json.dumps(scopes["phone"]) == phone_scopes and status == "received"

    # And the migrated frame can read settings straight away
    s = Settings(data_dir=tmp_path, min_free_bytes=0)
    with TestClient(create_app(s)) as c:
        assert c.get("/v1/frame/settings", headers=bearer(frame_token)).status_code == 200
        assert c.post("/v1/agent/feedback/fb_old/status", json={"status": "triaged"}, headers=bearer(agent_token)).status_code == 204


def test_hub_refuses_admin_ids_nobody_has(tmp_path):
    s = Settings(data_dir=tmp_path, min_free_bytes=0, admin_persons=frozenset({1}))
    # Nobody has paired: person 1 would be whoever pairs next
    with pytest.raises(RuntimeError, match="ATHENA_ADMIN_PERSONS"):
        with TestClient(create_app(s)):
            pass
    with db.closing(db.connect(tmp_path / "hub.db")) as c, db.transaction(c):
        auth.create_person(c, "Amber")
    with pytest.raises(RuntimeError, match=r"\[2\]"):
        with TestClient(create_app(replace(s, admin_persons=frozenset({1, 2})))):
            pass
    with TestClient(create_app(s)) as c:
        assert c.get("/healthz").status_code == 200


def test_admin_cli_shows_person_ids(hub, frame, web_settings, monkeypatch, capsys):
    pair_phone(hub, frame, person="Sam")
    monkeypatch.setenv("ATHENA_DATA_DIR", str(web_settings.data_dir))
    assert admin.main(["clients"]) == 0
    out = capsys.readouterr().out
    assert "Amber (person 1)" in out and "Sam (person 2)" in out


def test_admin_persons_parsing():
    assert parse_ids("") == frozenset()
    assert parse_ids("1, 3,") == frozenset({1, 3})
    with pytest.raises(ValueError):
        parse_ids("amber")


def test_cookie_and_passkey_settings_follow_public_url(tmp_path):
    s = Settings(data_dir=tmp_path, public_url="https://athena.example.com")
    assert s.rp_id == "athena.example.com" and s.origin == "https://athena.example.com" and s.secure_cookies
    assert not Settings(data_dir=tmp_path, public_url="http://localhost:8000").secure_cookies
    assert Settings(data_dir=tmp_path, public_url="http://athena.example.com").secure_cookies


def test_dashboard_is_served_locked_down(hub):
    page = hub.get("/dashboard")
    assert page.status_code == 200 and "text/html" in page.headers["content-type"]
    assert page.headers["content-security-policy"].startswith("default-src 'self'")
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert page.headers["referrer-policy"] == "no-referrer"
    assert hub.get("/p").headers["content-security-policy"] == page.headers["content-security-policy"]
    assert '<script src="/dashboard/app.js"></script>' in page.text and "http" not in page.text.split("<body")[1]
    assert hub.get("/dashboard/app.js").headers["content-type"].startswith("text/javascript")
    assert hub.get("/dashboard/app.css").headers["content-type"].startswith("text/css")


def test_dashboard_entity_patterns_match_the_hub():
    html = (STATIC / "dashboard.html").read_text()
    for name, pattern in [("roomTemperature", web.SENSOR), ("roomHumidity", web.SENSOR), ("weather", web.WEATHER)]:
        attr = re.search(rf'name="{name}"[^>]*\spattern="([^"]+)"', html).group(1)
        assert f"^{attr}$" == pattern, name
    assert f"/{web.CALENDAR}/.test" in (STATIC / "dashboard.js").read_text()


def test_dashboard_shows_the_person_id():
    assert "person ${state.me.person.id}" in (STATIC / "dashboard.js").read_text()


def js_function(page: str, name: str) -> str:
    return re.search(rf"^function {name}\(.*?^}}$", (STATIC / page).read_text(), re.S | re.M).group(0)


@pytest.mark.parametrize("page", ["dashboard.js", "p.js"])
def test_pages_decode_the_fragment_safely(page):
    # The only decode is the guarded one
    assert (STATIC / page).read_text().count("decodeURIComponent(") == 1 and "readFragment()" in (STATIC / page).read_text()
    if shutil.which("node") is None:
        pytest.skip("node not installed")
    script = js_function(page, "readFragment") + """
const out = [];
for (const hash of ["#%E0", "#ABCD2345", "#send%3DAB%20CD", ""]) { globalThis.location = { hash }; out.push(readFragment()); }
console.log(JSON.stringify(out));"""
    r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == ["", "ABCD2345", "send=AB CD", ""]


def test_cleanup_drops_dead_sessions(hub, frame, web_settings):
    from athena_hub import immich
    pair_browser(hub, frame)
    hub.post("/v1/web/passkey/login/options", headers=X)
    with db.closing(db.connect(db_path(web_settings))) as c:
        c.execute("UPDATE sessions SET expires_at = ?", (auth.iso(auth.now() - timedelta(days=1)),))
        c.execute("UPDATE webauthn_challenges SET expires_at = ?", (auth.iso(auth.now() - timedelta(minutes=1)),))
    immich.cleanup(web_settings, db_path(web_settings))
    with db.closing(db.connect(db_path(web_settings))) as c:
        assert c.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM webauthn_challenges").fetchone()[0] == 0


def test_agent_feedback_says_whether_an_admin_sent_it(hub, frame, web_settings, admin_session):
    use_session(hub, admin_session)
    mine = hub.post("/v1/feedback", data={"text": "Night mode could be livelier", "category": "idea"}, headers=X).json()["id"]
    pair_browser(hub, frame, person="Sam", device="Sam's Laptop")
    theirs = hub.post("/v1/feedback", data={"text": "Bigger clock", "category": "idea"}, headers=X).json()["id"]
    agent = make_token(web_settings, "agent", "poller")
    flags = {i["id"]: i["fromAdmin"] for i in hub.get("/v1/agent/feedback", headers=bearer(agent)).json()["items"]}
    assert flags == {mine: True, theirs: False}
