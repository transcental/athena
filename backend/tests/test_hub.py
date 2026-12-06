import asyncio
import logging
import io
import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from PIL import Image

from dataclasses import replace

from fastapi.testclient import TestClient

from athena_hub import db, images, immich
from athena_hub.app import create_app
from conftest import bearer, jpeg_bytes, make_token, pair_phone, photos_in


def test_health(client):
    assert client.get("/healthz").json()["ok"] is True


def test_pairing_flow_and_me(client, frame_token):
    token = pair_phone(client, frame_token)
    me = client.get("/v1/me", headers=bearer(token)).json()
    assert me["person"]["name"] == "Sam" and me["deviceName"] == "Pixel 9a"


def test_pairing_code_single_use_and_wrong_code(client, frame_token):
    code = client.post("/v1/frame/pairing-codes", headers=bearer(frame_token)).json()["code"]
    body = {"code": code, "deviceName": "a", "personName": "a"}
    assert client.post("/v1/pair", json=body).status_code == 201
    assert client.post("/v1/pair", json=body).json()["detail"] == "invalid_code"
    assert client.post("/v1/pair", json=dict(body, code="ZZZZZZZZ")).status_code == 400


def test_strangers_cannot_burn_the_live_code(client, frame_token):
    code = client.post("/v1/frame/pairing-codes", headers=bearer(frame_token)).json()["code"]
    for _ in range(5):
        client.post("/v1/pair", json={"code": "WRONG234", "deviceName": "x", "personName": "x"})
    assert client.post("/v1/pair", json={"code": code, "deviceName": "x", "personName": "x"}).status_code == 201


def test_wrong_codes_are_rate_limited_per_address(client, frame_token):
    for _ in range(10):
        assert client.post("/v1/web/session", json={"code": "WRONG234"}).status_code == 400
    assert client.post("/v1/web/session", json={"code": "WRONG234"}).status_code == 429


def test_code_is_single_use_across_both_flows(client, frame_token):
    code = client.post("/v1/frame/pairing-codes", headers=bearer(frame_token)).json()["code"]
    assert client.post("/v1/web/session", json={"code": code}).status_code == 201
    assert client.post("/v1/web/session", json={"code": code}).status_code == 400
    assert client.post("/v1/pair", json={"code": code, "deviceName": "x", "personName": "x"}).status_code == 400


def test_revoked_frame_codes_stop_working(client, frame_token, settings):
    code = client.post("/v1/frame/pairing-codes", headers=bearer(frame_token)).json()["code"]
    from athena_hub import admin
    path = Path(settings.data_dir) / "hub.db"
    with db.closing(db.connect(path)) as c:
        frame_id = c.execute("SELECT id FROM clients WHERE kind = 'frame'").fetchone()[0]
    import os
    os.environ["ATHENA_DATA_DIR"] = str(settings.data_dir)
    assert admin.main(["revoke", frame_id]) == 0
    assert client.post("/v1/pair", json={"code": code, "deviceName": "x", "personName": "x"}).status_code == 400


def test_scopes_are_enforced(client, frame_token):
    phone = pair_phone(client, frame_token)
    assert client.get("/v1/frame/inbox", headers=bearer(phone)).status_code == 401
    assert client.get("/v1/agent/feedback", headers=bearer(phone)).status_code == 401
    assert client.get("/v1/me", headers=bearer(frame_token)).status_code == 401
    assert client.get("/v1/me").status_code == 401


def test_upload_shows_in_inbox_with_sender(client, frame_token):
    phone = pair_phone(client, frame_token)
    start = client.get("/v1/frame/inbox?after=-1", headers=bearer(frame_token)).json()["seq"]
    r = client.post("/v1/photos", content=jpeg_bytes(), headers=bearer(phone) | {"Idempotency-Key": "k1"})
    assert r.status_code == 201, r.text
    inbox = client.get(f"/v1/frame/inbox?after={start}", headers=bearer(frame_token)).json()
    assert [i["sha1"] for i in inbox["items"]] == [r.json()["sha1"]]
    item = inbox["items"][0]
    assert item["from"]["name"] == "Sam" and item["source"] == "app"
    photo = client.get(item["url"], headers=bearer(frame_token))
    assert photo.headers["content-type"] == "image/jpeg"
    with Image.open(io.BytesIO(photo.content)) as im:
        assert im.size == (1067, 800) and not im.getexif()


