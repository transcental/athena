"""AiMOR photos from the frame, adding them to Immich, and people's own Immich API keys."""
import asyncio
import hashlib
import io
import json
import logging
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from PIL import Image

from athena_hub import auth, db, immich
from athena_hub.app import create_app
from athena_hub.config import Settings
from conftest import bearer, jpeg_bytes, make_token, pair_phone, photos_in
# Fixtures from the dashboard tests; they pick up this module's web_settings
from test_web import LOCAL, X, admin_session, db_path, frame, hub, use_session  # noqa: F401

SECRETS_KEY = Fernet.generate_key().decode()
PERSONAL_KEY = "personal-immich-key-0123456789abcdef"


@pytest.fixture
def web_settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path, public_url=LOCAL, min_free_bytes=0, inbox_hold_seconds=1.0, admin_persons=frozenset({1}),
                    immich_url="https://immich.test", immich_album_id="album-1", immich_upload_key="household-key",
                    secrets_key=SECRETS_KEY)


def sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def png_bytes(size=(600, 400)) -> bytes:
    out = io.BytesIO()
    Image.new("RGBA", size, (10, 200, 90, 255)).save(out, "PNG")
    return out.getvalue()


def report(c, frame_token, *files: tuple[str, bytes]):
    r = c.put("/v1/frame/aimor", json={"items": [{"sha1": sha1(b), "name": n, "bytes": len(b)} for n, b in files]},
              headers=bearer(frame_token))
    assert r.status_code == 200, r.text
    return r.json()["missing"]


def send(c, frame_token, data: bytes, name: str | None = None):
    return c.put(f"/v1/frame/aimor/{name or sha1(data)}", content=data, headers=bearer(frame_token))


def rows(settings, sql="SELECT * FROM aimor_photos ORDER BY rowid"):
    with db.closing(db.connect(db_path(settings))) as c:
        return [dict(r) for r in c.execute(sql)]


A, B, C = jpeg_bytes((800, 600)), png_bytes(), jpeg_bytes((640, 480), orientation=6)


# ---- Frame: listing and uploading --------------------------------------------------------

def test_frames_have_the_aimor_scope_and_others_do_not(hub, frame, web_settings):
    assert "aimor:write" in auth.SCOPES["frame"]
    assert report(hub, frame, ("a.jpg", A)) == [sha1(A)]
    sam = pair_phone(hub, frame, person="Sam")
    assert hub.put("/v1/frame/aimor", json={"items": []}, headers=bearer(sam)).status_code == 401
    assert send(hub, sam, A).status_code == 401
    assert hub.put("/v1/frame/aimor", json={"items": []}).status_code == 401


def test_existing_frames_get_the_aimor_scope(tmp_path, monkeypatch):
    path = tmp_path / "hub.db"
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:7])
    db.migrate(path)
    token = auth.new_token("frame")
    with db.closing(db.connect(path)) as c:
        c.execute("INSERT INTO clients (id, kind, name, scopes, token_sha256, created_at) VALUES (?,?,?,?,?,?)",
                  (auth.new_client_id(), "frame", "frame", json.dumps(auth.SCOPES["frame"][:-1]), auth.sha256(token), auth.iso(auth.now())))
    monkeypatch.undo()
    with TestClient(create_app(Settings(data_dir=tmp_path, min_free_bytes=0))) as c:
        assert report(c, token, ("a.jpg", A)) == [sha1(A)]


