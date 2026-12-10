"""Linking devices to one person: link codes, new devices joining with one, a paired device moving (and merging its old
person away), and the CLI merge. Person 1 is Amber, the admin, with one browser (see test_web.admin_session)."""
import json
import logging
import shutil
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from athena_hub import admin, auth, db
from athena_hub.app import STATIC, create_app
from conftest import bearer, jpeg_bytes, pair_phone
from test_web import (X, SoftAuthenticator, admin_session, b64, db_path, frame, hub, js_function, login,  # noqa: F401 (fixtures)
                      other_address, pair_browser, register_passkey, session_of, use_session, web_settings)


def make_code(c, headers: dict) -> str:
    r = c.post("/v1/me/link-code", headers=headers)
    assert r.status_code == 201, r.text
    assert r.json()["expiresInS"] == 600 and len(r.json()["code"]) == 8
    return r.json()["code"]


def amber_code(hub, admin_session) -> str:
    use_session(hub, admin_session)
    return make_code(hub, X)


def link_phone(c, code: str, device="Carina"):
    return c.post("/v1/link", json={"code": code, "deviceName": device, "platform": "ios", "appVersion": "1.4.0"})


def db_rows(settings, sql: str, *args) -> list:
    with db.closing(db.connect(db_path(settings))) as c:
        return [dict(r) for r in c.execute(sql, args)]


def snapshot(phone: str, c) -> None:
    now = datetime.now(UTC)
    snap = {"windowStart": now.isoformat(), "windowEnd": (now + timedelta(days=7)).isoformat(),
            "calendars": [{"id": "home", "name": "Home", "mode": "titles"}],
            "events": [{"calendarId": "home", "allDay": False, "start": (now + timedelta(hours=1)).isoformat(),
                        "end": (now + timedelta(hours=2)).isoformat(), "title": "Dinner"}]}
    assert c.put("/v1/me/calendar-snapshot", json=snap, headers=bearer(phone)).status_code == 204


# ---- Link codes ----------------------------------------------------------------------

def test_link_code_adds_a_phone_to_the_person(hub, admin_session, web_settings):
    use_session(hub, admin_session)
    amber_browser = hub.get("/v1/me").json()["clientId"]
    code = make_code(hub, X)
    use_session(hub, None)
    # Typed loosely: lower case, with a separator
    r = link_phone(hub, f"{code[:4].lower()}-{code[4:].lower()}")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["person"]["id"] == 1 and body["isAdmin"] is True and body["token"].startswith("ath_phone_")
    me = hub.get("/v1/me", headers=bearer(body["token"])).json()
    assert me["clientId"] == body["clientId"] and me["person"]["id"] == 1 and me["deviceName"] == "Carina"
    # Single use
    assert link_phone(hub, code).json() == {"detail": "invalid_code"}
    # Only the hash is stored, and the link is audited as made by the device whose code it was
    stored = db_rows(web_settings, "SELECT * FROM link_codes")
    assert stored[0]["code_sha256"] == auth.sha256(code) and code not in json.dumps(stored)
    assert stored[0]["created_by_client"] == amber_browser and stored[0]["used_at"]
    assert db_rows(web_settings, "SELECT actor_client_id FROM audit WHERE action = 'link' AND target = ?", body["clientId"]) == \
        [{"actor_client_id": amber_browser}]


def test_link_needs_a_phone_platform(hub, admin_session):
    code = amber_code(hub, admin_session)
    use_session(hub, None)
    for platform in ("web", "", "windows"):
        r = hub.post("/v1/link", json={"code": code, "deviceName": "x", "platform": platform})
        assert r.status_code == 422
    assert link_phone(hub, code).status_code == 201


def test_web_link_signs_a_new_browser_in_as_the_person(hub, frame, admin_session):
    pair_browser(hub, frame, person="Sam", device="Sam's laptop")
    sam = hub.get("/v1/me").json()
    code = make_code(hub, X)
    use_session(hub, None)
    assert hub.post("/v1/web/link", json={"code": code, "deviceName": "Sam's tablet"}).status_code == 403
    r = hub.post("/v1/web/link", json={"code": code, "deviceName": "Sam's tablet"}, headers=X)
    assert r.status_code == 201, r.text
    assert r.json()["person"]["id"] == sam["person"]["id"] and r.json()["isAdmin"] is False
    assert "httponly" in r.headers["set-cookie"].lower()
    me = hub.get("/v1/me").json()
    assert me["clientId"] == r.json()["clientId"] != sam["clientId"] and me["deviceName"] == "Sam's tablet"
    # Then a passkey, as after pairing
    a = SoftAuthenticator()
    assert register_passkey(hub, a).status_code == 201
    use_session(hub, None)
    assert login(hub, a).json()["clientId"] == r.json()["clientId"]