def test_idempotent_retry_returns_same_photo(client, frame_token):
    phone = pair_phone(client, frame_token)
    data = jpeg_bytes()
    a = client.post("/v1/photos", content=data, headers=bearer(phone) | {"Idempotency-Key": "same"})
    b = client.post("/v1/photos", content=data, headers=bearer(phone) | {"Idempotency-Key": "same"})
    assert a.status_code == 201 and b.status_code == 200 and a.json() == b.json()


def slow_decodes(monkeypatch, seconds: float) -> None:
    """Holds each upload in its turn long enough for a second one from the same client to arrive."""
    real = images.display_copy

    def slow(path):
        time.sleep(seconds)
        return real(path)
    monkeypatch.setattr(images, "display_copy", slow)


def post_together(client, token_headers: list[dict], body: bytes) -> list:
    """Sends the uploads at the same moment from separate threads, like an HTTP/2 background session does."""
    barrier = threading.Barrier(len(token_headers))
    results = [None] * len(token_headers)

    def send(i, headers):
        barrier.wait()
        results[i] = client.post("/v1/photos", content=body, headers=headers)

    threads = [threading.Thread(target=send, args=(i, h)) for i, h in enumerate(token_headers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return results


def test_concurrent_uploads_from_one_client_wait_their_turn(client, frame_token, monkeypatch):
    phone = pair_phone(client, frame_token)
    slow_decodes(monkeypatch, 0.5)
    a, b = post_together(client, [bearer(phone) | {"Idempotency-Key": "one"}, bearer(phone) | {"Idempotency-Key": "two"}],
                         jpeg_bytes((800, 600)))
    assert a.status_code == 201 and b.status_code == 201, (a.text, b.text)
    assert a.json()["id"] != b.json()["id"]
    assert len(photos_in(client.get("/v1/frame/inbox?after=0", headers=bearer(frame_token)).json()["items"])) == 2
    # Turns are dropped once nobody holds or waits for them
    assert client.app.state.upload_turns == {}


def test_concurrent_retries_with_one_idempotency_key_store_one_photo(client, frame_token, monkeypatch):
    phone = pair_phone(client, frame_token)
    slow_decodes(monkeypatch, 0.5)
    headers = bearer(phone) | {"Idempotency-Key": "same"}
    a, b = post_together(client, [headers, headers], jpeg_bytes((800, 600)))
    assert sorted([a.status_code, b.status_code]) == [200, 201] and a.json() == b.json()


def test_visitor_upload_budget_holds_under_concurrency(settings, monkeypatch):
    with TestClient(create_app(replace(settings, web_uploads=1))) as client:
        frame = make_token(settings, "frame", "frame")
        code = client.post("/v1/frame/pairing-codes", headers=bearer(frame)).json()["code"]
        web = client.post("/v1/web/session", json={"code": code}).json()["token"]
        slow_decodes(monkeypatch, 0.5)
        results = post_together(client, [bearer(web), bearer(web)], jpeg_bytes((800, 600)))
        assert sorted(r.status_code for r in results) == [201, 429]
        assert next(r for r in results if r.status_code == 429).json()["detail"] == "daily_limit"


def test_upload_turn_wait_is_bounded(settings, monkeypatch):
    with TestClient(create_app(replace(settings, upload_wait_seconds=0.2))) as client:
        frame = make_token(settings, "frame", "frame")
        phone = pair_phone(client, frame)
        slow_decodes(monkeypatch, 1.0)
        results = post_together(client, [bearer(phone), bearer(phone)], jpeg_bytes((800, 600)))
        assert sorted(r.status_code for r in results) == [201, 429]
        late = next(r for r in results if r.status_code == 429)
        assert late.json()["detail"] == "one_at_a_time" and late.headers["retry-after"]
        assert client.app.state.upload_turns == {}
        # Other clients never wait on this one's turn
        other = pair_phone(client, frame, person="Jo")
        assert client.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=bearer(other)).status_code == 201


def test_exif_rotation_applied(client, frame_token):
    phone = pair_phone(client, frame_token)
    # Orientation 6: stored landscape, shown rotated 90 degrees, so the display copy is portrait
    r = client.post("/v1/photos", content=jpeg_bytes(orientation=6), headers=bearer(phone))
    photo = client.get(f"/v1/frame/photos/{r.json()['seq']}.jpg", headers=bearer(frame_token))
    with Image.open(io.BytesIO(photo.content)) as im:
        assert im.size[1] > im.size[0]


def test_heic_accepted(client, frame_token):
    phone = pair_phone(client, frame_token)
    out = io.BytesIO()
    Image.new("RGB", (1600, 1200), (10, 120, 200)).save(out, "HEIF")
    r = client.post("/v1/photos", content=out.getvalue(), headers=bearer(phone))
    assert r.status_code == 201, r.text


def test_rejects_non_images_and_oversize(client, frame_token, settings):
    phone = pair_phone(client, frame_token)
    assert client.post("/v1/photos", content=b"<svg></svg>" * 10, headers=bearer(phone)).status_code == 415
    big = b"\xff\xd8\xff" + b"0" * (settings.max_photo_bytes + 10)
    assert client.post("/v1/photos", content=big, headers=bearer(phone)).status_code == 413
    assert client.post("/v1/photos", content=b"\xff\xd8\xff\xe0garbage", headers=bearer(phone)).status_code == 422


def test_visitor_session_upload_only_and_limited(client, frame_token):
    code = client.post("/v1/frame/pairing-codes", headers=bearer(frame_token)).json()["code"]
    session = client.post("/v1/web/session", json={"code": code})
    assert session.status_code == 201
    web = session.json()["token"]
    assert client.get("/v1/me", headers=bearer(web)).status_code == 401
    r = client.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=bearer(web))
    assert r.status_code == 201
    assert photos_in(client.get("/v1/frame/inbox?after=0", headers=bearer(frame_token)).json()["items"])[0]["source"] == "web"


