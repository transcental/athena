import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

from conftest import bearer, jpeg_bytes, photos_in

from athena_hub import db, retro
from athena_hub.config import Settings

NOW = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)


class FakeSource:
    def __init__(self, posts=None, friends=None, image=None):
        self._friends = friends if friends is not None else [("u1", "Sam on Retro")]
        self._posts = posts or {}
        self._image = image or jpeg_bytes((800, 600))
        self.downloads = []

    def friends(self):
        return self._friends

    def posts(self, uid):
        return self._posts.get(uid, [])

    def image(self, storage_path):
        self.downloads.append(storage_path)
        if isinstance(self._image, Exception):
            raise self._image
        return self._image


def post(n, age: timedelta, uid="u1"):
    return retro.Post(f"{uid}/2026_49/m{n}", f"media/{uid}/2026_49/m{n}.jpg", (NOW - age).timestamp())


def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "hub.db"
    db.migrate(path)
    return path


def states(path):
    with db.closing(db.connect(path)) as c:
        return dict(c.execute("SELECT key, state FROM retro_posts").fetchall())


def test_photo_posts_skip_videos_and_odd_items():
    items = [
        {"id": "a", "cloudId": "a.jpg", "uploadedAt": 10.0, "videoDurationSeconds": 0.0},
        {"id": "b", "cloudId": "b.mov", "videoDurationSeconds": 3.5},
        {"id": "c", "cloudId": "c.jpg", "videoURL": "https://stream.example/c.m3u8"},
        {"id": "d"},
        {"id": "e", "cloudId": "../../other/e.jpg"},
    ]
    assert retro.photo_posts("u1", "2026_49", items) == [retro.Post("u1/2026_49/a", "media/u1/2026_49/a.jpg", 10.0)]


def test_display_name():
    assert retro.display_name({"fullName": "Sam Lee", "username": "sam"}) == "Sam Lee on Retro"
    assert retro.display_name({"username": "sam"}) == "sam on Retro"
    assert retro.display_name(None) == "A friend on Retro"
    assert retro.display_name({"fullName": "x‮y" + "z" * 80}) == "xy" + "z" * 38 + " on Retro"


def test_first_fetch_only_queues_recent_posts(tmp_path):
    path = db_path(tmp_path)
    source = FakeSource({"u1": [post(1, timedelta(days=30)), post(2, timedelta(hours=5))]})
    assert retro.fetch(source, path, NOW) == 1
    assert states(path) == {"u1/2026_49/m1": "skipped", "u1/2026_49/m2": "queued"}
    # Later fetches queue anything new, however old, and never re-queue what was seen
    source._posts["u1"].append(post(3, timedelta(days=10)))
    assert retro.fetch(source, path, NOW) == 1
    assert states(path)["u1/2026_49/m3"] == "queued"
    assert states(path)["u1/2026_49/m1"] == "skipped"


def test_backlog_keeps_the_newest(tmp_path):
    path = db_path(tmp_path)
    source = FakeSource({"u1": [post(n, timedelta(minutes=n)) for n in range(retro.MAX_QUEUED + 5)]})
    retro.fetch(source, path, NOW)
    queued = [k for k, s in states(path).items() if s == "queued"]
    assert len(queued) == retro.MAX_QUEUED
    assert "u1/2026_49/m0" in queued and f"u1/2026_49/m{retro.MAX_QUEUED + 4}" not in queued


def test_night_hours():
    tz = "America/New_York"
    at = lambda h, m=0: datetime(2026, 12, 6, h, m, tzinfo=timezone.utc) + timedelta(hours=5)  # h:m in New York
    assert retro.is_night({}, tz, at(23, 30)) and retro.is_night({}, tz, at(6, 59))
    assert not retro.is_night({}, tz, at(7)) and not retro.is_night({}, tz, at(22, 59))
    assert retro.is_night({"nightStart": "01:00", "nightEnd": "05:00"}, tz, at(3))
    assert not retro.is_night({"nightStart": "01:00", "nightEnd": "05:00"}, tz, at(23, 30))
    # A bad value falls back to the default, and a bad zone to UTC
    assert retro.is_night({"nightStart": "nonsense"}, tz, at(23, 30))
    assert retro.is_night({}, "Not/AZone", datetime(2026, 12, 6, 23, 30, tzinfo=timezone.utc))