def test_one_live_code_per_person_and_they_expire(hub, frame, admin_session, web_settings):
    use_session(hub, admin_session)
    first = make_code(hub, X)
    # Another of Amber's devices makes one: the first stops working
    phone = link_phone(hub, first).json()["token"]
    second = make_code(hub, bearer(phone))
    third = make_code(hub, X)
    use_session(hub, None)
    assert link_phone(hub, second).status_code == 400
    with db.closing(db.connect(db_path(web_settings))) as c:
        c.execute("UPDATE link_codes SET expires_at = ? WHERE code_sha256 = ?", (auth.iso(auth.now() - timedelta(seconds=1)), auth.sha256(third)))
    assert link_phone(hub, third).json() == {"detail": "invalid_code"}
    for junk in ("", "!!!!", "23456789"):
        assert link_phone(hub, junk).json() == {"detail": "invalid_code"}
    # A pairing code from the frame isn't a link code
    pairing = hub.post("/v1/frame/pairing-codes", headers=bearer(frame)).json()["code"]
    assert link_phone(hub, pairing).status_code == 400


def test_a_code_dies_with_the_device_that_made_it(hub, frame, admin_session):
    sam = pair_phone(hub, frame, person="Sam")
    code = make_code(hub, bearer(sam))
    assert hub.delete("/v1/me", headers=bearer(sam)).status_code == 204
    assert link_phone(hub, code).status_code == 400
    # Or with it moving to someone else
    jo = pair_phone(hub, frame, person="Jo")
    jo_tablet = link_phone(hub, make_code(hub, bearer(jo)), "Jo's tablet").json()["token"]
    code = make_code(hub, bearer(jo_tablet))
    use_session(hub, admin_session)
    assert hub.post("/v1/me/join", json={"code": make_code(hub, X)}, headers=bearer(jo_tablet)).status_code == 200
    assert link_phone(hub, code).status_code == 400


def test_wrong_link_codes_count_as_guesses(hub, frame, admin_session):
    code = amber_code(hub, admin_session)
    use_session(hub, None)
    for _ in range(10):
        assert link_phone(hub, "ZZZZZZZZ").status_code == 400
    # The limit is per address and shared with pairing: even the right code is turned away now
    assert link_phone(hub, code).status_code == 429
    assert hub.post("/v1/web/link", json={"code": code, "deviceName": "x"}, headers=X).status_code == 429
    assert hub.post("/v1/pair", json={"code": "ZZZZZZZZ", "deviceName": "x", "personName": "y"}).status_code == 429
    assert link_phone(other_address(hub, "203.0.113.9"), code).status_code == 201


def test_making_codes_is_capped(hub, admin_session):
    use_session(hub, admin_session)
    for _ in range(10):
        make_code(hub, X)
    assert hub.post("/v1/me/link-code", headers=X).json() == {"detail": "rate_limited"}


def test_link_code_needs_a_person_device(hub, frame, web_settings):
    assert hub.post("/v1/me/link-code").status_code == 401
    assert hub.post("/v1/me/link-code", headers=bearer(frame)).status_code == 401
    visitor = hub.post("/v1/web/session", json={"code": hub.post("/v1/frame/pairing-codes", headers=bearer(frame)).json()["code"]}).json()["token"]
    assert hub.post("/v1/me/link-code", headers=bearer(visitor)).status_code == 401


# ---- Joining: a paired device moves to another person ---------------------------------