def test_reconcile_inserts_uploads_and_forgets(hub, frame, web_settings):
    assert report(hub, frame, ("/sdcard/aimor/image/a.jpg", A), ("b.png", B)) == [sha1(A), sha1(B)]
    r = send(hub, frame, A)
    assert r.status_code == 201 and r.json() == {"sha1": sha1(A)}
    # Sending it again is a no-op
    assert send(hub, frame, A).status_code == 200
    stored = rows(web_settings)
    assert [(s["sha1"], s["name"], s["bytes"]) for s in stored] == [(sha1(A), "a.jpg", len(A)), (sha1(B), "b.png", len(B))]
    a = stored[0]
    assert a["mime"] == "image/jpeg" and Path(a["original_path"]).read_bytes() == A
    assert Path(a["original_path"]).parent == Path(web_settings.data_dir) / "aimor"
    with Image.open(a["thumb_path"]) as im:
        assert im.format == "JPEG" and max(im.size) <= 960 and im.size[0] <= 480
    assert report(hub, frame, ("a.jpg", A), ("b.png", B)) == [sha1(B)]

    # A goes from the frame: its row and files go too
    assert report(hub, frame, ("b.png", B)) == [sha1(B)]
    assert [s["sha1"] for s in rows(web_settings)] == [sha1(B)]
    assert not Path(a["original_path"]).exists() and not Path(a["thumb_path"]).exists()


def test_photos_added_to_immich_keep_their_row(hub, frame, web_settings, admin_session):
    report(hub, frame, ("b.png", B))
    assert send(hub, frame, B).status_code == 201
    use_session(hub, admin_session)
    assert hub.post(f"/v1/admin/aimor/{sha1(B)}/immich", headers=X).status_code == 201
    kept = rows(web_settings)[0]
    assert report(hub, frame) == []
    after = rows(web_settings)
    assert len(after) == 1 and after[0]["photo_id"] == kept["photo_id"]
    assert after[0]["original_path"] is None and after[0]["thumb_path"] is None
    assert not Path(kept["original_path"]).exists() and not Path(kept["thumb_path"]).exists()
    # The copy queued for Immich is its own file and stays
    photo = rows(web_settings, "SELECT * FROM photos")[0]
    assert Path(photo["original_path"]).read_bytes() == B
    assert hub.get("/v1/admin/aimor").json()["items"] == []
    # Back on the frame: asked for again, and still linked
    assert report(hub, frame, ("b.png", B)) == [sha1(B)]
    send(hub, frame, B)
    assert hub.get("/v1/admin/aimor").json()["items"][0]["immich"] == "pending"


def test_upload_checks(hub, frame, web_settings):
    report(hub, frame, ("a.jpg", A))
    # Bytes that aren't the named photo
    assert send(hub, frame, A[:-10], name=sha1(A)).json() == {"detail": "hash_mismatch"}
    assert send(hub, frame, B).status_code == 404 and send(hub, frame, B).json() == {"detail": "not_listed"}
    assert send(hub, frame, A, name=sha1(A).upper()).status_code == 400
    assert send(hub, frame, A, name="xyz").json() == {"detail": "bad_sha1"}
    text = b"not an image at all"
    report(hub, frame, ("t.jpg", text))
    assert send(hub, frame, text).json() == {"detail": "unsupported_type"}
    assert not any((Path(web_settings.data_dir) / "aimor").iterdir())
    assert not any((Path(web_settings.data_dir) / "tmp").iterdir())


def test_upload_size_caps(web_settings, hub, frame):
    # Before auth and routing: the 41 MB cap is this route's alone
    assert hub.put(f"/v1/frame/aimor/{'a' * 40}", headers={"Content-Length": str(42 * 1024 * 1024)}).status_code == 413
    assert hub.put("/v1/frame/aimor", headers={"Content-Length": str(2 * 1024 * 1024)}).status_code == 413
    with TestClient(create_app(replace(web_settings, max_photo_bytes=len(A) - 1))) as c:
        r = c.put("/v1/frame/aimor", json={"items": [{"sha1": sha1(A), "name": "a.jpg", "bytes": len(A)}]}, headers=bearer(frame))
        assert r.status_code == 422 and r.json() == {"detail": "too_large"}
        # Listed smaller than it is: the stream is still capped
        c.put("/v1/frame/aimor", json={"items": [{"sha1": sha1(A), "name": "a.jpg", "bytes": 10}]}, headers=bearer(frame))
        assert send(c, frame, A).status_code == 413