def test_receiver_uploads_are_quickshare(client, frame_token, settings):
    receiver = make_token(settings, "receiver", "pictor")
    client.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=bearer(receiver))
    item = client.get("/v1/frame/inbox?after=0", headers=bearer(frame_token)).json()["items"][0]
    assert item["source"] == "quickshare" and item["from"] is None


def test_long_poll_wakes_on_upload(client, frame_token, settings):
    phone = pair_phone(client, frame_token)
    start = client.get("/v1/frame/inbox?after=-1", headers=bearer(frame_token)).json()["seq"]
    result = {}

    def poll():
        t = time.monotonic()
        result["body"] = client.get(f"/v1/frame/inbox?after={start}", headers=bearer(frame_token)).json()
        result["seconds"] = time.monotonic() - t

    th = threading.Thread(target=poll)
    th.start()
    time.sleep(0.3)
    client.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=bearer(phone))
    th.join(5)
    assert len(result["body"]["items"]) == 1 and result["seconds"] < settings.inbox_hold_seconds


def test_long_poll_times_out_empty(client, frame_token):
    body = client.get("/v1/frame/inbox?after=0", headers=bearer(frame_token)).json()
    assert body["items"] == []


def test_hide_removes_from_inbox(client, frame_token):
    phone = pair_phone(client, frame_token)
    seq = client.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=bearer(phone)).json()["seq"]
    assert client.post(f"/v1/frame/photos/{seq}/hide", headers=bearer(frame_token)).status_code == 204
    assert client.get(f"/v1/frame/photos/{seq}.jpg", headers=bearer(frame_token)).status_code == 404


def test_unpair_revokes(client, frame_token):
    phone = pair_phone(client, frame_token)
    assert client.delete("/v1/me", headers=bearer(phone)).status_code == 204
    assert client.get("/v1/me", headers=bearer(phone)).status_code == 401