def test_amber_joins_her_phone_to_her_browser(hub, frame, admin_session, web_settings):
    """Her case: laptop browser is person 1 (admin), her phone paired on its own as person 2."""
    phone = pair_phone(hub, frame, person="Amber", device="Carina")
    assert hub.get("/v1/me", headers=bearer(phone)).json()["person"]["id"] == 2
    photo = hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=bearer(phone)).json()["id"]
    snapshot(phone, hub)
    fb = hub.post("/v1/feedback", data={"text": "Bigger clock", "category": "idea"}, headers=bearer(phone)).json()["id"]
    # Her phone's person had an Immich key, and a photo half uploaded with it; person 1 has none
    with db.closing(db.connect(db_path(web_settings))) as c:
        c.execute("UPDATE people SET immich_key_enc = 'sealed-2', immich_key_status = 'rejected' WHERE id = 2")
        c.execute("UPDATE photos SET immich_uploader = 'person:2:abcdef0123456789', immich_asset_id = 'asset-1' WHERE id = ?", (photo,))

    code = amber_code(hub, admin_session)
    r = hub.post("/v1/me/join", json={"code": code}, headers=bearer(phone))
    assert r.status_code == 200, r.text
    assert r.json() == {"person": r.json()["person"], "isAdmin": True, "merged": True} and r.json()["person"]["id"] == 1

    me = hub.get("/v1/me", headers=bearer(phone)).json()
    assert me["person"]["id"] == 1 and me["isAdmin"] is True
    assert hub.get("/v1/admin/clients", headers=bearer(phone)).status_code == 200
    # Everything of person 2's is person 1's now, seen from her browser
    use_session(hub, admin_session)
    assert [p["id"] for p in hub.get("/v1/me/photos").json()["items"]] == [photo]
    assert [f["id"] for f in hub.get("/v1/me/feedback").json()["items"]] == [fb]
    cal = hub.get("/v1/frame/calendar", headers=bearer(frame)).json()
    assert [p["id"] for p in cal["people"]] == [1] and [e["person"] for e in cal["events"]] == [1]
    # The key came along (person 1 had none), and the half-done upload keeps its asset under the new id
    assert db_rows(web_settings, "SELECT id, immich_key_enc, immich_key_status, merged_into FROM people ORDER BY id") == [
        {"id": 1, "immich_key_enc": "sealed-2", "immich_key_status": "rejected", "merged_into": None},
        {"id": 2, "immich_key_enc": None, "immich_key_status": None, "merged_into": 1}]
    assert db_rows(web_settings, "SELECT person_id, immich_uploader, immich_asset_id FROM photos") == [
        {"person_id": 1, "immich_uploader": "person:1:abcdef0123456789", "immich_asset_id": "asset-1"}]
    assert {r["action"]: r["target"] for r in db_rows(web_settings, "SELECT action, target FROM audit WHERE action IN ('client_joined', 'person_merged')")} \
        == {"client_joined": f"{me['clientId']}:2->1", "person_merged": "2->1"}
    # Person 2's id is never handed out again
    sam = pair_phone(hub, frame, person="Sam")
    assert hub.get("/v1/me", headers=bearer(sam)).json()["person"]["id"] == 3
    # The code was used up
    assert link_phone(hub, code).status_code == 400


def test_the_survivors_immich_key_wins_and_waiting_photos_retry(hub, frame, admin_session, web_settings):
    phone = pair_phone(hub, frame, person="Amber", device="Carina")
    photo = hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=bearer(phone)).json()["id"]
    with db.closing(db.connect(db_path(web_settings))) as c:
        c.execute("UPDATE people SET immich_key_enc = 'sealed-1' WHERE id = 1")
        c.execute("UPDATE people SET immich_key_enc = 'sealed-2', immich_key_status = 'rejected' WHERE id = 2")
        c.execute("UPDATE photos SET last_error = 'personal_key_rejected', key_refusals = 2, key_refused_at = ?, next_attempt_at = ?"
                  " WHERE id = ?", (auth.iso(auth.now()), auth.iso(auth.now() + timedelta(minutes=15)), photo))
    assert hub.post("/v1/me/join", json={"code": amber_code(hub, admin_session)}, headers=bearer(phone)).json()["merged"] is True
    assert db_rows(web_settings, "SELECT id, immich_key_enc, immich_key_status FROM people ORDER BY id") == [
        {"id": 1, "immich_key_enc": "sealed-1", "immich_key_status": None}, {"id": 2, "immich_key_enc": None, "immich_key_status": None}]
    assert db_rows(web_settings, "SELECT person_id, immich_status, last_error, key_refusals, next_attempt_at FROM photos") == [
        {"person_id": 1, "immich_status": "pending", "last_error": None, "key_refusals": 0, "next_attempt_at": None}]


