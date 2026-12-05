"""Browser sessions, passkeys, the dashboard's endpoints and admin rules.

Passkeys use a software authenticator (a P-256 key with "none" attestation), so the real webauthn verification runs.
"""
import base64
import hashlib
import io
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from PIL import Image

from athena_hub import auth, db
from athena_hub.app import create_app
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
    # Person 1 (the first one paired) is the admin
    return Settings(data_dir=tmp_path, public_url=LOCAL, min_free_bytes=0, inbox_hold_seconds=1.0, admin_persons=frozenset({1}))


@pytest.fixture
def hub(web_settings):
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
    assert body["person"]["name"] == "Amber" and body["isAdmin"] is True and "token" not in body
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("athena_session=ath_session_")
    lowered = cookie.lower()
    assert "httponly" in lowered and "samesite=strict" in lowered and "path=/" in lowered and "max-age=2592000" in lowered
    assert "secure" not in lowered  # plain http only because the public URL is http://localhost
    me = hub.get("/v1/me").json()
    assert me["clientId"] == body["clientId"] and me["deviceName"] == "Laptop" and me["isAdmin"] is True


def test_session_token_is_stored_hashed(hub, frame, web_settings):
    pair_browser(hub, frame)
    token = session_of(hub)
    with db.closing(db.connect(db_path(web_settings))) as c:
        rows = c.execute("SELECT token_sha256, expires_at FROM sessions").fetchall()
        kinds = [r[0] for r in c.execute("SELECT kind FROM clients WHERE kind = 'browser'")]
    assert [r["token_sha256"] for r in rows] == [auth.sha256(token)] and kinds == ["browser"]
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

def test_passkey_register_then_login(hub, frame, web_settings):
    client_id = pair_browser(hub, frame).json()["clientId"]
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


# ---- People and their things ---------------------------------------------------------

def test_me_photos_thumbs_and_hide(hub, frame):
    pair_browser(hub, frame, person="Amber")  # person 1: admin
    admin_session = session_of(hub)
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
    assert hub.get("/v1/frame/inbox?after=0", headers=bearer(frame)).json()["items"] == []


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


# ---- Admin ---------------------------------------------------------------------------

def test_admin_endpoints_need_an_admin(hub, frame):
    pair_browser(hub, frame, person="Amber")  # admin
    sam = pair_phone(hub, frame, person="Sam")
    for method, path in [("get", "/v1/admin/clients"), ("get", "/v1/admin/frame-settings"), ("post", "/v1/admin/clients/c_x/revoke")]:
        assert getattr(hub, method)(path, headers=bearer(sam)).status_code == 403
    assert hub.put("/v1/admin/frame-settings", json={}, headers=bearer(sam)).status_code == 403
    use_session(hub, None)
    assert hub.get("/v1/admin/clients").status_code == 401
    assert hub.get("/v1/admin/clients", headers=bearer(frame)).status_code == 401


def test_admin_phone_counts_too(hub, frame):
    amber_phone = pair_phone(hub, frame, person="Amber")  # person 1
    assert hub.get("/v1/admin/clients", headers=bearer(amber_phone)).status_code == 200
    assert hub.get("/v1/me", headers=bearer(amber_phone)).json()["isAdmin"] is True


def test_admin_lists_and_revokes_clients(hub, frame, web_settings):
    me = pair_browser(hub, frame).json()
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
    frame_row = next(i for i in items if i["kind"] == "frame")
    assert hub.post(f"/v1/admin/clients/{frame_row['id']}/revoke", headers=X).status_code == 204
    assert hub.post("/v1/pair", json={"code": code, "deviceName": "x", "personName": "x"}).status_code == 400
    assert me["clientId"] in {i["id"] for i in items}


def test_revoking_a_browser_voids_its_sessions_and_passkeys(hub, frame):
    pair_browser(hub, frame, person="Amber")  # admin
    admin_session = session_of(hub)
    use_session(hub, None)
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


def test_frame_settings_round_trip(hub, frame):
    pair_browser(hub, frame)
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
])
def test_frame_settings_validation(hub, frame, bad):
    pair_browser(hub, frame)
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
