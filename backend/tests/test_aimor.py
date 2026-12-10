"""AiMOR photos from the frame, adding them to Immich, and people's own Immich API keys."""
import asyncio
import hashlib
import io
import json
import logging
import shutil
import subprocess
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from PIL import Image

from athena_hub import auth, db, immich, notify
from athena_hub.app import create_app
from athena_hub.config import Settings
from conftest import bearer, jpeg_bytes, make_token, pair_phone, photos_in
# Fixtures from the dashboard tests; they pick up this module's web_settings
from test_web import LOCAL, X, admin_session, db_path, frame, hub, js_function, use_session  # noqa: F401

real_worker = immich.worker

SECRETS_KEY = Fernet.generate_key().decode()
PERSONAL_KEY = "personal-immich-key-0123456789abcdef"


@pytest.fixture
def web_settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path, public_url=LOCAL, min_free_bytes=0, inbox_hold_seconds=1.0, admin_persons=frozenset({1}),
                    immich_url="https://immich.test", immich_album_id="album-1", immich_upload_key="household-key",
                    secrets_key=SECRETS_KEY)


@pytest.fixture(autouse=True)
def no_background_worker(monkeypatch):
    """Tests run the worker's passes themselves; the hub's own would race them, on the real network."""
    async def idle(settings, path, stop):
        await stop.wait()
    monkeypatch.setattr(immich, "worker", idle)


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
                  (auth.new_client_id(), "frame", "frame", json.dumps([x for x in auth.SCOPES["frame"] if x not in ("aimor:write", "release:read")]),
                   auth.sha256(token), auth.iso(auth.now())))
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

# As Immich 3.4 answers: the owner is one of albumUsers
EDITOR = {"id": "album-1", "albumUsers": [{"user": {"id": "u-amber"}, "role": "owner"}, {"user": {"id": "u-viewer"}, "role": "viewer"},
                                          {"user": {"id": "u1"}, "role": "editor"}]}
# Older Immich: the owner is named outside albumUsers
OLD_ALBUM = {"id": "album-1", "ownerId": "u-amber", "owner": {"id": "u-amber"},
             "albumUsers": [{"user": {"id": "u-viewer"}, "role": "viewer"}]}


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
    assert row["immich_status"] == "pending" and row["attempts"] == 0 and row["last_error"] == "personal_key_unreadable"
    assert row["next_attempt_at"]
    assert PERSONAL_KEY not in caplog.text and SECRETS_KEY not in caplog.text


# ---- Review fixes: album roles, refused keys, which key uploaded, the AiMOR cap ----------

@pytest.mark.parametrize("album_body, user_id, ok", [
    (EDITOR, "u1", True), (EDITOR, "u-amber", True), (EDITOR, "u-viewer", False), (EDITOR, "u-stranger", False),
    (OLD_ALBUM, "u-amber", True), (OLD_ALBUM, "u-viewer", False), ({"id": "album-1"}, "u1", False),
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
def test_a_refused_personal_key_keeps_photos_waiting(hub, frame, web_settings, admin_session, assets, album_error):
    use_session(hub, admin_session)
    set_key(hub)
    photo = hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=X).json()["id"]
    seen = []
    for _ in range(3):
        run_worker(web_settings, immich_photos(seen, assets=assets, album_error=album_error))
    assert seen and all(key == PERSONAL_KEY for _, key in seen)  # never the household key
    row = rows(web_settings, "SELECT immich_status, last_error, attempts FROM photos")[0]
    assert row == {"immich_status": "pending", "last_error": "personal_key_rejected", "attempts": 0}
    assert hub.get("/v1/me").json()["immichKey"] == key_state(True, "rejected")
    # A new key clears it, and the waiting photo goes straight away with it
    set_key(hub, "replacement-key-0123456789")
    assert hub.get("/v1/me").json()["immichKey"] == key_state(True)
    with db.closing(db.connect(db_path(web_settings))) as c:
        assert tuple(c.execute("SELECT next_attempt_at, attempts FROM photos").fetchone()) == (None, 0)
    seen.clear()
    asyncio.run(immich.upload_pending(web_settings, db_path(web_settings), transport=httpx.MockTransport(immich_photos(seen))))
    assert {key for _, key in seen} == {"replacement-key-0123456789"}
    assert rows(web_settings, "SELECT id, immich_status FROM photos") == [{"id": photo, "immich_status": "uploaded"}]


def test_removing_a_refused_key_sends_with_the_household_key(hub, frame, web_settings, admin_session):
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
        # B listed as 1 byte while A is held: there seems to be room, until the bytes are in
        c.put("/v1/frame/aimor", json={"items": [{"sha1": sha1(A), "name": "a.jpg", "bytes": len(A)}]}, headers=bearer(frame))
        c.put("/v1/frame/aimor", json={"items": [{"sha1": sha1(A), "name": "a.jpg", "bytes": len(A)},
                                                 {"sha1": sha1(B), "name": "b.png", "bytes": 1}]}, headers=bearer(frame))
        r = send(c, frame, B)
        assert (r.status_code, r.json()) == (507, {"detail": "aimor_full"})
        assert sorted(p.name for p in (Path(web_settings.data_dir) / "aimor").iterdir()) == sorted([f"{sha1(A)}.jpg", f"{sha1(A)}.thumb.jpg"])
        assert not any((Path(web_settings.data_dir) / "tmp").iterdir())
        assert [r["original_path"] for r in rows(web_settings) if r["sha1"] == sha1(B)] == [None]
        # A goes from the frame, so there's room
        report(c, frame, ("b.png", B))
        assert send(c, frame, B).status_code == 201
    assert Settings(data_dir=Path("/x")).max_aimor_bytes == 5 * 1024 ** 3


def test_added_aimor_photos_are_not_in_my_photos(hub, frame, web_settings, admin_session):
    report(hub, frame, ("a.jpg", A))
    send(hub, frame, A)
    use_session(hub, admin_session)
    hub.post(f"/v1/admin/aimor/{sha1(A)}/immich", headers=X)
    mine = hub.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=X).json()["id"]
    assert [p["id"] for p in hub.get("/v1/me/photos").json()["items"]] == [mine]