@pytest.mark.parametrize("bad", [
    {"items": [{"sha1": "g" * 40, "name": "a", "bytes": 1}]}, {"items": [{"sha1": "a" * 39, "name": "a", "bytes": 1}]},
    {"items": [{"sha1": "a" * 40, "name": "a", "bytes": 0}]}, {"items": [{"sha1": "a" * 40, "name": "a" * 256, "bytes": 1}]},
    {"items": [{"sha1": f"{i:040x}", "name": "a", "bytes": 1} for i in range(2001)]}, {"items": "x"},
])
def test_list_validation(hub, frame, bad):
    r = hub.put("/v1/frame/aimor", json=bad, headers=bearer(frame))
    assert r.status_code == 422


def test_list_cleans_names_and_takes_2000(hub, frame, web_settings):
    items = [{"sha1": f"{i:040X}", "name": f"dir/sub\\p\x07{i}.jpg" + "x" * 200, "bytes": 5} for i in range(2000)]
    missing = hub.put("/v1/frame/aimor", json={"items": items}, headers=bearer(frame)).json()["missing"]
    assert len(missing) == 2000 and missing[0] == f"{0:040x}"
    names = [r["name"] for r in rows(web_settings)]
    assert names[1].startswith("p1.jpgx") and len(names[1]) == 120


# ---- Admin: browsing and adding to Immich -----------------------------------------------

def test_admin_lists_and_adds_to_immich(hub, frame, web_settings, admin_session):
    report(hub, frame, ("a.jpg", A), ("b.png", B), ("c.jpg", C))
    for data in (A, B):
        send(hub, frame, data)
    use_session(hub, admin_session)
    items = hub.get("/v1/admin/aimor").json()["items"]
    # Only photos the hub has a copy of, in the frame's order
    assert items == [{"sha1": sha1(A), "name": "a.jpg", "bytes": len(A), "thumbUrl": f"/v1/admin/aimor/{sha1(A)}/thumb.jpg", "immich": None},
                     {"sha1": sha1(B), "name": "b.png", "bytes": len(B), "thumbUrl": f"/v1/admin/aimor/{sha1(B)}/thumb.jpg", "immich": None}]
    thumb = hub.get(items[1]["thumbUrl"])
    assert thumb.status_code == 200 and thumb.headers["content-type"] == "image/jpeg"
    assert hub.get(f"/v1/admin/aimor/{sha1(C)}/thumb.jpg").status_code == 404
    assert hub.get("/v1/admin/aimor/nope/thumb.jpg").status_code == 404

    r = hub.post(f"/v1/admin/aimor/{sha1(A)}/immich", headers=X)
    assert r.status_code == 201 and r.json()["immich"] == "pending"
    again = hub.post(f"/v1/admin/aimor/{sha1(A)}/immich", headers=X)
    assert again.status_code == 200 and again.json() == r.json()
    assert hub.post(f"/v1/admin/aimor/{sha1(C)}/immich", headers=X).status_code == 404
    assert hub.post(f"/v1/admin/aimor/{sha1(B)}/immich").status_code == 403  # CSRF
    assert hub.get("/v1/admin/aimor").json()["items"][0]["immich"] == "pending"

    photos = rows(web_settings, "SELECT * FROM photos")
    assert len(photos) == 1
    p = photos[0]
    me = hub.get("/v1/me").json()
    assert (p["id"], p["source"], p["immich_status"], p["display_path"], p["sha1"], p["mime"], p["bytes"]) == (
        r.json()["photoId"], "aimor", "pending", None, sha1(A), "image/jpeg", len(A))
    assert p["client_id"] == me["clientId"] and p["person_id"] == me["person"]["id"]
    assert Path(p["original_path"]).parent == Path(web_settings.data_dir) / "originals"
    audit = rows(web_settings, "SELECT action, target FROM audit WHERE action = 'aimor_immich'")
    assert audit == [{"action": "aimor_immich", "target": sha1(A)}]

    # Never in the frame's inbox
    items = hub.get("/v1/frame/inbox?after=0", headers=bearer(frame)).json()["items"]
    assert photos_in(items) == []
    assert hub.get(f"/v1/frame/photos/{p['seq']}.jpg", headers=bearer(frame)).status_code == 404