def test_calendar_snapshot_busy_hides_titles(client, frame_token):
    phone = pair_phone(client, frame_token)
    now = datetime.now(UTC)
    snap = {
        "windowStart": now.isoformat(), "windowEnd": (now + timedelta(days=7)).isoformat(),
        "calendars": [{"id": "a", "name": "Work", "mode": "busy"}, {"id": "b", "name": "Home", "mode": "titles"}],
        "events": [
            {"calendarId": "a", "allDay": False, "start": (now + timedelta(hours=1)).isoformat(), "end": (now + timedelta(hours=2)).isoformat(), "title": "Secret meeting"},
            {"calendarId": "b", "allDay": False, "start": (now + timedelta(hours=3)).isoformat(), "end": (now + timedelta(hours=4)).isoformat(), "title": "Dinner"},
        ],
    }
    assert client.put("/v1/me/calendar-snapshot", json=snap, headers=bearer(phone)).status_code == 204
    cal = client.get("/v1/frame/calendar", headers=bearer(frame_token)).json()
    assert cal["people"][0]["name"] == "Sam"
    assert sorted(e["title"] or "" for e in cal["events"]) == ["", "Dinner"]
    assert "Secret meeting" not in json.dumps(cal)


def test_calendar_window_limit(client, frame_token):
    phone = pair_phone(client, frame_token)
    now = datetime.now(UTC)
    snap = {"windowStart": now.isoformat(), "windowEnd": (now + timedelta(days=30)).isoformat(), "calendars": [], "events": []}
    assert client.put("/v1/me/calendar-snapshot", json=snap, headers=bearer(phone)).status_code == 400


def test_feedback_reaches_agent_and_ack(client, frame_token, settings):
    phone = pair_phone(client, frame_token)
    shot = io.BytesIO()
    Image.new("RGB", (3000, 2000)).save(shot, "PNG")
    r = client.post("/v1/feedback", data={"text": "Make the clock bigger", "category": "idea"},
                    files={"screenshot": ("s.png", shot.getvalue(), "image/png")}, headers=bearer(phone))
    assert r.status_code == 201, r.text
    agent = make_token(settings, "agent", "pictor poller")
    items = client.get("/v1/agent/feedback", headers=bearer(agent)).json()["items"]
    assert items[0]["text"] == "Make the clock bigger" and items[0]["hasScreenshot"]
    with Image.open(io.BytesIO(client.get(f"/v1/agent/feedback/{items[0]['id']}/screenshot", headers=bearer(agent)).content)) as im:
        assert max(im.size) == 2000
    client.post(f"/v1/agent/feedback/{items[0]['id']}/ack", headers=bearer(agent))
    assert client.get("/v1/agent/feedback", headers=bearer(agent)).json()["items"] == []


def test_missing_screenshot_file_is_404_not_500(client, frame_token, settings):
    phone = pair_phone(client, frame_token)
    shot = io.BytesIO()
    Image.new("RGB", (40, 30)).save(shot, "PNG")
    client.post("/v1/feedback", data={"text": "x", "category": "bug"},
                files={"screenshot": ("s.png", shot.getvalue(), "image/png")}, headers=bearer(phone))
    agent = make_token(settings, "agent", "pictor poller")
    fid = client.get("/v1/agent/feedback", headers=bearer(agent)).json()["items"][0]["id"]
    for f in (settings.data_dir / "feedback").glob(f"{fid}.*"):
        f.unlink()
    r = client.get(f"/v1/agent/feedback/{fid}/screenshot", headers=bearer(agent))
    assert r.status_code == 404 and r.json() == {"detail": "not_found"}