# ---- Second review: refused keys never cost photos, or anyone else's turn ----------------

@pytest.fixture
def alerts(monkeypatch):
    sent = []

    async def fake_alert(settings, title, message):
        sent.append(f"{title}\n{message}")
        return True
    monkeypatch.setattr(immich, "alert", fake_alert)
    return sent


def execute(settings, sql, *args):
    with db.closing(db.connect(db_path(settings))) as c:
        c.execute(sql, args)


def photo(c, headers, size=(80, 60)):
    r = c.post("/v1/photos", content=jpeg_bytes(size), headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def by_key(personal=None, log=None):
    """A fake Immich for the worker that answers the personal key with `personal` (path -> response, or None)."""
    log = [] if log is None else log
    fine = immich_photos(log)

    def handler(request):
        if request.headers["x-api-key"] == PERSONAL_KEY and personal and (r := personal(request.url.path)) is not None:
            log.append((request.url.path, PERSONAL_KEY))
            return r
        return fine(request)
    return handler


@pytest.mark.parametrize("cause", ["rejected", "unreadable"])
def test_key_trouble_never_counts_towards_giving_up(hub, web_settings, admin_session, cause):
    use_session(hub, admin_session)
    set_key(hub)
    photo(hub, X)
    s = replace(web_settings, secrets_key=Fernet.generate_key().decode()) if cause == "unreadable" else web_settings
    for _ in range(immich.MAX_ATTEMPTS + 2):
        execute(web_settings, "UPDATE people SET immich_key_status = NULL")
        run_worker(s, immich_photos([], assets=403))
    row = rows(web_settings, "SELECT * FROM photos")[0]
    assert (row["immich_status"], row["attempts"], row["last_error"]) == ("pending", 0, f"personal_key_{cause}")
    execute(web_settings, "UPDATE people SET immich_key_status = NULL")
    run_worker(web_settings, immich_photos([], assets=503))
    row = rows(web_settings, "SELECT * FROM photos")[0]
    assert (row["immich_status"], row["attempts"], row["last_error"]) == ("pending", 1, "503")
    # Real errors still add up
    execute(web_settings, "UPDATE photos SET attempts = ?", immich.MAX_ATTEMPTS - 1)
    run_worker(web_settings, immich_photos([], assets=503))
    assert rows(web_settings, "SELECT immich_status FROM photos")[0]["immich_status"] == "failed"


@pytest.mark.parametrize("change", ["save", "remove"])
def test_changing_the_key_recovers_photos_it_failed(hub, frame, web_settings, admin_session, change):
    sam = pair_phone(hub, frame, person="Sam")
    use_session(hub, admin_session)
    set_key(hub)
    ids = {error: photo(hub, X) for error in ["403", "personal_key_unreadable", "415", "gone"]}
    theirs = photo(hub, bearer(sam))
    execute(web_settings, "UPDATE photos SET immich_status = 'failed', attempts = 20, last_error = '403'")
    for error in ("personal_key_unreadable", "415"):
        execute(web_settings, "UPDATE photos SET last_error = ? WHERE id = ?", error, ids[error])
    execute(web_settings, "UPDATE photos SET original_path = NULL WHERE id = ?", ids["gone"])
    if change == "save":
        set_key(hub)
    else:
        hub.delete("/v1/me/immich-key", headers=X)
    got = {r["id"]: (r["immich_status"], r["attempts"]) for r in rows(web_settings, "SELECT * FROM photos")}
    assert got == {ids["403"]: ("pending", 0), ids["personal_key_unreadable"]: ("pending", 0),
                   ids["415"]: ("failed", 20), ids["gone"]: ("failed", 20), theirs: ("failed", 20)}


def test_a_400_from_the_album_means_lost_access(hub, web_settings, admin_session):
    use_session(hub, admin_session)
    set_key(hub)
    photo(hub, X)
    run_worker(web_settings, immich_photos([], album=400))
    row = rows(web_settings, "SELECT * FROM photos")[0]
    assert (row["immich_status"], row["last_error"], row["attempts"]) == ("pending", "personal_key_rejected", 0)
    assert hub.get("/v1/me").json()["immichKey"]["status"] == "rejected"


def test_a_400_from_the_upload_is_the_photos_fault(hub, web_settings, admin_session):
    use_session(hub, admin_session)
    set_key(hub)
    photo(hub, X)
    run_worker(web_settings, immich_photos([], assets=400))
    row = rows(web_settings, "SELECT * FROM photos")[0]
    assert (row["immich_status"], row["last_error"]) == ("failed", "400")
    assert hub.get("/v1/me").json()["immichKey"]["status"] == "ok"


def test_a_400_from_the_album_with_the_household_key_is_permanent(hub, frame, web_settings):
    photo(hub, bearer(pair_phone(hub, frame, person="Sam")))
    run_worker(web_settings, immich_photos([], album=400))
    row = rows(web_settings, "SELECT * FROM photos")[0]
    assert (row["immich_status"], row["last_error"]) == ("failed", "400")


@pytest.mark.parametrize("answer, mine_after, tries", [(403, "pending", 1), (415, "failed", 3)])
def test_one_persons_key_does_not_hold_up_the_others(hub, frame, web_settings, admin_session, answer, mine_after, tries):
    sam = pair_phone(hub, frame, person="Sam")
    use_session(hub, admin_session)
    set_key(hub)
    mine = [photo(hub, X) for _ in range(3)]
    theirs = photo(hub, bearer(sam))
    seen = []
    run_worker(web_settings, by_key(lambda path: httpx.Response(answer), seen))  # one pass
    assert seen == [("/api/assets", PERSONAL_KEY)] * tries + [("/api/assets", "household-key"), ("/api/albums/album-1/assets", "household-key")]
    status = {r["id"]: r["immich_status"] for r in rows(web_settings, "SELECT * FROM photos")}
    assert status == {**{i: mine_after for i in mine}, theirs: "uploaded"}


def test_an_unreadable_key_does_not_hold_up_the_others(hub, frame, web_settings, admin_session):
    sam = pair_phone(hub, frame, person="Sam")
    use_session(hub, admin_session)
    set_key(hub)
    photo(hub, X)
    theirs = photo(hub, bearer(sam))
    run_worker(replace(web_settings, secrets_key=""), immich_photos([]))
    assert [r["id"] for r in rows(web_settings, "SELECT id FROM photos WHERE immich_status = 'uploaded'")] == [theirs]


@pytest.mark.parametrize("failure", [503, None])
@pytest.mark.parametrize("personal", [True, False])
def test_immich_being_down_still_ends_the_pass(hub, frame, web_settings, admin_session, failure, personal):
    sam = pair_phone(hub, frame, person="Sam")
    use_session(hub, admin_session)
    if personal:
        set_key(hub)
    photo(hub, X)
    photo(hub, bearer(sam))
    seen = []

    def down(request):
        seen.append(request.url.path)
        if failure is None:
            raise httpx.ConnectError("down")
        return httpx.Response(failure)
    run_worker(web_settings, down)
    assert seen == ["/api/assets"]


def rejected_hours_ago(settings, hours):
    execute(settings, "UPDATE people SET immich_key_checked_at = ? WHERE id = 1", auth.iso(auth.now() - timedelta(hours=hours)))


def test_a_refused_key_is_checked_again_after_six_hours(hub, web_settings, admin_session):
    use_session(hub, admin_session)
    set_key(hub)
    ids = [photo(hub, X) for _ in range(2)]
    run_worker(web_settings, immich_photos([], assets=401))
    seen = []
    rejected_hours_ago(web_settings, 5)
    run_worker(web_settings, immich_photos(seen))
    assert seen == []

    def check(status):
        return lambda path: {"/api/users/me": httpx.Response(status, json={"id": "u1"}),
                             "/api/albums/album-1": httpx.Response(200, json=EDITOR)}.get(path)
    # Still refused: not asked again for another six hours
    rejected_hours_ago(web_settings, 7)
    run_worker(web_settings, by_key(check(401), seen))
    run_worker(web_settings, by_key(check(401), seen))
    assert seen == [("/api/users/me", PERSONAL_KEY)]
    assert hub.get("/v1/me").json()["immichKey"]["status"] == "rejected"
    # It works again: the photos go in the same pass, with nothing done by the person
    rejected_hours_ago(web_settings, 7)
    asyncio.run(immich.upload_pending(web_settings, db_path(web_settings), transport=httpx.MockTransport(by_key(check(200), seen))))
    assert hub.get("/v1/me").json()["immichKey"]["status"] == "ok"
    assert rows(web_settings, "SELECT id FROM photos WHERE immich_status = 'uploaded' ORDER BY seq") == [{"id": i} for i in ids]


def test_one_bad_photo_does_not_block_its_sender_after_a_recheck(hub, web_settings, admin_session):
    """Say a proxy answers 403 to just one photo: after the recheck the others go first."""
    use_session(hub, admin_session)
    set_key(hub)
    bad, good = photo(hub, X), photo(hub, X)
    run_worker(web_settings, immich_photos([], assets=403))
    rejected_hours_ago(web_settings, 7)
    log = []
    fine = immich_photos(log)

    def handler(request):
        if request.url.path == "/api/users/me":
            return httpx.Response(200, json={"id": "u1"})
        if request.url.path == "/api/albums/album-1":
            return httpx.Response(200, json=EDITOR)
        if request.url.path == "/api/assets" and bad.encode() in request.content:
            return httpx.Response(403)
        return fine(request)
    run_worker(web_settings, handler)
    assert {r["id"]: r["immich_status"] for r in rows(web_settings, "SELECT * FROM photos")} == {bad: "pending", good: "uploaded"}


@pytest.mark.parametrize("cause", ["rejected", "unreadable"])
def test_photos_waiting_on_a_key_raise_no_generic_alarm(hub, frame, web_settings, admin_session, alerts, cause):
    use_session(hub, admin_session)
    set_key(hub)
    for _ in range(2):
        photo(hub, X)
    run_worker(web_settings if cause == "rejected" else replace(web_settings, secrets_key=""), immich_photos([], assets=403))
    alerts.clear()
    hours_ago = auth.iso(auth.now() - timedelta(hours=3))
    execute(web_settings, "UPDATE photos SET received_at = ?", hours_ago)
    assert asyncio.run(immich.maybe_alert(web_settings, db_path(web_settings), None)) is None and alerts == []
    health = hub.get("/healthz").json()
    assert health["oldestPendingMinutes"] == 0 and health["pendingImmich"] == 2
    # Anyone else's stuck photo still does
    photo(hub, bearer(pair_phone(hub, frame, person="Sam")))
    execute(web_settings, "UPDATE photos SET received_at = ?", hours_ago)
    assert asyncio.run(immich.maybe_alert(web_settings, db_path(web_settings), None)) is not None and len(alerts) == 1
    assert hub.get("/healthz").json()["oldestPendingMinutes"] >= 179


# ---- Third review: key problems are never silent, and one bad photo gives way -------------

@pytest.fixture
def clock(monkeypatch):
    """The worker's clock, moved on by hand."""
    ahead = [timedelta()]
    monkeypatch.setattr(immich, "now", lambda: auth.now() + ahead[0])

    def move(**by):
        ahead[0] += timedelta(**by)
    return move


def key_alert(settings, last):
    return asyncio.run(immich.maybe_key_alert(settings, db_path(settings), last))


@pytest.mark.parametrize("cause", ["rejected", "unreadable"])
def test_a_key_problem_alerts_every_12_hours_while_it_lasts(hub, web_settings, admin_session, alerts, clock, cause):
    use_session(hub, admin_session)
    set_key(hub)
    photo(hub, X)
    assert key_alert(web_settings, None) is None and alerts == []
    run_worker(web_settings if cause == "rejected" else replace(web_settings, secrets_key=""), immich_photos([], assets=403))
    last = key_alert(web_settings, None)
    clock(hours=11, minutes=59)
    last = key_alert(web_settings, last)
    assert alerts == ["athena: photos waiting on a personal Immich key\nSomeone's own Immich key stopped working."
                      " Their photos wait until they set a new key or remove it."]
    for n in (2, 3):
        clock(hours=12, minutes=1)
        last = key_alert(web_settings, last)
        assert len(alerts) == n
    hub.delete("/v1/me/immich-key", headers=X)
    clock(hours=13)
    assert key_alert(web_settings, last) == last and len(alerts) == 3


def test_a_key_alert_that_was_not_sent_is_tried_again_soon(hub, web_settings, admin_session, monkeypatch, clock):
    use_session(hub, admin_session)
    set_key(hub)
    photo(hub, X)
    run_worker(web_settings, immich_photos([], assets=403))
    s = replace(web_settings, signal_url="https://signal.test", signal_token="t", signal_to="+1")
    tries, answer = [], [500]

    def signal(request):
        tries.append(request)
        return httpx.Response(answer[0])
    monkeypatch.setattr(immich, "alert",
                        lambda *a: notify.alert(*a, transport=httpx.MockTransport(signal), delays=()))
    last = key_alert(s, None)
    assert key_alert(s, last) == last and len(tries) == 1  # not on every pass
    answer[0] = 201
    clock(minutes=16)
    last = key_alert(s, last)
    clock(hours=11)
    assert key_alert(s, last) == last and len(tries) == 2


def test_alert_says_whether_it_was_sent(web_settings):
    s = replace(web_settings, signal_url="https://signal.test", signal_token="t", signal_to="+1")

    def down(request):
        raise httpx.ConnectError("down")

    def send_alert(handler, settings=s):
        return asyncio.run(notify.alert(settings, "T", "M", transport=httpx.MockTransport(handler), delays=(0,)))
    assert send_alert(lambda r: httpx.Response(201)) is True
    for handler in (lambda r: httpx.Response(401), lambda r: httpx.Response(500), down):
        assert send_alert(handler) is False
    assert send_alert(lambda r: httpx.Response(201), web_settings) is False


def test_the_worker_raises_key_alerts(hub, web_settings, admin_session, monkeypatch):
    use_session(hub, admin_session)
    set_key(hub)
    photo(hub, X)
    run_worker(web_settings, immich_photos([], assets=403))
    stopped = asyncio.Event()

    async def fake_alert(settings, title, message):
        stopped.set()
        return True

    async def no_uploads(*args, **kw):
        pass
    monkeypatch.setattr(immich, "alert", fake_alert)
    monkeypatch.setattr(immich, "upload_pending", no_uploads)

    async def go():
        await asyncio.wait_for(real_worker(web_settings, db_path(web_settings), stopped), timeout=3)
    asyncio.run(go())
    assert stopped.is_set()


@pytest.mark.parametrize("secrets_key", ["", Fernet.generate_key().decode()])
def test_an_unreadable_key_shows_and_can_be_removed(hub, web_settings, admin_session, secrets_key):
    use_session(hub, admin_session)
    set_key(hub)
    with TestClient(create_app(replace(web_settings, secrets_key=secrets_key)), base_url=str(hub.base_url)) as c:
        use_session(c, admin_session)
        assert c.get("/v1/me").json()["immichKey"] == key_state(True, "unreadable", available=bool(secrets_key))
        assert c.delete("/v1/me/immich-key", headers=X).status_code == 204
        assert c.get("/v1/me").json()["immichKey"] == key_state(available=bool(secrets_key))


def test_dashboard_immich_key_view():
    if shutil.which("node") is None:
        pytest.skip("node not installed")
    keys = [None, key_state(available=False), key_state(), key_state(True), key_state(True, "rejected"), key_state(True, "unreadable"),
            key_state(True, "unreadable", available=False)]
    script = js_function("dashboard.js", "immichKeyView") + f"""
console.log(JSON.stringify({json.dumps(keys)}.map((k) => {{ const v = immichKeyView(k); return [v.show, v.canSet, v.canRemove, v.problem]; }})));"""
    r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert r.returncode == 0, r.stderr
    f, t = False, True
    assert json.loads(r.stdout) == [[f, f, f, f], [f, f, f, f], [t, t, f, f], [t, t, t, f], [t, t, t, t], [t, t, t, t], [t, f, t, t]]


def test_failed_originals_are_kept_7_days_from_failing(hub, frame, web_settings, clock):
    photo(hub, bearer(pair_phone(hub, frame, person="Sam")))
    execute(web_settings, "UPDATE photos SET received_at = ?", auth.iso(auth.now() - timedelta(days=30)))
    run_worker(web_settings, immich_photos([], assets=400))
    original = Path(rows(web_settings, "SELECT original_path FROM photos")[0]["original_path"])
    clock(days=6)
    immich.cleanup(web_settings, db_path(web_settings))
    assert original.exists()
    clock(days=2)
    immich.cleanup(web_settings, db_path(web_settings))
    assert not original.exists()


def test_photos_that_failed_before_failed_at_go_by_when_they_came(hub, frame, web_settings):
    photo(hub, bearer(pair_phone(hub, frame, person="Sam")))
    execute(web_settings, "UPDATE photos SET immich_status = 'failed', received_at = ?", auth.iso(auth.now() - timedelta(days=8)))
    immich.cleanup(web_settings, db_path(web_settings))
    assert rows(web_settings, "SELECT original_path FROM photos")[0]["original_path"] is None


def test_a_passed_recheck_resets_attempts(hub, web_settings, admin_session):
    use_session(hub, admin_session)
    set_key(hub)
    photo(hub, X)
    run_worker(web_settings, immich_photos([], assets=403))
    execute(web_settings, "UPDATE photos SET attempts = ?", immich.MAX_ATTEMPTS - 1)
    rejected_hours_ago(web_settings, 7)

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"id": "u1"} if request.url.path == "/api/users/me" else EDITOR)
        return httpx.Response(503)
    run_worker(web_settings, handler)
    assert rows(web_settings, "SELECT immich_status, attempts FROM photos") == [{"immich_status": "pending", "attempts": 1}]


