import asyncio
import base64
import email
import email.policy
import hashlib
import json
import logging
import sqlite3
import uuid
from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient

from athena_hub import auth, db, immich
from athena_hub.app import create_app
from athena_hub.config import Settings
from conftest import bearer, make_token, pair_phone

HUB = "https://hub.test"
SIGNATURE = 'sig="' + base64.b64encode(b"\x01" * 256).decode() + '", keyid="main", alg="rsa-v1_5-sha256"'


def key_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def asset_entry(data: bytes, content_type="application/javascript", ext=".bundle") -> dict:
    key = key_of(data)
    return {"hash": base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode(), "key": key,
            "contentType": content_type, "fileExtension": ext, "url": f"{HUB}/v1/updates/assets/{key}"}


def manifest_for(bundle: bytes, assets=(), runtime="rv1", **overrides) -> dict:
    m = {"id": str(uuid.uuid4()), "createdAt": "2026-12-05T12:00:00.000Z", "runtimeVersion": runtime,
         "launchAsset": asset_entry(bundle), "assets": [asset_entry(a, "image/png", ".png") for a in assets], "metadata": {}, "extra": {}}
    return m | overrides


def put_asset(client, token, data: bytes, content_type="application/octet-stream", key=None):
    return client.put(f"/v1/updates/assets/{key or key_of(data)}", content=data,
                      headers=bearer(token) | {"Content-Type": content_type})


def publish(client, token, manifest: dict | str, platform="android", runtime="rv1", signature=SIGNATURE):
    text = manifest if isinstance(manifest, str) else json.dumps(manifest)
    return client.post("/v1/updates", json={"platform": platform, "runtimeVersion": runtime, "manifest": text, "signature": signature},
                       headers=bearer(token))


def check(client, platform="android", runtime="rv1"):
    return client.get("/v1/updates/manifest", headers={"expo-protocol-version": "1", "expo-platform": platform,
                                                       "expo-runtime-version": runtime, "accept": "multipart/mixed"})


def parts_of(response) -> dict:
    """Parses a multipart/mixed response the way a mail client would, by part name."""
    msg = email.message_from_bytes(b"Content-Type: " + response.headers["content-type"].encode() + b"\r\n\r\n" + response.content,
                                   policy=email.policy.HTTP)
    assert msg.is_multipart()
    return {part.get_param("name", header="content-disposition"): part for part in msg.iter_parts()}


def publisher(settings) -> str:
    return make_token(settings, "publisher", "ci")


def test_publish_flow(client, settings):
    token = publisher(settings)
    bundle, icon = b"console.log('hi');", b"\x89PNG fake icon"
    assert put_asset(client, token, bundle, "application/javascript").status_code == 201
    assert put_asset(client, token, icon, "image/png").status_code == 201
    # Sending a file again is a no-op
    again = put_asset(client, token, icon, "image/png")
    assert again.status_code == 200 and again.json() == {"key": key_of(icon)}
    m = manifest_for(bundle, [icon])
    r = publish(client, token, m)
    assert r.status_code == 201 and r.json() == {"id": m["id"]}

    got = check(client)
    assert got.status_code == 200
    assert got.headers["expo-protocol-version"] == "1" and got.headers["expo-sfv-version"] == "0"
    assert got.headers["cache-control"] == "private, max-age=0"
    assert json.loads(parts_of(got)["manifest"].get_payload(decode=True))["id"] == m["id"]

    f = client.get(f"/v1/updates/assets/{key_of(icon)}")
    assert f.status_code == 200 and f.content == icon
    assert f.headers["content-type"] == "image/png"
    assert f.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert f.headers["x-content-type-options"] == "nosniff" and "sandbox" in f.headers["content-security-policy"]
    assert client.get(f"/v1/updates/assets/{key_of(b'nope')}").status_code == 404
    assert client.get("/v1/updates/assets/..%2Fhub.db").status_code == 404

    with db.closing(db.connect(Path(settings.data_dir) / "hub.db")) as c:
        actions = [r[0] for r in c.execute("SELECT action FROM audit WHERE action LIKE 'update_%' ORDER BY id")]
    assert actions == ["update_asset", "update_asset", "update_publish"]