def test_immich_worker_uploads_and_adds_to_album(client, frame_token, settings):
    phone = pair_phone(client, frame_token)
    client.post("/v1/photos", content=jpeg_bytes((800, 600), taken="2026:11:20 14:05:00"), headers=bearer(phone))
    calls = []

    def handler(request: httpx.Request):
        calls.append((request.method, request.url.path, request.headers.get("x-api-key")))
        if request.url.path == "/api/assets":
            assert b"2026-11-20T14:05:00" in request.content
            return httpx.Response(201, json={"id": "asset-1", "status": "created"})
        return httpx.Response(200, json=[{"id": "asset-1", "success": True}])

    s = type(settings)(**{**settings.__dict__, "immich_url": "https://immich.test", "immich_album_id": "album-1", "immich_upload_key": "k"})
    path = Path(settings.data_dir) / "hub.db"
    asyncio.run(immich.upload_pending(s, path, transport=httpx.MockTransport(handler)))
    assert [c[:2] for c in calls] == [("POST", "/api/assets"), ("PUT", "/api/albums/album-1/assets")]
    assert all(c[2] == "k" for c in calls)
    with db.closing(db.connect(path)) as c:
        row = c.execute("SELECT immich_status, immich_asset_id FROM photos").fetchone()
    assert tuple(row) == ("uploaded", "asset-1")


def test_immich_failure_backs_off(client, frame_token, settings):
    phone = pair_phone(client, frame_token)
    client.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=bearer(phone))
    s = type(settings)(**{**settings.__dict__, "immich_url": "https://immich.test", "immich_album_id": "a", "immich_upload_key": "k"})
    path = Path(settings.data_dir) / "hub.db"
    asyncio.run(immich.upload_pending(s, path, transport=httpx.MockTransport(lambda r: httpx.Response(503))))
    with db.closing(db.connect(path)) as c:
        row = c.execute("SELECT immich_status, attempts, last_error, next_attempt_at FROM photos").fetchone()
    assert row["immich_status"] == "pending" and row["attempts"] == 1 and row["last_error"] == "503" and row["next_attempt_at"]


def test_body_caps_apply_before_auth(client):
    assert client.post("/v1/pair", content=b"x" * (70 * 1024), headers={"Content-Type": "application/json"}).status_code == 413
    assert client.post("/v1/feedback", content=b"x" * (7 * 1024 * 1024)).status_code == 413


def test_pixel_bomb_png_rejected(client, frame_token):
    phone = pair_phone(client, frame_token)
    out = io.BytesIO()
    Image.new("1", (9000, 9000)).save(out, "PNG")  # 81 MP but tiny on disk
    assert len(out.getvalue()) < 2_000_000
    assert client.post("/v1/photos", content=out.getvalue(), headers=bearer(phone)).json()["detail"] == "too_many_pixels"


def test_display_copy_has_no_metadata(client, frame_token):
    phone = pair_phone(client, frame_token)
    out = io.BytesIO()
    exif = Image.Exif()
    exif[0x8825] = {1: "N"}  # a GPS IFD
    Image.new("RGB", (1600, 1200), (1, 2, 3)).save(out, "JPEG", exif=exif.tobytes(), comment=b"secret comment")
    seq = client.post("/v1/photos", content=out.getvalue(), headers=bearer(phone)).json()["seq"]
    body = client.get(f"/v1/frame/photos/{seq}.jpg", headers=bearer(frame_token)).content
    assert b"secret comment" not in body and b"Exif" not in body


def test_heic_with_orientation_is_upright_once(client, frame_token):
    phone = pair_phone(client, frame_token)
    exif = Image.Exif()
    exif[0x0112] = 6
    out = io.BytesIO()
    Image.new("RGB", (1600, 1200), (10, 120, 200)).save(out, "HEIF", exif=exif.tobytes())
    seq = client.post("/v1/photos", content=out.getvalue(), headers=bearer(phone)).json()["seq"]
    with Image.open(io.BytesIO(client.get(f"/v1/frame/photos/{seq}.jpg", headers=bearer(frame_token)).content)) as im:
        assert im.size[1] > im.size[0]


def test_invalid_snapshot_does_not_echo_titles(client, frame_token):
    phone = pair_phone(client, frame_token)
    bad = {"windowStart": "2026-12-05T00:00:00", "windowEnd": "nope", "calendars": [{"id": "a", "name": "W", "mode": "busy"}],
           "events": [{"calendarId": "a", "allDay": False, "start": "x", "end": "y", "title": "Private thing"}]}
    r = client.put("/v1/me/calendar-snapshot", json=bad, headers=bearer(phone))
    assert r.status_code == 422 and "Private thing" not in r.text