def recheck_round(settings, clock, refuses):
    """Six hours on: the recheck passes, then uploads go through unless `refuses(request)`."""
    clock(hours=7)

    def handler(request):
        if request.url.path == "/api/users/me":
            return httpx.Response(200, json={"id": "u1"})
        if request.url.path == "/api/albums/album-1":
            return httpx.Response(200, json=EDITOR)
        if request.url.path == "/api/assets" and refuses(request):
            return httpx.Response(403)
        if request.url.path == "/api/assets":
            return httpx.Response(201, json={"id": "asset"})
        return httpx.Response(200, json=[{"success": True}])
    run_worker(settings, handler)


def test_a_photo_refused_three_times_by_a_working_key_fails_alone(hub, web_settings, admin_session, clock):
    use_session(hub, admin_session)
    set_key(hub)
    bad = photo(hub, X)
    run_worker(web_settings, immich_photos([], assets=403))
    for refusals in (2, 3):
        assert hub.get("/v1/me").json()["immichKey"]["status"] == "rejected"
        assert rows(web_settings, f"SELECT immich_status FROM photos WHERE id = '{bad}'") == [{"immich_status": "pending"}]
        good = photo(hub, X)
        recheck_round(web_settings, clock, lambda r: bad.encode() in r.content)
        row = rows(web_settings, f"SELECT * FROM photos WHERE id = '{bad}'")[0]
        assert row["key_refusals"] == refusals
        assert rows(web_settings, f"SELECT immich_status FROM photos WHERE id = '{good}'") == [{"immich_status": "uploaded"}]
    assert row["immich_status"] == "failed" and row["failed_at"] and Path(row["original_path"]).exists()
    assert hub.get("/v1/me").json()["immichKey"] == key_state(True)
    # A new key gives it a fresh start
    set_key(hub)
    row = rows(web_settings, f"SELECT * FROM photos WHERE id = '{bad}'")[0]
    assert (row["immich_status"], row["key_refusals"], row["key_refused_at"], row["failed_at"]) == ("pending", 0, None, None)


