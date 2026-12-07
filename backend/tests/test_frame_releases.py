import hashlib
import json
from pathlib import Path

from fastapi.testclient import TestClient

from athena_hub import auth, db
from athena_hub.app import create_app
from athena_hub.config import Settings
from conftest import bearer, make_token, pair_phone

APK = "application/vnd.android.package-archive"


def key_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def upload(client, token, data: bytes):
    return client.put(f"/v1/updates/assets/{key_of(data)}", content=data, headers=bearer(token) | {"Content-Type": APK})


def release(client, token, version_code: int, key: str, version_name="0.4.0-ci.1"):
    return client.post("/v1/frame/releases", json={"versionCode": version_code, "versionName": version_name, "key": key},
                       headers=bearer(token))


def newest(client, token):
    return client.get("/v1/frame/release", headers=bearer(token))


def test_release_flow(client, settings, frame_token):
    ci = make_token(settings, "publisher", "ci")
    assert newest(client, frame_token).status_code == 204

    first, second = b"PK first apk", b"PK second apk, a little bigger"
    assert upload(client, ci, first).status_code == 201
    r = release(client, ci, 101, key_of(first))
    assert r.status_code == 201
    assert r.json() == {"versionCode": 101, "versionName": "0.4.0-ci.1", "sha256": key_of(first), "size": len(first),
                        "url": f"/v1/updates/assets/{key_of(first)}"}

    got = newest(client, frame_token)
    assert got.status_code == 200 and got.json() == r.json()
    assert got.headers["cache-control"] == "no-store"
    apk = client.get(got.json()["url"])
    assert apk.status_code == 200 and apk.content == first and apk.headers["content-type"] == APK

    # The highest versionCode wins
    upload(client, ci, second)
    assert release(client, ci, 105, key_of(second), "0.4.0-ci.5").status_code == 201
    body = newest(client, frame_token).json()
    assert body["versionCode"] == 105 and body["versionName"] == "0.4.0-ci.5"
    assert body["sha256"] == key_of(second) and body["size"] == len(second)

    with db.closing(db.connect(Path(settings.data_dir) / "hub.db")) as c:
        assert [r[0] for r in c.execute("SELECT target FROM audit WHERE action = 'frame_release' ORDER BY id")] == ["101", "105"]


def test_version_must_go_up(client, settings, frame_token):
    ci = make_token(settings, "publisher", "ci")
    data = b"PK apk"
    upload(client, ci, data)
    assert release(client, ci, 110, key_of(data)).status_code == 201
    for code in (110, 109):
        r = release(client, ci, code, key_of(data))
        assert r.status_code == 409 and r.json() == {"detail": "not_newer"}
    assert newest(client, frame_token).json()["versionCode"] == 110
    # The hub only orders numbers; it doesn't read the APK (CI always posts the versionCode Gradle built into it)
    assert release(client, ci, 111, key_of(data)).status_code == 201


def test_release_is_checked(client, settings, frame_token):
    ci = make_token(settings, "publisher", "ci")
    data = b"PK apk"
    upload(client, ci, data)

    def detail(*args, **kw):
        r = release(client, ci, *args, **kw)
        return r.status_code, r.json()["detail"]

    assert detail(101, key_of(b"never uploaded")) == (400, "unknown_asset")
    assert detail(101, key_of(data).upper()) == (400, "bad_key")
    assert detail(101, "abc") == (400, "bad_key")
    assert detail(101, "../" + key_of(data)) == (400, "bad_key")
    assert detail(0, key_of(data)) == (422, "invalid_request")
    assert detail(-3, key_of(data)) == (422, "invalid_request")
    assert detail(2_100_000_001, key_of(data)) == (422, "invalid_request")
    assert detail(101, key_of(data), version_name="") == (422, "invalid_request")
    assert detail(101, key_of(data), version_name="x" * 41) == (422, "invalid_request")
    assert release(client, ci, 101, key_of(data), version_name="x" * 40).status_code == 201

    # An asset whose file has gone from disk is as good as unknown
    other = b"PK other"
    upload(client, ci, other)
    (Path(settings.data_dir) / "updates" / key_of(other)).unlink()
    assert detail(102, key_of(other)) == (400, "unknown_asset")
    assert newest(client, frame_token).json()["versionCode"] == 101