def test_all_day_event_after_window_excluded(client, frame_token):
    phone = pair_phone(client, frame_token)
    now = datetime.now(UTC)
    snap = {"windowStart": now.isoformat(), "windowEnd": (now + timedelta(days=6)).isoformat(),
            "calendars": [{"id": "a", "name": "Home", "mode": "titles"}],
            "events": [{"calendarId": "a", "allDay": True, "start": "2030-01-03", "end": "2030-01-04", "title": "Later"},
                       {"calendarId": "a", "allDay": True, "start": "2030-01-02", "end": "2030-01-03", "title": "In"}]}
    client.put("/v1/me/calendar-snapshot", json=snap, headers=bearer(phone))
    cal = client.get("/v1/frame/calendar?start=2030-01-01T00:00:00-05:00&end=2030-01-03T00:00:00-05:00", headers=bearer(frame_token)).json()
    assert [e["title"] for e in cal["events"]] == ["In"]


def test_inbox_full_page_resumes_from_last_item(client, frame_token, settings):
    path = Path(settings.data_dir) / "hub.db"
    display = Path(settings.data_dir) / "display"
    with db.closing(db.connect(path)) as c, db.transaction(c):
        for i in range(1, 56):
            f = display / f"{i}.jpg"
            f.write_bytes(b"x")
            c.execute("INSERT INTO photos (id, seq, sha1, client_id, source, mime, bytes, received_at, display_path, immich_status)"
                      " VALUES (?,?,?,?,?,?,?,?,?,?)", (f"p{i}", i, "s", "c", "app", "image/jpeg", 1, datetime.now(UTC).isoformat(), str(f), "pending"))
    first = client.get("/v1/frame/inbox?after=0", headers=bearer(frame_token)).json()
    assert len(first["items"]) == 50 and first["seq"] == 50
    second = client.get(f"/v1/frame/inbox?after={first['seq']}", headers=bearer(frame_token)).json()
    assert [i["seq"] for i in second["items"]] == [51, 52, 53, 54, 55]


def test_immich_permanent_failure_marks_failed(client, frame_token, settings):
    phone = pair_phone(client, frame_token)
    client.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=bearer(phone))
    s = type(settings)(**{**settings.__dict__, "immich_url": "https://immich.test", "immich_album_id": "a", "immich_upload_key": "k"})
    path = Path(settings.data_dir) / "hub.db"
    asyncio.run(immich.upload_pending(s, path, transport=httpx.MockTransport(lambda r: httpx.Response(400, json={}))))
    with db.closing(db.connect(path)) as c:
        assert c.execute("SELECT immich_status FROM photos").fetchone()[0] == "failed"
    assert client.get("/healthz").json()["failedImmich"] == 1


def test_handled_feedback_is_purged_after_30_days(client, frame_token, settings):
    phone = pair_phone(client, frame_token)
    fid = client.post("/v1/feedback", data={"text": "hi"}, headers=bearer(phone)).json()["id"]
    path = Path(settings.data_dir) / "hub.db"
    with db.closing(db.connect(path)) as c:
        c.execute("UPDATE feedback SET acked_at = ? WHERE id = ?", ((datetime.now(UTC) - timedelta(days=31)).isoformat(), fid))
    immich.cleanup(settings, path)
    with db.closing(db.connect(path)) as c:
        assert c.execute("SELECT text FROM feedback WHERE id = ?", (fid,)).fetchone()[0] is None


def test_tokens_redacted_from_logs():
    import logging
    from athena_hub.app import Redact
    record = logging.LogRecord("x", logging.INFO, "f", 1, "token %s", ("ath_phone_abcDEF123-_",), None)
    Redact().filter(record)
    assert "abcDEF" not in record.getMessage()