def test_a_key_that_passes_the_check_but_cannot_upload_costs_no_photos(hub, web_settings, admin_session, clock):
    use_session(hub, admin_session)
    set_key(hub)
    for _ in range(2):
        photo(hub, X)
    run_worker(web_settings, immich_photos([], assets=403))
    for _ in range(12):
        recheck_round(web_settings, clock, lambda r: True)
    assert {r["immich_status"] for r in rows(web_settings, "SELECT * FROM photos")} == {"pending"}
    assert hub.get("/v1/me").json()["immichKey"]["status"] == "rejected"


# ---- Final review: full accounts, unpairing, retrying AiMOR photos ------------------------

def quota_error(message="Quota has been exceeded!"):
    return httpx.Response(400, json={"message": message, "error": "Bad Request", "statusCode": 400})


def test_a_full_personal_account_keeps_photos_waiting(hub, web_settings, admin_session, alerts, clock):
    use_session(hub, admin_session)
    set_key(hub)
    big = photo(hub, X)
    tried = []

    def handler(request):
        if request.url.path == "/api/users/me":
            return httpx.Response(200, json={"id": "u1"})
        if request.url.path == "/api/albums/album-1":
            return httpx.Response(200, json=EDITOR)
        if request.url.path == "/api/assets":
            if big.encode() in request.content:
                tried.append(request.headers["x-api-key"])
                return quota_error()
            return httpx.Response(201, json={"id": "asset"})
        return httpx.Response(200, json=[{"success": True}])
    # Small photos keep fitting in between, which would count against one the key was refused for
    for n in range(1, immich.MAX_KEY_REFUSALS + 3):
        run_worker(web_settings, handler)
        run_worker(web_settings, handler)  # not again until the next recheck, though check_key passes
        assert tried == [PERSONAL_KEY] * n
        row = rows(web_settings, f"SELECT * FROM photos WHERE id = '{big}'")[0]
        assert (row["immich_status"], row["attempts"], row["key_refusals"]) == ("pending", 0, 0)
        assert hub.get("/v1/me").json()["immichKey"]["status"] == "rejected"
        clock(hours=7)
        photo(hub, X)
    key_alert(web_settings, None)
    assert len(alerts) == 1