def test_multipart_manifest_is_byte_identical_with_its_signature(client, settings):
    token = publisher(settings)
    bundle = b"bundle"
    put_asset(client, token, bundle)
    m = manifest_for(bundle, extra={"note": "café ☕"})
    # Odd spacing, key order and non-ASCII: anything re-serialised would break the signature
    text = json.dumps(m, indent=None, separators=(" ,", ":  "), ensure_ascii=False)
    assert publish(client, token, text).status_code == 201

    got = check(client)
    assert got.headers["content-type"].startswith("multipart/mixed; boundary=")
    parts = parts_of(got)
    assert list(parts) == ["manifest", "extensions"]
    manifest = parts["manifest"]
    assert manifest.get_payload(decode=True) == text.encode("utf-8")
    assert manifest.get_content_type() == "application/json" and manifest.get_param("charset") == "utf-8"
    assert manifest["expo-signature"] == SIGNATURE
    # The parser tidies header values, so check the exact lines the protocol asks for too
    assert (b'content-disposition: form-data; name="manifest"\r\ncontent-type: application/json; charset=utf-8\r\n'
            b"expo-signature: " + SIGNATURE.encode() + b"\r\n\r\n") in got.content
    extensions = parts["extensions"]
    assert extensions["content-type"] == "application/json"
    assert json.loads(extensions.get_payload(decode=True)) == {"assetRequestHeaders": {}}


def test_no_update_is_204_with_expo_headers(client):
    r = check(client)
    assert r.status_code == 204 and r.content == b""
    assert r.headers["expo-protocol-version"] == "1" and r.headers["expo-sfv-version"] == "0"
    assert r.headers["cache-control"] == "private, max-age=0"


def test_manifest_needs_platform_and_runtime(client, settings):
    assert client.get("/v1/updates/manifest", headers={"expo-runtime-version": "rv1"}).json()["detail"] == "bad_platform"
    assert client.get("/v1/updates/manifest", headers={"expo-platform": "web", "expo-runtime-version": "rv1"}).status_code == 400
    assert client.get("/v1/updates/manifest", headers={"expo-platform": "ios"}).json()["detail"] == "bad_runtime_version"
    # Query parameters stand in for the headers
    assert client.get("/v1/updates/manifest?platform=ios&runtime-version=rv1").status_code == 204


def test_platform_and_runtime_isolation(client, settings):
    token = publisher(settings)
    bundle = b"android bundle"
    put_asset(client, token, bundle)
    first = manifest_for(bundle)
    assert publish(client, token, first).status_code == 201
    assert check(client, "ios").status_code == 204
    assert check(client, "android", "rv2").status_code == 204
    assert client.get("/v1/updates/manifest?platform=android&runtime-version=rv1").status_code == 200

    # The newest update for the pair wins, even within the same second
    second = manifest_for(bundle)
    assert publish(client, token, second).status_code == 201
    other = manifest_for(bundle, runtime="rv2")
    assert publish(client, token, other, runtime="rv2").status_code == 201
    ios = manifest_for(bundle)
    assert publish(client, token, ios, platform="ios").status_code == 201
    ids = {(p, rv): json.loads(parts_of(check(client, p, rv))["manifest"].get_payload(decode=True))["id"]
           for p, rv in [("android", "rv1"), ("android", "rv2"), ("ios", "rv1")]}
    assert ids == {("android", "rv1"): second["id"], ("android", "rv2"): other["id"], ("ios", "rv1"): ios["id"]}


def test_hash_mismatch(client, settings):
    token = publisher(settings)
    r = put_asset(client, token, b"tampered", key=key_of(b"original"))
    assert r.status_code == 400 and r.json() == {"detail": "hash_mismatch"}
    assert not (Path(settings.data_dir) / "updates" / key_of(b"original")).exists()
    assert list((Path(settings.data_dir) / "tmp").iterdir()) == []
    assert client.get(f"/v1/updates/assets/{key_of(b'original')}").status_code == 404
    assert put_asset(client, token, b"x", key="ABC").json()["detail"] == "bad_key"
    assert put_asset(client, token, b"x", key=key_of(b"x").upper()).json()["detail"] == "bad_key"
    assert put_asset(client, token, b"x", "text/html\x7f").json()["detail"] == "bad_content_type"


def test_unknown_asset_in_manifest(client, settings):
    token = publisher(settings)
    bundle, icon = b"bundle", b"never uploaded"
    put_asset(client, token, bundle)
    r = publish(client, token, manifest_for(bundle, [icon]))
    assert r.status_code == 400 and r.json() == {"detail": "unknown_asset"}
    assert publish(client, token, manifest_for(b"no bundle")).json()["detail"] == "unknown_asset"
    assert check(client).status_code == 204


def test_runtime_mismatch(client, settings):
    token = publisher(settings)
    put_asset(client, token, b"bundle")
    r = publish(client, token, manifest_for(b"bundle", runtime="rv1"), runtime="rv2")
    assert r.status_code == 400 and r.json() == {"detail": "runtime_mismatch"}