def test_bootstrap_clients_from_token_hashes(tmp_path):
    from fastapi.testclient import TestClient
    from athena_hub import auth
    from athena_hub.app import create_app
    from athena_hub.config import Settings
    token = auth.new_token("frame")
    spec = json.dumps([{"kind": "frame", "name": "athena frame", "sha256": auth.sha256(token)}])
    s = Settings(data_dir=tmp_path, min_free_bytes=0, bootstrap_clients=spec)
    with TestClient(create_app(s)) as c:
        assert c.post("/v1/frame/pairing-codes", headers=bearer(token)).status_code == 201
    with TestClient(create_app(s)) as c:  # restart: not duplicated
        with db.closing(db.connect(tmp_path / "hub.db")) as conn:
            assert conn.execute("SELECT count(*) FROM clients WHERE kind = 'frame'").fetchone()[0] == 1


def test_signal_alert_shape(settings):
    from athena_hub.notify import alert
    seen = {}

    def handler(request):
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        seen["path"] = request.url.path
        return httpx.Response(201, json={})

    s = type(settings)(**{**settings.__dict__, "signal_url": "https://signal.test", "signal_token": "t", "signal_from": "+1", "signal_to": "+2"})
    asyncio.run(alert(s, "Title", "Body", transport=httpx.MockTransport(handler)))
    assert seen == {"auth": "Bearer t", "path": "/v2/send", "body": {"message": "Title\nBody", "recipients": ["+2"], "number": "+1"}}


def test_signal_alert_retries_a_refused_send_and_masks_the_reason(settings, caplog):
    from athena_hub.notify import alert
    answers = [httpx.Response(400, json={"error": "busy sending to +44 7700 900123"}), httpx.Response(201, json={})]
    seen = []

    def handler(request):
        seen.append(request)
        return answers.pop(0)

    s = type(settings)(**{**settings.__dict__, "signal_url": "https://signal.test", "signal_token": "t", "signal_to": "+2"})
    with caplog.at_level(logging.INFO, logger="athena.notify"):
        asyncio.run(alert(s, "Title", "Body", transport=httpx.MockTransport(handler), delays=(0, 0)))
    assert len(seen) == 2
    assert "7700" not in caplog.text and "busy sending to +## ####" in caplog.text
    assert "rejected" not in caplog.text


def test_signal_alerts_go_out_one_at_a_time(settings):
    from athena_hub.notify import alert
    active, peak = 0, 0

    async def handler(request):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.05)
        active -= 1
        return httpx.Response(201, json={})

    s = type(settings)(**{**settings.__dict__, "signal_url": "https://signal.test", "signal_token": "t", "signal_to": "+2"})

    async def both():
        t = httpx.MockTransport(handler)
        await asyncio.gather(alert(s, "A", "1", transport=t), alert(s, "B", "2", transport=t))

    asyncio.run(both())
    assert peak == 1


def test_no_signal_alert_without_signal_config(settings):
    from athena_hub.notify import alert
    seen = []
    asyncio.run(alert(settings, "Title", "Body", transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(201))))
    assert seen == []


def test_joining_with_the_code_tells_the_frame(client, frame_token, settings):
    start = client.get("/v1/frame/inbox?after=-1", headers=bearer(frame_token)).json()["seq"]
    pair_phone(client, frame_token, person="Sam")
    code = client.post("/v1/frame/pairing-codes", headers=bearer(frame_token)).json()["code"]
    client.post("/v1/web/session", json={"code": code})
    items = client.get(f"/v1/frame/inbox?after={start}", headers=bearer(frame_token)).json()["items"]
    assert [(i["type"], i.get("name")) for i in items] == [("joined", "Sam"), ("visitor", None)]
    # Another frame doesn't see this frame's events
    other = make_token(settings, "frame", "other frame")
    assert client.get(f"/v1/frame/inbox?after={start}", headers=bearer(other)).json()["items"] == []


def test_events_and_photos_share_one_ordered_inbox(client, frame_token):
    phone = pair_phone(client, frame_token)
    start = client.get("/v1/frame/inbox?after=-1", headers=bearer(frame_token)).json()["seq"]
    client.post("/v1/photos", content=jpeg_bytes((800, 600)), headers=bearer(phone))
    pair_phone(client, frame_token, person="Jo")
    items = client.get(f"/v1/frame/inbox?after={start}", headers=bearer(frame_token)).json()["items"]
    assert [i["type"] for i in items] == ["photo", "joined"]
    assert items[0]["seq"] < items[1]["seq"]