@pytest.mark.parametrize("change", ["save", "remove"])
def test_other_400s_fail_the_photo_until_the_key_changes(hub, web_settings, admin_session, change):
    use_session(hub, admin_session)
    set_key(hub)
    photo(hub, X)
    run_worker(web_settings, lambda r: quota_error("Invalid file"))
    assert rows(web_settings, "SELECT immich_status FROM photos") == [{"immich_status": "failed"}]
    assert hub.get("/v1/me").json()["immichKey"]["status"] == "ok"
    if change == "save":
        set_key(hub)
    else:
        hub.delete("/v1/me/immich-key", headers=X)
    assert rows(web_settings, "SELECT immich_status, attempts, failed_at FROM photos") == [
        {"immich_status": "pending", "attempts": 0, "failed_at": None}]


def test_a_full_household_account_fails_photos_as_before(hub, web_settings, admin_session):
    use_session(hub, admin_session)
    photo(hub, X)
    run_worker(web_settings, lambda r: quota_error())
    assert rows(web_settings, "SELECT immich_status, last_error FROM photos") == [{"immich_status": "failed", "last_error": "400"}]
    set_key(hub)  # nothing to do with their key, so it isn't revived
    assert rows(web_settings, "SELECT immich_status FROM photos") == [{"immich_status": "failed"}]