def test_a_browser_that_joined_still_logs_in_with_its_passkey(hub, frame, admin_session, web_settings):
    pair_browser(hub, frame, person="Sam", device="Sam's laptop")
    sam = hub.get("/v1/me").json()
    a = SoftAuthenticator()
    assert register_passkey(hub, a).status_code == 201
    sam_session = session_of(hub)
    code = amber_code(hub, admin_session)
    use_session(hub, sam_session)
    r = hub.post("/v1/me/join", json={"code": code}, headers=X)
    assert r.status_code == 200 and r.json()["merged"] is True and r.json()["person"]["id"] == 1 and r.json()["isAdmin"] is True
    # The session carries on, now as person 1
    assert hub.get("/v1/me").json()["person"]["id"] == 1

    hub.post("/v1/web/logout", headers=X)
    r = login(hub, a)
    assert r.status_code == 200, r.text
    assert r.json() == {"clientId": sam["clientId"], "person": r.json()["person"], "isAdmin": True} and r.json()["person"]["id"] == 1
    # Registering again excludes the moved passkey, and a new one carries person 1's handle
    options = hub.post("/v1/web/passkey/register/options", headers=X).json()
    assert b64(a.cred_id) in [e["id"] for e in options["excludeCredentials"]]
    b = SoftAuthenticator()
    assert hub.post("/v1/web/passkey/register/verify", json={"credential": b.create(options)}, headers=X).status_code == 201
    assert b.user_handle != a.user_handle
    use_session(hub, None)
    assert login(hub, b).status_code == 200
    # Each passkey is checked against its own handle: a's credential claiming b's is refused
    use_session(hub, None)
    own, a.user_handle = a.user_handle, b.user_handle
    assert login(hub, a).status_code == 400
    a.user_handle = own
    assert login(hub, a).status_code == 200
    assert {r["user_handle"] for r in db_rows(web_settings, "SELECT user_handle FROM passkeys")} == {own, b.user_handle}


def test_a_passkey_registration_started_before_joining_fails(hub, frame, admin_session):
    pair_browser(hub, frame, person="Sam")
    sam_session = session_of(hub)
    options = hub.post("/v1/web/passkey/register/options", headers=X).json()
    code = amber_code(hub, admin_session)
    use_session(hub, sam_session)
    assert hub.post("/v1/me/join", json={"code": code}, headers=X).status_code == 200
    # It would carry Sam's old handle, which no longer names this browser's person
    assert hub.post("/v1/web/passkey/register/verify", json={"credential": SoftAuthenticator().create(options)}, headers=X).status_code == 400


def test_admin_rights_follow_the_surviving_id(hub, frame, admin_session, web_settings, caplog):
    sam = pair_phone(hub, frame, person="Sam")
    code = make_code(hub, bearer(sam))
    # Amber's only device joins Sam: person 1 is merged into Sam's person 2, who isn't an admin
    use_session(hub, admin_session)
    r = hub.post("/v1/me/join", json={"code": code}, headers=X)
    assert r.json()["merged"] is True and r.json()["person"]["id"] == 2 and r.json()["isAdmin"] is False
    assert hub.get("/v1/me").json()["isAdmin"] is False
    assert hub.get("/v1/admin/clients").status_code == 403
    # The hub still starts with ATHENA_ADMIN_PERSONS naming the merged id, and says so
    with caplog.at_level(logging.WARNING):
        with TestClient(create_app(web_settings)) as c:
            assert c.get("/healthz").status_code == 200
    assert "merged into person 2" in caplog.text
    # Listing the survivor makes them (and every device of theirs) an admin
    with TestClient(create_app(replace(web_settings, admin_persons=frozenset({2})))) as c:
        assert c.get("/v1/admin/clients", headers=bearer(sam)).status_code == 200
        use_session(c, admin_session)
        assert c.get("/v1/me").json()["isAdmin"] is True