def test_aimor_admin_endpoints_need_an_admin(hub, frame, web_settings):
    report(hub, frame, ("a.jpg", A))
    send(hub, frame, A)
    sam = pair_phone(hub, frame, person="Sam")
    assert hub.get("/v1/admin/aimor", headers=bearer(sam)).status_code == 403
    assert hub.get(f"/v1/admin/aimor/{sha1(A)}/thumb.jpg", headers=bearer(sam)).status_code == 403
    assert hub.post(f"/v1/admin/aimor/{sha1(A)}/immich", headers=bearer(sam)).status_code == 403
    assert hub.get("/v1/admin/aimor", headers=bearer(frame)).status_code == 401
    assert rows(web_settings, "SELECT * FROM photos") == []


def test_added_aimor_photo_uploads_as_the_admin(hub, frame, web_settings, admin_session):
    report(hub, frame, ("c.jpg", C))
    send(hub, frame, C)
    use_session(hub, admin_session)
    hub.post(f"/v1/admin/aimor/{sha1(C)}/immich", headers=X)
    seen = []

    def handler(request: httpx.Request):
        seen.append((request.url.path, request.headers["x-api-key"]))
        if request.url.path == "/api/assets":
            return httpx.Response(201, json={"id": "asset-c", "status": "created"})
        return httpx.Response(200, json=[{"id": "asset-c", "success": True}])

    asyncio.run(immich.upload_pending(web_settings, db_path(web_settings), transport=httpx.MockTransport(handler)))
    assert seen == [("/api/assets", "household-key"), ("/api/albums/album-1/assets", "household-key")]
    assert hub.get("/v1/admin/aimor").json()["items"][0]["immich"] == "uploaded"


# ---- People's own Immich keys -----------------------------------------------------------

EDITOR = {"id": "album-1", "ownerId": "u-amber", "owner": {"id": "u-amber"},
          "albumUsers": [{"user": {"id": "u-viewer"}, "role": "viewer"}, {"user": {"id": "u1"}, "role": "editor"}]}


def immich_server(users=200, album=200, seen=None, album_body=EDITOR, user_id="u1"):
    def handler(request: httpx.Request):
        if seen is not None:
            seen.append((request.method, request.url.path, request.headers.get("x-api-key")))
        if request.url.path == "/api/users/me":
            return httpx.Response(users, json={"id": user_id})
        if request.url.path == "/api/albums/album-1":
            return httpx.Response(album, json=album_body)
        return httpx.Response(404)
    return httpx.MockTransport(handler)


def key_state(set_=False, status="ok", available=True):
    return {"available": available, "set": set_, "status": status}


def test_setting_a_personal_key(hub, frame, web_settings, admin_session, caplog):
    use_session(hub, admin_session)
    assert hub.get("/v1/me").json()["immichKey"] == key_state()
    seen = []
    hub.app.state.immich_transport = immich_server(seen=seen)
    with caplog.at_level(logging.DEBUG):
        r = hub.put("/v1/me/immich-key", json={"key": f"  {PERSONAL_KEY} "}, headers=X)
    assert r.status_code == 200 and r.json() == {"immichKey": key_state(True)}
    assert seen == [("GET", "/api/users/me", PERSONAL_KEY), ("GET", "/api/albums/album-1", PERSONAL_KEY)]
    me = hub.get("/v1/me")
    assert me.json()["immichKey"] == key_state(True)
    # Never handed back, logged or stored in the clear
    assert PERSONAL_KEY not in me.text and PERSONAL_KEY not in r.text and PERSONAL_KEY not in caplog.text
    stored = rows(web_settings, "SELECT immich_key_enc FROM people WHERE id = 1")[0]["immich_key_enc"]
    assert stored and PERSONAL_KEY not in stored
    assert Fernet(SECRETS_KEY).decrypt(stored.encode()).decode() == PERSONAL_KEY
    assert PERSONAL_KEY.encode() not in db_path(web_settings).read_bytes()
    assert rows(web_settings, "SELECT action FROM audit WHERE action LIKE 'immich_key%'") == [{"action": "immich_key_set"}]

    assert hub.put("/v1/me/immich-key", json={"key": PERSONAL_KEY}).status_code == 403  # CSRF
    assert hub.delete("/v1/me/immich-key", headers=X).status_code == 204
    assert hub.get("/v1/me").json()["immichKey"] == key_state()