@pytest.mark.parametrize("how", ["unpair", "admin", "direct"])
def test_revoking_the_last_device_lets_go_of_the_key(hub, frame, web_settings, admin_session, how):
    sam = pair_phone(hub, frame, person="Sam")
    me = hub.get("/v1/me", headers=bearer(sam)).json()
    person = me["person"]["id"]
    with db.closing(db.connect(db_path(web_settings))) as c, db.transaction(c):
        other, _ = auth.create_client(c, "phone", "Sam's tablet", person)
    hub.app.state.immich_transport = immich_server()
    assert hub.put("/v1/me/immich-key", json={"key": PERSONAL_KEY}, headers=bearer(sam)).status_code == 200
    for _ in range(2):
        photo(hub, bearer(sam))
    run_worker(web_settings, immich_photos([], assets=403))

    def has_key():
        return rows(web_settings, f"SELECT immich_key_enc FROM people WHERE id = {person}")[0]["immich_key_enc"] is not None
    # Another of their devices goes: they can still manage the key
    with db.closing(db.connect(db_path(web_settings))) as c, db.transaction(c):
        auth.revoke_client(c, other, None, "test")
    assert has_key()
    if how == "unpair":
        assert hub.delete("/v1/me", headers=bearer(sam)).status_code == 204
    elif how == "admin":
        use_session(hub, admin_session)
        assert hub.post(f"/v1/admin/clients/{me['clientId']}/revoke", headers=X).status_code == 204
    else:
        with db.closing(db.connect(db_path(web_settings))) as c, db.transaction(c):
            auth.revoke_client(c, me["clientId"], None, "test")
    assert not has_key()
    assert rows(web_settings, f"SELECT immich_key_status FROM people WHERE id = {person}") == [{"immich_key_status": None}]
    seen = []
    asyncio.run(immich.upload_pending(web_settings, db_path(web_settings), transport=httpx.MockTransport(immich_photos(seen))))
    assert {key for _, key in seen} == {"household-key"}
    assert [r["immich_status"] for r in rows(web_settings, "SELECT * FROM photos")] == ["uploaded"] * 2