def test_joining_moves_only_the_device_when_others_remain(hub, frame, admin_session, web_settings):
    sam_phone = pair_phone(hub, frame, person="Sam")
    sam_tablet = link_phone(hub, make_code(hub, bearer(sam_phone)), "Sam's tablet").json()["token"]
    photo = hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=bearer(sam_phone)).json()["id"]
    snapshot(sam_phone, hub)
    fb = hub.post("/v1/feedback", data={"text": "Bigger clock", "category": "idea"}, headers=bearer(sam_phone)).json()["id"]
    with db.closing(db.connect(db_path(web_settings))) as c:
        c.execute("UPDATE people SET immich_key_enc = 'sealed-2' WHERE id = 2")
    stale = make_code(hub, bearer(sam_phone))

    r = hub.post("/v1/me/join", json={"code": amber_code(hub, admin_session)}, headers=bearer(sam_phone))
    assert r.json() == {"person": r.json()["person"], "isAdmin": True, "merged": False} and r.json()["person"]["id"] == 1
    # Sam's person stays, with the tablet, the photos sent as Sam and the key
    assert hub.get("/v1/me", headers=bearer(sam_tablet)).json()["person"]["id"] == 2
    assert [p["id"] for p in hub.get("/v1/me/photos", headers=bearer(sam_tablet)).json()["items"]] == [photo]
    assert db_rows(web_settings, "SELECT id, immich_key_enc, merged_into FROM people WHERE id = 2") == [
        {"id": 2, "immich_key_enc": "sealed-2", "merged_into": None}]
    # The phone takes what is its own: its calendars and feedback
    cal = hub.get("/v1/frame/calendar", headers=bearer(frame)).json()
    assert [p["id"] for p in cal["people"]] == [1]
    use_session(hub, admin_session)
    assert hub.get("/v1/me/photos").json()["items"] == []
    assert [f["id"] for f in hub.get("/v1/me/feedback").json()["items"]] == [fb]
    # The code it made for Sam's person died with the move
    assert link_phone(hub, stale).status_code == 400
    assert not db_rows(web_settings, "SELECT 1 FROM audit WHERE action = 'person_merged'")


def test_joining_your_own_person_conflicts_and_keeps_the_code(hub, admin_session):
    code = amber_code(hub, admin_session)
    r = hub.post("/v1/me/join", json={"code": code}, headers=X)
    assert r.status_code == 409 and r.json() == {"detail": "same_person"}
    assert link_phone(hub, code).status_code == 201


def test_join_with_a_bad_code(hub, frame, admin_session, web_settings):
    sam = pair_phone(hub, frame, person="Sam")
    code = amber_code(hub, admin_session)
    for junk in ("", "ZZZZZZZZ", code[:7]):
        assert hub.post("/v1/me/join", json={"code": junk}, headers=bearer(sam)).json() == {"detail": "invalid_code"}
    use_session(hub, None)
    assert hub.post("/v1/me/join", json={"code": code}).status_code == 401
    assert hub.post("/v1/me/join", json={"code": code}, headers=bearer(frame)).status_code == 401
    # Used, or expired
    assert hub.post("/v1/me/join", json={"code": code}, headers=bearer(sam)).status_code == 200
    jo = pair_phone(hub, frame, person="Jo")
    assert hub.post("/v1/me/join", json={"code": code}, headers=bearer(jo)).json() == {"detail": "invalid_code"}
    use_session(hub, admin_session)
    expired = make_code(hub, X)
    with db.closing(db.connect(db_path(web_settings))) as c:
        c.execute("UPDATE link_codes SET expires_at = ?", (auth.iso(auth.now() - timedelta(seconds=1)),))
    assert hub.post("/v1/me/join", json={"code": expired}, headers=bearer(jo)).status_code == 400
    # Each wrong one counted (5 so far from this address), up to 10 an hour
    for _ in range(5):
        hub.post("/v1/me/join", json={"code": "ZZZZZZZZ"}, headers=bearer(jo))
    assert hub.post("/v1/me/join", json={"code": "ZZZZZZZZ"}, headers=bearer(jo)).status_code == 429


def test_a_merged_persons_revoked_devices_move_too(hub, frame, admin_session, web_settings):
    old = pair_phone(hub, frame, person="Amber", device="Old phone")
    fb = hub.post("/v1/feedback", data={"text": "Old idea", "category": "idea"}, headers=bearer(old)).json()["id"]
    new = link_phone(hub, make_code(hub, bearer(old)), "New phone").json()["token"]
    assert hub.delete("/v1/me", headers=bearer(old)).status_code == 204
    assert hub.post("/v1/me/join", json={"code": amber_code(hub, admin_session)}, headers=bearer(new)).json()["merged"] is True
    assert {r["person_id"] for r in db_rows(web_settings, "SELECT person_id FROM clients WHERE kind = 'phone'")} == {1}
    assert [f["id"] for f in hub.get("/v1/me/feedback").json()["items"]] == [fb]


# ---- Admin CLI ----------------------------------------------------------------------