@pytest.mark.parametrize("users, album, status, detail", [
    (401, 200, 422, "invalid_key"), (403, 200, 422, "invalid_key"), (200, 400, 422, "album_not_shared"),
    (200, 404, 422, "album_not_shared"), (503, 200, 502, "immich_unreachable"),
])
def test_personal_keys_are_checked_with_immich(hub, frame, web_settings, users, album, status, detail, caplog):
    phone = pair_phone(hub, frame, person="Sam")
    hub.app.state.immich_transport = immich_server(users, album)
    with caplog.at_level(logging.DEBUG):
        r = hub.put("/v1/me/immich-key", json={"key": PERSONAL_KEY}, headers=bearer(phone))
    assert (r.status_code, r.json()) == (status, {"detail": detail})
    assert PERSONAL_KEY not in caplog.text
    assert hub.get("/v1/me", headers=bearer(phone)).json()["immichKey"]["set"] is False


def test_unreachable_immich(hub, frame):
    phone = pair_phone(hub, frame, person="Sam")

    def down(request):
        raise httpx.ConnectError(f"no route for {request.headers['x-api-key']}")
    hub.app.state.immich_transport = httpx.MockTransport(down)
    r = hub.put("/v1/me/immich-key", json={"key": PERSONAL_KEY}, headers=bearer(phone))
    assert (r.status_code, r.json()) == (502, {"detail": "immich_unreachable"})


def test_personal_key_rules(hub, frame, web_settings):
    phone = pair_phone(hub, frame, person="Sam")
    hub.app.state.immich_transport = immich_server()
    for bad in ["", "x" * 201, "key\nwith a newline", "   ", "two words", "clé-non-ascii", "ключ", "tab\there"]:
        r = hub.put("/v1/me/immich-key", json={"key": bad}, headers=bearer(phone))
        assert (r.status_code, r.json()) == (422, {"detail": "invalid_key"}), bad
    # A client with no person behind it
    with db.closing(db.connect(db_path(web_settings))) as c, db.transaction(c):
        orphan = auth.create_client(c, "phone", "orphan")[1]
    assert hub.put("/v1/me/immich-key", json={"key": PERSONAL_KEY}, headers=bearer(orphan)).json() == {"detail": "no_person"}
    assert hub.delete("/v1/me/immich-key", headers=bearer(orphan)).json() == {"detail": "no_person"}
    # 10 checks an hour per client
    for _ in range(10):
        assert hub.put("/v1/me/immich-key", json={"key": PERSONAL_KEY}, headers=bearer(phone)).status_code == 200
    r = hub.put("/v1/me/immich-key", json={"key": PERSONAL_KEY}, headers=bearer(phone))
    assert r.status_code == 429 and r.json() == {"detail": "rate_limited"}


@pytest.mark.parametrize("change", [{"secrets_key": ""}, {"immich_url": ""}, {"immich_upload_key": ""}])
def test_personal_keys_need_immich_and_the_secrets_key(web_settings, change):
    with TestClient(create_app(replace(web_settings, admin_persons=frozenset(), **change))) as c:
        phone = pair_phone(c, make_token(web_settings, "frame"), person="Sam")
        c.app.state.immich_transport = immich_server()
        assert c.get("/v1/me", headers=bearer(phone)).json()["immichKey"] == key_state(available=False)
        r = c.put("/v1/me/immich-key", json={"key": PERSONAL_KEY}, headers=bearer(phone))
        assert (r.status_code, r.json()) == (503, {"detail": "not_configured"})