@pytest.mark.parametrize("cleaned_up", [True, False])
def test_a_failed_aimor_photo_can_be_tried_again(hub, frame, web_settings, admin_session, clock, cleaned_up):
    report(hub, frame, ("a.jpg", A))
    send(hub, frame, A)
    use_session(hub, admin_session)
    url = f"/v1/admin/aimor/{sha1(A)}/immich"
    added = hub.post(url, headers=X).json()
    run_worker(web_settings, immich_photos([], assets=400))
    assert hub.get("/v1/admin/aimor").json()["items"][0]["immich"] == "failed"
    if cleaned_up:
        clock(days=8)
        immich.cleanup(web_settings, db_path(web_settings))
        assert rows(web_settings, "SELECT original_path FROM photos") == [{"original_path": None}]
    r = hub.post(url, headers=X)
    assert (r.status_code, r.json()) == (200, {"photoId": added["photoId"], "immich": "pending"})
    row = rows(web_settings, "SELECT * FROM photos")[0]
    assert Path(row["original_path"]).read_bytes() == A and (row["attempts"], row["failed_at"], row["last_error"]) == (0, None, None)
    assert hub.post(url, headers=X).json() == r.json()
    run_worker(web_settings, immich_photos([]))
    assert hub.get("/v1/admin/aimor").json()["items"][0]["immich"] == "uploaded"
    assert hub.post(url, headers=X).json()["immich"] == "uploaded"
    assert len(rows(web_settings, "SELECT * FROM audit WHERE action = 'aimor_immich_retry'")) == 1


def test_a_failed_aimor_photo_with_no_copy_left_is_404(hub, frame, web_settings, admin_session):
    report(hub, frame, ("a.jpg", A))
    send(hub, frame, A)
    use_session(hub, admin_session)
    hub.post(f"/v1/admin/aimor/{sha1(A)}/immich", headers=X)
    Path(rows(web_settings, "SELECT original_path FROM photos")[0]["original_path"]).unlink()
    execute(web_settings, "UPDATE photos SET immich_status = 'failed', original_path = NULL")
    report(hub, frame)  # gone from the frame too
    assert hub.post(f"/v1/admin/aimor/{sha1(A)}/immich", headers=X).status_code == 404
    assert rows(web_settings, "SELECT immich_status FROM photos") == [{"immich_status": "failed"}]


def test_dashboard_retry_button_and_unpair_warning():
    if shutil.which("node") is None:
        pytest.skip("node not installed")
    script = js_function("dashboard.js", "aimorAction") + js_function("dashboard.js", "unpairWarning") + """
console.log(JSON.stringify([[null, "pending", "uploaded", "failed"].map(aimorAction),
                            [undefined, { set: false }, { set: true }].map((k) => unpairWarning(k).includes("go to the household's instead"))]));"""
    r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == [["Add to Immich", None, None, "Try again"], [False, False, True]]


def test_dashboard_hides_the_key_intro_in_remove_only_mode():
    static = Path(immich.__file__).parent / "static"
    assert '<p class="muted" id="immich-intro">Add your own' in (static / "dashboard.html").read_text()
    assert '$("immich-intro").classList.toggle("hidden", !v.canSet);' in js_function("dashboard.js", "showImmichKey")