def test_cli_merges_people(hub, frame, web_settings, monkeypatch, capsys):
    sam_phone = pair_phone(hub, frame, person="Sam")
    hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=bearer(sam_phone))
    snapshot(sam_phone, hub)
    pair_browser(hub, frame, person="Sam again", device="Sam's laptop")
    a = SoftAuthenticator()
    register_passkey(hub, a)
    monkeypatch.setenv("ATHENA_DATA_DIR", str(web_settings.data_dir))

    assert admin.main(["merge-people", "2", "3"]) == 0
    out = capsys.readouterr().out
    assert "merged person 2 into person 3: 1 clients, 1 photos, 1 calendars, 0 passkeys, 0 feedback" in out
    assert "Sam" not in out
    assert hub.get("/v1/me", headers=bearer(sam_phone)).json()["person"] == {"id": 3, "name": "Sam again", "colour": hub.get("/v1/me").json()["person"]["colour"]}
    use_session(hub, None)
    assert login(hub, a).json()["person"]["id"] == 3

    for argv in (["merge-people", "2", "3"], ["merge-people", "3", "3"], ["merge-people", "3", "99"], ["merge-people", "3", "2"]):
        assert admin.main(argv) == 1
    assert admin.main(["merge-people", "x", "3"]) == 2
    assert db_rows(web_settings, "SELECT target FROM audit WHERE action = 'person_merged'") == [{"target": "2->3"}]


def test_cli_merge_drops_the_merged_persons_half_done_passkey_registrations(hub, frame, admin_session, web_settings, monkeypatch):
    pair_browser(hub, frame, person="Sam")
    sam_session = session_of(hub)
    sam_options = hub.post("/v1/web/passkey/register/options", headers=X).json()
    use_session(hub, admin_session)
    amber_options = hub.post("/v1/web/passkey/register/options", headers=X).json()
    monkeypatch.setenv("ATHENA_DATA_DIR", str(web_settings.data_dir))
    assert admin.main(["merge-people", "2", "1"]) == 0
    # Sam's carried Sam's old handle; the survivor's own registration is untouched
    use_session(hub, sam_session)
    assert hub.post("/v1/web/passkey/register/verify", json={"credential": SoftAuthenticator().create(sam_options)}, headers=X).status_code == 400
    use_session(hub, admin_session)
    assert hub.post("/v1/web/passkey/register/verify", json={"credential": SoftAuthenticator().create(amber_options)}, headers=X).status_code == 201


# ---- Migration ----------------------------------------------------------------------

def test_existing_passkeys_get_their_persons_user_handle(tmp_path, monkeypatch):
    path = tmp_path / "hub.db"
    # Everything before the linking migration, wherever later ones put it in the list
    before = next(i for i, sql in enumerate(db.MIGRATIONS) if "CREATE TABLE link_codes" in sql)
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:before])
    db.migrate(path)
    with db.closing(db.connect(path)) as c, db.transaction(c):
        person = auth.create_person(c, "Amber")
        c.execute("UPDATE people SET webauthn_user_id = 'handle-1' WHERE id = ?", (person,))
        client_id, _ = auth.create_client(c, "browser", "Laptop", person, "web")
        c.execute("INSERT INTO passkeys (credential_id, client_id, person_id, public_key, sign_count, created_at) VALUES ('cred', ?, ?, x'00', 0, '')",
                  (client_id, person))
    monkeypatch.undo()
    db.migrate(path)
    with db.closing(db.connect(path)) as c:
        assert c.execute("SELECT user_handle FROM passkeys").fetchone()[0] == "handle-1"
        assert c.execute("SELECT merged_into FROM people").fetchone()[0] is None


@pytest.mark.parametrize("path", ["/v1/me/link-code", "/v1/me/join"])
def test_cookie_requests_need_the_csrf_header(hub, admin_session, path):
    use_session(hub, admin_session)
    assert hub.post(path, json={"code": "ZZZZZZZZ"}).json() == {"detail": "csrf"}


# ---- Dashboard ----------------------------------------------------------------------

def test_dashboard_links_and_joins():
    page = (STATIC / "dashboard.html").read_text()
    for id_ in ("link-form", "use-link-code", "link-show", "link-code", "join-form", "join-code"):
        assert f'id="{id_}"' in page, id_
    script = (STATIC / "dashboard.js").read_text()
    for call in ('"/v1/web/link"', '"/v1/me/link-code"', '"/v1/me/join"'):
        assert call in script, call


def test_dashboard_link_code_helpers():
    if shutil.which("node") is None:
        pytest.skip("node not installed")
    script = js_function("dashboard.js", "spacedCode") + js_function("dashboard.js", "countdown") + """
console.log(JSON.stringify([spacedCode("ABCD2345"), spacedCode("ABC"), countdown(600), countdown(545.2), countdown(9), countdown(-3)]));"""
    r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == ["ABCD 2345", "ABC", "10:00", "9:06", "0:09", "0:00"]