def test_a_malformed_secrets_key_stops_startup(web_settings):
    with pytest.raises(RuntimeError, match="ATHENA_SECRETS_KEY") as info:
        with TestClient(create_app(replace(web_settings, secrets_key="not-a-fernet-key"))):
            pass
    assert "not-a-fernet-key" not in str(info.value)
    assert SECRETS_KEY not in repr(web_settings)


def test_worker_uses_the_senders_own_key(hub, frame, web_settings, admin_session):
    sam = pair_phone(hub, frame, person="Sam")
    use_session(hub, admin_session)
    hub.app.state.immich_transport = immich_server()
    assert hub.put("/v1/me/immich-key", json={"key": PERSONAL_KEY}, headers=X).status_code == 200
    mine = hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=X).json()["id"]
    theirs = hub.post("/v1/photos", content=jpeg_bytes((640, 480)), headers=bearer(sam)).json()["id"]
    seen = []

    def handler(request: httpx.Request):
        seen.append((request.url.path, request.headers["x-api-key"]))
        if request.url.path == "/api/assets":
            return httpx.Response(201, json={"id": f"asset-{len(seen)}", "status": "created"})
        return httpx.Response(200, json=[{"success": True}])

    asyncio.run(immich.upload_pending(web_settings, db_path(web_settings), transport=httpx.MockTransport(handler)))
    assert seen == [("/api/assets", PERSONAL_KEY), ("/api/albums/album-1/assets", PERSONAL_KEY),
                    ("/api/assets", "household-key"), ("/api/albums/album-1/assets", "household-key")]
    status = {r["id"]: r["immich_status"] for r in rows(web_settings, "SELECT id, immich_status FROM photos")}
    assert status == {mine: "uploaded", theirs: "uploaded"}


def test_unreadable_personal_key_backs_off(hub, frame, web_settings, admin_session, caplog):
    use_session(hub, admin_session)
    hub.app.state.immich_transport = immich_server()
    hub.put("/v1/me/immich-key", json={"key": PERSONAL_KEY}, headers=X)
    hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=X)
    seen = []
    transport = httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(500))
    # The secrets key changed since the key was stored
    for changed in (Fernet.generate_key().decode(), ""):
        with db.closing(db.connect(db_path(web_settings))) as c:
            c.execute("UPDATE photos SET next_attempt_at = NULL")
        with caplog.at_level(logging.DEBUG):
            asyncio.run(immich.upload_pending(replace(web_settings, secrets_key=changed), db_path(web_settings), transport=transport))
    assert seen == []  # never sent with the household key instead
    row = rows(web_settings, "SELECT immich_status, attempts, last_error, next_attempt_at FROM photos")[0]
    assert row["immich_status"] == "pending" and row["attempts"] == 2 and row["last_error"] == "personal_key_unreadable"
    assert row["next_attempt_at"]
    assert PERSONAL_KEY not in caplog.text and SECRETS_KEY not in caplog.text


# ---- Review fixes: album roles, refused keys, which key uploaded, the AiMOR cap ----------

@pytest.mark.parametrize("album_body, user_id, ok", [
    (EDITOR, "u1", True), (EDITOR, "u-amber", True), (EDITOR, "u-viewer", False), (EDITOR, "u-stranger", False),
    ({"id": "album-1", "ownerId": "u1", "albumUsers": []}, "u1", True), ({"id": "album-1"}, "u1", False),
])
def test_the_key_must_be_able_to_add_to_the_album(hub, frame, album_body, user_id, ok):
    phone = pair_phone(hub, frame, person="Sam")
    hub.app.state.immich_transport = immich_server(album_body=album_body, user_id=user_id)
    r = hub.put("/v1/me/immich-key", json={"key": PERSONAL_KEY}, headers=bearer(phone))
    if ok:
        assert r.status_code == 200
    else:
        assert (r.status_code, r.json()) == (422, {"detail": "album_not_shared_as_editor"})
        assert hub.get("/v1/me", headers=bearer(phone)).json()["immichKey"]["set"] is False