def test_delivered_post_reaches_the_frame_named(client, settings, frame_token):
    path = Path(settings.data_dir) / "hub.db"
    source = FakeSource({"u1": [post(1, timedelta(hours=1))]})
    retro.fetch(source, path, NOW)
    start = client.get("/v1/frame/inbox?after=-1", headers=bearer(frame_token)).json()["seq"]
    assert client.portal.call(retro.deliver, source, path, client.app.state.ingest_external) is True
    items = photos_in(client.get(f"/v1/frame/inbox?after={start}", headers=bearer(frame_token)).json()["items"])
    assert len(items) == 1
    assert items[0]["from"] == {"name": "Sam on Retro", "colour": None}
    assert items[0]["source"] == "retro"
    assert client.get(items[0]["url"], headers=bearer(frame_token)).status_code == 200
    assert states(path)["u1/2026_49/m1"] == "shown"
    with db.closing(db.connect(path)) as c:
        row = c.execute("SELECT immich_status, original_path FROM photos").fetchone()
    # Friends' posts never go to the household's Immich album, and no original is kept
    assert row["immich_status"] == "skipped" and row["original_path"] is None
    # Nothing left to deliver
    assert client.portal.call(retro.deliver, source, path, client.app.state.ingest_external) is False


def test_failing_post_is_given_up_after_a_few_tries(client, settings):
    path = Path(settings.data_dir) / "hub.db"
    source = FakeSource({"u1": [post(1, timedelta(hours=1))]}, image=b"not an image at all")
    retro.fetch(source, path, NOW)
    for _ in range(retro.MAX_ATTEMPTS):
        assert client.portal.call(retro.deliver, source, path, client.app.state.ingest_external) is False
    assert states(path)["u1/2026_49/m1"] == "failed"


def test_off_without_a_token(tmp_path):
    called = []
    asyncio.run(retro.worker(Settings(data_dir=tmp_path), db_path(tmp_path), asyncio.Event(), None, dict,
                             source_factory=lambda t: called.append(t)))
    assert called == []


def test_worker_delivers_and_paces(tmp_path):
    path = db_path(tmp_path)
    source = FakeSource({"u1": [post(1, timedelta(hours=2)), post(2, timedelta(hours=1))]})
    got = []
    tokens = []

    async def ingest(data, name):
        got.append(name)

    async def run():
        stop = asyncio.Event()
        settings = Settings(data_dir=tmp_path, retro_refresh_token="rt", frame_tz="UTC")
        task = asyncio.create_task(retro.worker(settings, path, stop, ingest, lambda: {"nightStart": "00:00", "nightEnd": "00:00"},
                                                source_factory=lambda t: tokens.append(t) or source, tick=0.01))
        for _ in range(200):
            if got:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        stop.set()
        await task

    asyncio.run(run())
    # One post per DELIVER_EVERY, oldest first
    assert got == ["Sam on Retro"]
    assert source.downloads == ["media/u1/2026_49/m1.jpg"]
    assert tokens == ["rt"]


def test_worker_holds_posts_at_night(tmp_path):
    path = db_path(tmp_path)
    source = FakeSource({"u1": [post(1, timedelta(hours=1))]})
    got = []

    async def ingest(data, name):
        got.append(name)

    async def run():
        stop = asyncio.Event()
        settings = Settings(data_dir=tmp_path, retro_refresh_token="rt", frame_tz="UTC")
        always_night = {"nightStart": "00:00", "nightEnd": "23:59"}
        task = asyncio.create_task(retro.worker(settings, path, stop, ingest, lambda: always_night,
                                                source_factory=lambda t: source, tick=0.01))
        await asyncio.sleep(0.2)
        stop.set()
        await task

    asyncio.run(run())
    assert got == [] and states(path) == {"u1/2026_49/m1": "queued"}


def test_settings_never_show_the_token(tmp_path):
    assert "secret-rt" not in repr(Settings(data_dir=tmp_path, retro_refresh_token="secret-rt"))