def test_publishing_is_publisher_only(client, settings, frame_token):
    phone = pair_phone(client, frame_token)
    ci = make_token(settings, "publisher", "ci")
    data = b"PK apk"
    upload(client, ci, data)
    for token in (phone, frame_token, make_token(settings, "agent", "pictor")):
        assert release(client, token, 101, key_of(data)).status_code == 401
    assert client.post("/v1/frame/releases", json={"versionCode": 101, "versionName": "x", "key": key_of(data)}).status_code == 401
    assert newest(client, frame_token).status_code == 204


def test_reading_is_frame_only(client, settings, frame_token):
    ci = make_token(settings, "publisher", "ci")
    data = b"PK apk"
    upload(client, ci, data)
    release(client, ci, 101, key_of(data))
    phone = pair_phone(client, frame_token)
    for token in (phone, ci, make_token(settings, "receiver", "quick share")):
        assert newest(client, token).status_code == 401
    assert client.get("/v1/frame/release").status_code == 401
    assert newest(client, frame_token).status_code == 200


def test_existing_frame_gets_the_release_scope(tmp_path, monkeypatch):
    # The frame in production was created from ATHENA_BOOTSTRAP_CLIENTS before this scope existed
    path = tmp_path / "hub.db"
    # Everything before the frame release migration (the newest), so the frames below are as production's were
    before = next(i for i, sql in enumerate(db.MIGRATIONS) if "CREATE TABLE frame_releases" in sql)
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:before])
    db.migrate(path)
    frame_token, phone_token = auth.new_token("frame"), auth.new_token("phone")
    old_frame = ["inbox:read", "inbox:hide", "agenda:read", "pairing:create", "settings:read"]
    # A second frame that already has a scope some other migration gave it: the release scope is added, not swapped in
    other_token, other_frame = auth.new_token("frame"), old_frame + ["aimor:write"]
    with db.closing(db.connect(path)) as c:
        for kind, token, scopes in [("frame", frame_token, old_frame), ("phone", phone_token, auth.SCOPES["phone"]),
                                    ("frame", other_token, other_frame)]:
            c.execute("INSERT INTO clients (id, kind, name, scopes, token_sha256, created_at) VALUES (?,?,?,?,?,?)",
                      (auth.new_client_id(), kind, kind, json.dumps(scopes), auth.sha256(token), auth.iso(auth.now())))
    monkeypatch.undo()

    with TestClient(create_app(Settings(data_dir=tmp_path, min_free_bytes=0))) as c:
        assert newest(c, frame_token).status_code == 204
        # Everything it could do before still works
        assert c.get("/v1/frame/settings", headers=bearer(frame_token)).status_code == 200
        assert c.get("/v1/frame/inbox?after=-1", headers=bearer(frame_token)).status_code == 200
        assert c.post("/v1/frame/pairing-codes", headers=bearer(frame_token)).status_code == 201
        assert newest(c, phone_token).status_code == 401
    with db.closing(db.connect(path)) as c:
        scopes = sorted(json.loads(r["scopes"]) for r in c.execute("SELECT scopes FROM clients ORDER BY rowid"))
    # Each frame keeps what it had (the AiMOR migration already ran for these rows) and gains release:read once
    assert scopes == sorted([old_frame + ["release:read"], auth.SCOPES["phone"], other_frame + ["release:read"]])


def test_new_frames_get_the_release_scope(tmp_path):
    token = auth.new_token("frame")
    spec = json.dumps([{"kind": "frame", "name": "athena frame", "sha256": auth.sha256(token)}])
    with TestClient(create_app(Settings(data_dir=tmp_path, min_free_bytes=0, bootstrap_clients=spec))) as c:
        assert newest(c, token).status_code == 204
    assert "release:read" in auth.SCOPES["frame"]