def test_a_device_revoked_while_its_key_is_checked_leaves_no_key(hub, web_settings, admin_session):
    use_session(hub, admin_session)
    answer = immich_server().handler

    def revoked_meanwhile(request):
        with db.closing(db.connect(db_path(web_settings))) as c, db.transaction(c):
            for client in c.execute("SELECT id FROM clients WHERE person_id = 1 AND revoked_at IS NULL").fetchall():
                auth.revoke_client(c, client["id"], client["id"], "admin_revoke")
        return answer(request)

    hub.app.state.immich_transport = httpx.MockTransport(revoked_meanwhile)
    assert hub.put("/v1/me/immich-key", json={"key": PERSONAL_KEY}, headers=X).status_code == 401
    assert rows(web_settings, "SELECT immich_key_enc FROM people WHERE id = 1") == [{"immich_key_enc": None}]


def test_migration_adds_the_frame_scope_and_keeps_the_rest(tmp_path, monkeypatch):
    path, migrations = tmp_path / "hub.db", db.MIGRATIONS
    before = next(i for i, sql in enumerate(migrations) if "CREATE TABLE aimor_photos" in sql)
    monkeypatch.setattr(db, "MIGRATIONS", migrations[:before])
    db.migrate(path)
    scopes = {"frame": ["inbox:read", "settings:read"], "frame-extra": ["inbox:read", "release:read"],
              "frame-has-it": ["aimor:write", "inbox:read"], "phone": ["me"]}
    with db.closing(db.connect(path)) as c:
        for name, value in scopes.items():
            c.execute("INSERT INTO clients (id, kind, name, scopes, token_sha256, created_at) VALUES (?,?,?,?,?,'2026-12-07')",
                      (name, name.split("-")[0], name, json.dumps(value), name))
    # Up to and including the AiMOR migration only: later ones (the frame release scope) are tested on their own
    monkeypatch.setattr(db, "MIGRATIONS", migrations[:before + 1])
    db.migrate(path)
    with db.closing(db.connect(path)) as c:
        after = {r["id"]: json.loads(r["scopes"]) for r in c.execute("SELECT id, scopes FROM clients")}
    assert after == {"frame": ["inbox:read", "settings:read", "aimor:write"], "frame-extra": ["inbox:read", "release:read", "aimor:write"],
                     "frame-has-it": ["aimor:write", "inbox:read"], "phone": ["me"]}


def test_admins_hear_about_new_aimor_photos_but_not_the_first_report(hub, frame, web_settings, monkeypatch):
    sent = []

    async def fake_alert(settings, title, message):
        sent.append((title, message))
        return True

    monkeypatch.setattr("athena_hub.app.alert", fake_alert)
    a, b, c = (jpeg_bytes((40 + i, 30)) for i in range(3))
    report(hub, frame, ("a.jpg", a), ("b.jpg", b))
    assert sent == []
    report(hub, frame, ("a.jpg", a), ("b.jpg", b))
    assert sent == []
    report(hub, frame, ("a.jpg", a), ("b.jpg", b), ("c.jpg", c))
    assert len(sent) == 1 and sent[0][0] == "athena: new photos in AiMOR"
    assert sent[0][1].startswith("1 new photo in the frame's AiMOR app.") and "/dashboard" in sent[0][1]
    # The file name stays out of the message; nothing new, nothing sent
    assert "c.jpg" not in sent[0][1]
    # Photos leaving and coming back (an emptied folder, a second frame, a flapping file) aren't news
    report(hub, frame, ("b.jpg", b))
    report(hub, frame)
    report(hub, frame, ("a.jpg", a), ("c.jpg", c))
    report(hub, make_token(web_settings, "frame", "second frame"), ("b.jpg", b))
    assert len(sent) == 1
    d, e = jpeg_bytes((60, 30)), jpeg_bytes((61, 30))
    report(hub, frame, ("a.jpg", a), ("d.jpg", d), ("e.jpg", e))
    assert len(sent) == 2 and sent[1][1].startswith("2 new photos")


def test_the_live_hubs_known_photos_are_not_news(tmp_path, monkeypatch):
    path, migrations = tmp_path / "hub.db", db.MIGRATIONS
    before = next(i for i, sql in enumerate(migrations) if "CREATE TABLE aimor_seen" in sql)
    monkeypatch.setattr(db, "MIGRATIONS", migrations[:before])
    db.migrate(path)
    with db.closing(db.connect(path)) as c:
        c.execute("INSERT INTO aimor_photos (sha1, name, bytes, reported_at) VALUES ('aa', 'a.jpg', 1, '2026-12-07')")
    monkeypatch.setattr(db, "MIGRATIONS", migrations)
    db.migrate(path)
    with db.closing(db.connect(path)) as c:
        assert [tuple(r) for r in c.execute("SELECT sha1, first_seen FROM aimor_seen")] == [("aa", "2026-12-07")]