def test_manifest_and_signature_are_checked(client, settings):
    token = publisher(settings)
    bundle = b"bundle"
    put_asset(client, token, bundle)
    good = manifest_for(bundle)

    def detail(manifest, **kw):
        return publish(client, token, manifest, **kw).json()["detail"]

    assert detail("not json") == "bad_manifest"
    assert detail("[]") == "bad_manifest"
    assert detail(good | {"id": "not-a-uuid"}) == "bad_manifest"
    assert detail({k: v for k, v in good.items() if k != "createdAt"}) == "bad_manifest"
    assert detail(good | {"createdAt": "yesterday"}) == "bad_manifest"
    assert detail({k: v for k, v in good.items() if k != "launchAsset"}) == "bad_manifest"
    assert detail(good | {"assets": [{"key": "x"}]}) == "bad_manifest"
    assert detail(good | {"launchAsset": good["launchAsset"] | {"hash": "AAAA"}}) == "bad_asset_hash"
    assert detail(good | {"launchAsset": good["launchAsset"] | {"url": f"{HUB}/elsewhere/{key_of(bundle)}"}}) == "bad_asset_url"
    assert detail(good | {"launchAsset": good["launchAsset"] | {"url": f"javascript:/v1/updates/assets/{key_of(bundle)}"}}) == "bad_asset_url"
    assert detail(good, signature="") == "bad_signature"
    assert detail(good, signature='sig="abc", keyid="main", alg="rsa-v1_5-sha256"\r\nx-evil: 1') == "bad_signature"
    assert detail(good, signature=SIGNATURE.replace("rsa-v1_5-sha256", "none")) == "bad_signature"
    long_sig = 'sig="' + "A" * 2100 + '", keyid="main", alg="rsa-v1_5-sha256"'
    assert detail(good, signature=long_sig) == "bad_signature"
    assert publish(client, token, good, platform="web").status_code == 422
    assert check(client).status_code == 204

    assert publish(client, token, good).status_code == 201
    r = publish(client, token, good)
    assert r.status_code == 409 and r.json() == {"detail": "already_published"}


def test_publishing_is_publisher_only(client, settings, frame_token):
    phone = pair_phone(client, frame_token)
    data = b"bundle"
    # Like every other scoped route, a token without the scope is 401
    assert put_asset(client, phone, data).status_code == 401
    assert client.put(f"/v1/updates/assets/{key_of(data)}", content=data).status_code == 401
    assert put_asset(client, frame_token, data).status_code == 401
    assert publish(client, phone, manifest_for(data)).status_code == 401
    token = publisher(settings)
    assert put_asset(client, token, data).status_code == 201
    assert publish(client, phone, manifest_for(data)).status_code == 401
    # And the publisher can do nothing else
    assert client.get("/v1/me", headers=bearer(token)).status_code == 401
    assert client.get("/v1/frame/inbox?after=-1", headers=bearer(token)).status_code == 401


def test_publisher_from_bootstrap(tmp_path):
    token = auth.new_token("publisher")
    spec = json.dumps([{"kind": "publisher", "name": "github ci", "sha256": auth.sha256(token)}])
    with TestClient(create_app(Settings(data_dir=tmp_path, min_free_bytes=0, bootstrap_clients=spec))) as c:
        assert put_asset(c, token, b"bundle").status_code == 201


def test_asset_size_cap(settings, frame_token):
    small = replace(settings, max_update_asset_bytes=1000)
    with TestClient(create_app(small)) as c:
        token = publisher(small)
        big = b"x" * 1001
        r = put_asset(c, token, big)
        assert r.status_code == 413 and r.json() == {"detail": "too_large"}
        assert put_asset(c, token, b"x" * 1000).status_code == 201
        assert list((Path(small.data_dir) / "tmp").iterdir()) == []


def test_body_cap_is_50_mb_for_asset_uploads_only(client, settings):
    token = publisher(settings)
    fifty = b"\0" * (50 * 1024 * 1024)
    assert put_asset(client, token, fifty).status_code == 201
    over = fifty + b"\0"
    r = put_asset(client, token, over)
    assert r.status_code == 413 and r.json() == {"detail": "too_large"}
    # The big cap is only for that route: the default still holds elsewhere, including look-alike paths
    body = b"x" * (100 * 1024)
    assert client.put("/v1/updates/assets/not-a-key", content=body, headers=bearer(token)).status_code == 413
    assert client.post(f"/v1/updates/assets/{key_of(body)}", content=body, headers=bearer(token)).status_code == 413
    assert client.post("/v1/updates", content=b"x" * (1024 * 1024 + 1), headers=bearer(token)).status_code == 413


def test_immich_worker_logs_sqlite_errors(settings, monkeypatch, caplog):
    stop = asyncio.Event()

    def locked(*args):
        stop.set()
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(immich, "cleanup", locked)
    db.migrate(Path(settings.data_dir) / "hub.db")
    with caplog.at_level(logging.WARNING, logger="athena.immich"):
        asyncio.run(immich.worker(settings, Path(settings.data_dir) / "hub.db", stop))
    assert "immich worker error: OperationalError: database is locked" in caplog.text