def set_key(hub, key=PERSONAL_KEY):
    hub.app.state.immich_transport = immich_server()
    assert hub.put("/v1/me/immich-key", json={"key": key}, headers=X).status_code == 200


def run_worker(settings, handler):
    with db.closing(db.connect(db_path(settings))) as c:
        c.execute("UPDATE photos SET next_attempt_at = NULL")
    asyncio.run(immich.upload_pending(settings, db_path(settings), transport=httpx.MockTransport(handler)))


def immich_photos(handler_log, assets=201, album=200, album_error=None):
    """A fake Immich for the worker: records (path, key) and answers uploads and album adds."""
    def handler(request: httpx.Request):
        handler_log.append((request.url.path, request.headers["x-api-key"]))
        if request.url.path == "/api/assets":
            return httpx.Response(assets, json={"id": f"asset-{len(handler_log)}", "status": "created"})
        if album_error:
            return httpx.Response(200, json=[{"success": False, "error": album_error}])
        return httpx.Response(album, json=[{"success": True}])
    return handler


@pytest.mark.parametrize("assets, album_error", [(401, None), (403, None), (201, "no_permission")])
def test_a_refused_personal_key_keeps_photos_waiting(hub, frame, web_settings, admin_session, monkeypatch, assets, album_error):
    alerts = []

    async def fake_alert(settings, title, message):
        alerts.append(f"{title}\n{message}")
    monkeypatch.setattr(immich, "alert", fake_alert)
    use_session(hub, admin_session)
    set_key(hub)
    photo = hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=X).json()["id"]
    seen = []
    for _ in range(3):
        run_worker(web_settings, immich_photos(seen, assets=assets, album_error=album_error))
    assert seen and all(key == PERSONAL_KEY for _, key in seen)  # never the household key
    row = rows(web_settings, "SELECT immich_status, last_error, attempts FROM photos")[0]
    assert row == {"immich_status": "pending", "last_error": "personal_key_rejected", "attempts": 3}
    assert hub.get("/v1/me").json()["immichKey"] == key_state(True, "rejected")
    # One alert in 12 hours, naming the person by id and never the key
    assert alerts == ["athena: a personal Immich key stopped working\nImmich refused person 1's own key."
                      " Their photos wait until they set a new key or remove it."]

    # A new key clears it, and the waiting photo goes straight away with it
    set_key(hub, "replacement-key-0123456789")
    assert hub.get("/v1/me").json()["immichKey"] == key_state(True)
    with db.closing(db.connect(db_path(web_settings))) as c:
        assert tuple(c.execute("SELECT next_attempt_at, attempts FROM photos").fetchone()) == (None, 0)
    seen.clear()
    asyncio.run(immich.upload_pending(web_settings, db_path(web_settings), transport=httpx.MockTransport(immich_photos(seen))))
    assert {key for _, key in seen} == {"replacement-key-0123456789"}
    assert rows(web_settings, "SELECT id, immich_status FROM photos") == [{"id": photo, "immich_status": "uploaded"}]


def test_removing_a_refused_key_sends_with_the_household_key(hub, frame, web_settings, admin_session, monkeypatch):
    monkeypatch.setattr(immich, "alert", lambda *a: asyncio.sleep(0))
    use_session(hub, admin_session)
    set_key(hub)
    hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=X)
    run_worker(web_settings, immich_photos([], assets=403))
    assert hub.delete("/v1/me/immich-key", headers=X).status_code == 204
    assert hub.get("/v1/me").json()["immichKey"] == key_state()
    seen = []
    asyncio.run(immich.upload_pending(web_settings, db_path(web_settings), transport=httpx.MockTransport(immich_photos(seen))))
    assert seen == [("/api/assets", "household-key"), ("/api/albums/album-1/assets", "household-key")]


def test_a_retry_adds_to_the_album_with_the_key_that_uploaded(hub, frame, web_settings, admin_session):
    use_session(hub, admin_session)
    set_key(hub)
    hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=X)
    seen = []
    run_worker(web_settings, immich_photos(seen, album=503))
    row = rows(web_settings, "SELECT immich_asset_id, immich_uploader FROM photos")[0]
    assert row["immich_asset_id"] == "asset-1" and row["immich_uploader"].startswith("person:1:")
    assert PERSONAL_KEY not in row["immich_uploader"]
    # Same key: only the album add is retried, with it
    seen.clear()
    run_worker(web_settings, immich_photos(seen, album=503))
    assert seen == [("/api/albums/album-1/assets", PERSONAL_KEY)]
    # Key removed: uploaded again as the household, then added with that key
    hub.delete("/v1/me/immich-key", headers=X)
    seen.clear()
    run_worker(web_settings, immich_photos(seen))
    assert seen == [("/api/assets", "household-key"), ("/api/albums/album-1/assets", "household-key")]
    row = rows(web_settings, "SELECT immich_status, immich_asset_id, immich_uploader FROM photos")[0]
    assert row == {"immich_status": "uploaded", "immich_asset_id": "asset-1", "immich_uploader": "household"}


def test_a_replaced_key_uploads_again(hub, frame, web_settings, admin_session):
    use_session(hub, admin_session)
    hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=X)
    seen = []
    run_worker(web_settings, immich_photos(seen, album=503))
    assert rows(web_settings, "SELECT immich_uploader FROM photos")[0]["immich_uploader"] == "household"
    set_key(hub)
    seen.clear()
    run_worker(web_settings, immich_photos(seen))
    assert seen == [("/api/assets", PERSONAL_KEY), ("/api/albums/album-1/assets", PERSONAL_KEY)]
    # Replaced (even by the same key): a new upload with it
    set_key(hub)
    with db.closing(db.connect(db_path(web_settings))) as c:
        c.execute("UPDATE photos SET immich_status = 'pending'")
    seen.clear()
    run_worker(web_settings, immich_photos(seen))
    assert seen[0] == ("/api/assets", PERSONAL_KEY)


def test_photos_from_before_uploaders_were_recorded_count_as_household(hub, frame, web_settings):
    phone = pair_phone(hub, frame, person="Sam")
    hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=bearer(phone))
    with db.closing(db.connect(db_path(web_settings))) as c:
        c.execute("UPDATE photos SET immich_asset_id = 'old-asset', immich_uploader = NULL")
    seen = []
    run_worker(web_settings, immich_photos(seen))
    assert seen == [("/api/albums/album-1/assets", "household-key")]


def test_aimor_originals_have_a_total_cap(web_settings, frame):
    with TestClient(create_app(replace(web_settings, admin_persons=frozenset(), max_aimor_bytes=len(A) + len(B) - 1))) as c:
        report(c, frame, ("a.jpg", A), ("b.png", B))
        assert send(c, frame, A).status_code == 201
        r = send(c, frame, B)
        assert (r.status_code, r.json()) == (507, {"detail": "aimor_full"})
        assert sorted(p.name for p in (Path(web_settings.data_dir) / "aimor").iterdir()) == sorted([f"{sha1(A)}.jpg", f"{sha1(A)}.thumb.jpg"])
        # Listed smaller than it is: caught once the bytes are in
        report(c, frame, ("b.png", B), ("c.jpg", C))
        c.put("/v1/frame/aimor", json={"items": [{"sha1": sha1(B), "name": "b.png", "bytes": 1},
                                                 {"sha1": sha1(C), "name": "c.jpg", "bytes": len(C)}]}, headers=bearer(frame))
        assert send(c, frame, B).status_code == 201  # A was dropped from the list, so there's room again
    assert Settings(data_dir=Path("/x")).max_aimor_bytes == 5 * 1024 ** 3


def test_added_aimor_photos_are_not_in_my_photos(hub, frame, web_settings, admin_session):
    report(hub, frame, ("a.jpg", A))
    send(hub, frame, A)
    use_session(hub, admin_session)
    hub.post(f"/v1/admin/aimor/{sha1(A)}/immich", headers=X)
    mine = hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=X).json()["id"]
    assert [p["id"] for p in hub.get("/v1/me/photos").json()["items"]] == [mine]
