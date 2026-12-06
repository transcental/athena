import asyncio
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import bearer, jpeg_bytes, photos_in

from athena_hub import db, immich, retro, retro_child
from athena_hub.config import Settings

NOW = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)


class FakeSource:
    def __init__(self, posts=None, image=None, name="Sam on Retro"):
        self.posts = posts or []
        self._image = image if image is not None else jpeg_bytes((800, 600))
        self.name = name
        self.downloads = []
        self.fetch_error = None

    async def fetch(self):
        if self.fetch_error:
            raise self.fetch_error
        return [(p, self.name) for p in self.posts]

    async def image(self, storage_path):
        self.downloads.append(storage_path)
        if isinstance(self._image, Exception):
            raise self._image
        return self._image


def post(n, age: timedelta, uid="u1", at=NOW):
    return retro.Post(f"{uid}/2026_49/m{n}", f"media/{uid}/2026_49/m{n}.jpg", (at - age).timestamp())


def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "hub.db"
    db.migrate(path)
    return path


def states(path):
    with db.closing(db.connect(path)) as c:
        return dict(c.execute("SELECT key, state FROM retro_posts").fetchall())


# ---- Pure helpers ----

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


def test_night_hours():
    tz = "America/New_York"
    at = lambda h, m=0: datetime(2026, 12, 6, h, m, tzinfo=timezone.utc) + timedelta(hours=5)  # h:m in New York
    assert retro.is_night({}, tz, at(23, 30)) and retro.is_night({}, tz, at(6, 59))
    assert not retro.is_night({}, tz, at(7)) and not retro.is_night({}, tz, at(22, 59))
    assert retro.is_night({"nightStart": "01:00", "nightEnd": "05:00"}, tz, at(3))
    assert not retro.is_night({"nightStart": "01:00", "nightEnd": "05:00"}, tz, at(23, 30))
    assert retro.is_night({"nightStart": "nonsense"}, tz, at(23, 30))
    assert retro.is_night({}, "Not/AZone", datetime(2026, 12, 6, 23, 30, tzinfo=timezone.utc))


# ---- Queue ----

def test_first_fetch_only_queues_recent_posts(tmp_path):
    path = db_path(tmp_path)
    source = FakeSource([post(1, timedelta(days=30)), post(2, timedelta(hours=5))])
    found = asyncio.run(source.fetch())
    assert retro.queue_posts(path, found, NOW) == 1
    assert states(path) == {"u1/2026_49/m1": "skipped", "u1/2026_49/m2": "queued"}
    # Later fetches queue anything new, however old, and never re-queue what was seen
    source.posts.append(post(3, timedelta(days=10)))
    assert retro.queue_posts(path, asyncio.run(source.fetch()), NOW) == 1
    assert states(path)["u1/2026_49/m3"] == "queued"
    assert states(path)["u1/2026_49/m1"] == "skipped"


def test_first_run_is_remembered_even_when_old_rows_are_pruned(tmp_path):
    path = db_path(tmp_path)
    retro.queue_posts(path, [(post(1, timedelta(days=1)), "Sam on Retro")], NOW)
    later = NOW + timedelta(days=90)
    with db.closing(db.connect(path)) as c:
        c.execute("UPDATE retro_posts SET state = 'shown'")
    # Old seen rows go...
    retro.queue_posts(path, [], later)
    assert states(path) == {}
    # ...but a week-old post that turns up later is still news, not a "first run" to skip
    retro.queue_posts(path, [(post(2, timedelta(days=7), at=later), "Sam on Retro")], later)
    assert states(path) == {"u1/2026_49/m2": "queued"}


def test_a_quiet_friends_old_posts_are_never_shown_again_and_again(tmp_path):
    path = db_path(tmp_path)
    # Their latest posts are months old, so every fetch lists the same ones
    old = [(post(1, timedelta(days=70)), "Sam on Retro"), (post(2, timedelta(days=20)), "Sam on Retro")]
    retro.queue_posts(path, [(post(9, timedelta(hours=1), uid="u2"), "Alex on Retro")], NOW)  # not the first run
    for day in range(0, 200, 1):
        at = NOW + timedelta(days=day)
        assert retro.queue_posts(path, old, at) == 0
    assert {k: v for k, v in states(path).items() if k.startswith("u1/")} == {"u1/2026_49/m1": "skipped", "u1/2026_49/m2": "skipped"}


def test_a_post_still_listed_is_remembered_past_the_pruning_age(tmp_path, monkeypatch):
    # Take the staleness rule out of the way, so only seen_at keeps it from being queued again
    monkeypatch.setattr(retro, "STALE", timedelta(days=3650))
    path = db_path(tmp_path)
    retro.queue_posts(path, [(post(1, timedelta(days=1)), "Sam on Retro")], NOW)
    with db.closing(db.connect(path)) as c:
        c.execute("UPDATE retro_posts SET state = 'shown'")
    for day in range(10, 200, 10):
        assert retro.queue_posts(path, [(post(1, timedelta(days=1)), "Sam on Retro")], NOW + timedelta(days=day)) == 0
    assert states(path) == {"u1/2026_49/m1": "shown"}


def test_a_post_without_a_time_is_shown_once(tmp_path):
    path = db_path(tmp_path)
    retro.queue_posts(path, [(post(9, timedelta(hours=1), uid="u2"), "Alex on Retro")], NOW)  # not the first run
    timeless = retro.Post("u1/w/m", "media/u1/w/m.jpg", 0.0)
    assert retro.queue_posts(path, [(timeless, "Sam on Retro")], NOW) == 1
    with db.closing(db.connect(path)) as c:
        c.execute("UPDATE retro_posts SET state = 'shown' WHERE key = 'u1/w/m'")
    for day in (1, 30, 90):
        assert retro.queue_posts(path, [(timeless, "Sam on Retro")], NOW + timedelta(days=day)) == 0


def test_millisecond_timestamps_are_read_as_seconds():
    [p] = retro.photo_posts("u1", "w", [{"id": "a", "cloudId": "a.jpg", "uploadedAt": 1_765_000_000_000}])
    assert p.posted_at == 1_765_000_000.0


def test_backlog_keeps_the_newest(tmp_path):
    path = db_path(tmp_path)
    found = [(post(n, timedelta(minutes=n)), "Sam on Retro") for n in range(retro.MAX_QUEUED + 5)]
    retro.queue_posts(path, found, NOW)
    queued = [k for k, s in states(path).items() if s == "queued"]
    assert len(queued) == retro.MAX_QUEUED
    assert "u1/2026_49/m0" in queued and f"u1/2026_49/m{retro.MAX_QUEUED + 4}" not in queued


# ---- Delivery through the real app ----

def test_delivered_post_reaches_the_frame_named(client, settings, frame_token):
    path = Path(settings.data_dir) / "hub.db"
    source = FakeSource([post(1, timedelta(hours=1))])
    retro.queue_posts(path, asyncio.run(source.fetch()), NOW)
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
    assert client.portal.call(retro.deliver, source, path, client.app.state.ingest_external) is None


def test_unreadable_photo_is_given_up_after_a_few_tries(client, settings):
    path = Path(settings.data_dir) / "hub.db"
    source = FakeSource([post(1, timedelta(hours=1))], image=b"\xff\xd8\xff not really a jpeg")
    retro.queue_posts(path, asyncio.run(source.fetch()), NOW)
    for _ in range(retro.MAX_ATTEMPTS):
        assert client.portal.call(retro.deliver, source, path, client.app.state.ingest_external) is False
    assert states(path)["u1/2026_49/m1"] == "failed"


def test_a_gone_photo_is_given_up_and_the_queue_moves_on(client, settings):
    path = Path(settings.data_dir) / "hub.db"
    source = FakeSource([post(1, timedelta(hours=2)), post(2, timedelta(hours=1))])
    retro.queue_posts(path, asyncio.run(source.fetch()), NOW)

    async def image(storage_path):
        if storage_path.endswith("m1.jpg"):
            raise retro.PostUnavailable("unavailable")
        return jpeg_bytes((800, 600))

    source.image = image
    for _ in range(retro.MAX_ATTEMPTS):
        assert client.portal.call(retro.deliver, source, path, client.app.state.ingest_external) is False
    assert client.portal.call(retro.deliver, source, path, client.app.state.ingest_external) is True
    assert states(path) == {"u1/2026_49/m1": "failed", "u1/2026_49/m2": "shown"}


def test_a_post_retro_still_lists_but_wont_serve_is_retros_trouble(client, settings):
    path = Path(settings.data_dir) / "hub.db"
    source = FakeSource([post(1, timedelta(hours=2)), post(2, timedelta(hours=1))], image=retro.PostUnavailable("unavailable"))
    retro.queue_posts(path, asyncio.run(source.fetch()), NOW)
    listed = {"u1/2026_49/m1", "u1/2026_49/m2"}
    for _ in range(retro.MAX_ATTEMPTS + 3):
        with pytest.raises(retro.SourceError):
            client.portal.call(retro.deliver, source, path, client.app.state.ingest_external, listed)
    assert set(states(path).values()) == {"queued"}
    # Once the next fetch no longer lists it, it's gone for real and the queue moves on
    listed.discard("u1/2026_49/m1")
    for _ in range(retro.MAX_ATTEMPTS):
        assert client.portal.call(retro.deliver, source, path, client.app.state.ingest_external, listed) is False
    assert states(path) == {"u1/2026_49/m1": "failed", "u1/2026_49/m2": "queued"}


def test_a_listed_post_refused_for_hours_stops_holding_up_the_queue(client, settings, monkeypatch):
    path = Path(settings.data_dir) / "hub.db"
    source = FakeSource([post(1, timedelta(hours=1))], image=retro.PostUnavailable("unavailable"))
    retro.queue_posts(path, asyncio.run(source.fetch()), NOW)
    listed, refused = {"u1/2026_49/m1"}, {}
    with pytest.raises(retro.SourceError):
        client.portal.call(retro.deliver, source, path, client.app.state.ingest_external, listed, refused)
    refused["u1/2026_49/m1"] -= retro.REFUSED_FOR
    for _ in range(retro.MAX_ATTEMPTS):
        assert client.portal.call(retro.deliver, source, path, client.app.state.ingest_external, listed, refused) is False
    assert states(path) == {"u1/2026_49/m1": "failed"}


def test_a_delivery_clears_earlier_refusals(client, settings):
    path = Path(settings.data_dir) / "hub.db"
    source = FakeSource([post(1, timedelta(hours=1))])
    retro.queue_posts(path, asyncio.run(source.fetch()), NOW)
    refused = {"u1/2026_49/m0": NOW - timedelta(hours=7)}
    assert client.portal.call(retro.deliver, source, path, client.app.state.ingest_external, {"u1/2026_49/m1"}, refused) is True
    assert refused == {}


def test_a_too_large_photo_counts_even_if_listed(client, settings):
    path = Path(settings.data_dir) / "hub.db"
    source = FakeSource([post(1, timedelta(hours=1))], image=retro.PostTooLarge("too large"))
    retro.queue_posts(path, asyncio.run(source.fetch()), NOW)
    for _ in range(retro.MAX_ATTEMPTS):
        assert client.portal.call(retro.deliver, source, path, client.app.state.ingest_external, {"u1/2026_49/m1"}) is False
    assert states(path) == {"u1/2026_49/m1": "failed"}


def test_retro_trouble_never_costs_a_post(client, settings):
    path = Path(settings.data_dir) / "hub.db"
    source = FakeSource([post(1, timedelta(hours=1))], image=retro.SourceError("timeout"))
    retro.queue_posts(path, asyncio.run(source.fetch()), NOW)
    for _ in range(retro.MAX_ATTEMPTS + 2):
        with pytest.raises(retro.SourceError):
            client.portal.call(retro.deliver, source, path, client.app.state.ingest_external)
    assert states(path)["u1/2026_49/m1"] == "queued"


@pytest.mark.parametrize("retro_rows", [3, immich.KEEP_RETRO_DISPLAY + 3])
def test_retro_display_copies_dont_push_out_household_ones(tmp_path, retro_rows):
    settings = Settings(data_dir=tmp_path, keep_display=2)
    path = db_path(tmp_path)
    old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    with db.closing(db.connect(path)) as c:
        for seq, source in enumerate(["app", "app"] + ["retro"] * retro_rows):
            f = tmp_path / f"{seq}.jpg"
            f.write_bytes(b"x")
            c.execute("INSERT INTO photos (id, seq, sha1, client_id, source, mime, bytes, received_at, display_path, immich_status)"
                      " VALUES (?,?,'s','c',?,'image/jpeg',1,?,?,'skipped')",
                      (f"p{seq}", seq, source, old if seq == 2 else datetime.now(timezone.utc).isoformat(), str(f)))
    immich.cleanup(settings, path)
    with db.closing(db.connect(path)) as c:
        kept = {r["id"]: r["source"] for r in c.execute("SELECT id, source FROM photos WHERE display_path IS NOT NULL")}
    assert [k for k, s in kept.items() if s == "app"] == ["p0", "p1"]
    retro_kept = [k for k, s in kept.items() if s == "retro"]
    # The day-old rule (p2 is two days old) and the newest-10 cap each apply on their own
    assert "p2" not in retro_kept
    assert len(retro_kept) == min(retro_rows - 1, immich.KEEP_RETRO_DISPLAY)


# ---- Worker ----

async def run_worker(tmp_path, source, frame=None, until=None, seconds=0.3):
    got = []

    async def ingest(data, name):
        got.append(name)

    stop = asyncio.Event()
    settings = Settings(data_dir=tmp_path, retro_refresh_token="rt", frame_tz="UTC")
    task = asyncio.create_task(retro.worker(settings, db_path(tmp_path), stop, ingest,
                                            lambda: frame if frame is not None else {"nightStart": "00:00", "nightEnd": "00:00"},
                                            source_factory=lambda t, s: source, tick=0.01))
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and not (until and until(got)):
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, 5)
    return got


def test_off_without_a_token(tmp_path):
    made = []
    asyncio.run(retro.worker(Settings(data_dir=tmp_path), db_path(tmp_path), asyncio.Event(), None, dict,
                             source_factory=lambda t, s: made.append(t)))
    assert made == []


def test_worker_delivers_one_at_a_time_oldest_first(tmp_path):
    source = FakeSource([post(1, timedelta(hours=2), at=datetime.now(timezone.utc)),
                         post(2, timedelta(hours=1), at=datetime.now(timezone.utc))])
    got = asyncio.run(run_worker(tmp_path, source, until=bool))
    assert got == ["Sam on Retro"]
    assert source.downloads == ["media/u1/2026_49/m1.jpg"]


def test_worker_holds_posts_at_night(tmp_path):
    source = FakeSource([post(1, timedelta(hours=1), at=datetime.now(timezone.utc))])
    got = asyncio.run(run_worker(tmp_path, source, frame={"nightStart": "00:00", "nightEnd": "23:59"}))
    assert got == [] and states(tmp_path / "hub.db") == {"u1/2026_49/m1": "queued"}


def test_worker_alerts_once_after_repeated_failures(tmp_path, monkeypatch):
    alerts = []

    async def fake_alert(settings, title, message):
        alerts.append(title)

    monkeypatch.setattr(retro, "alert", fake_alert)
    monkeypatch.setattr(retro, "RETRY_EVERY", timedelta(0))
    monkeypatch.setattr(retro, "ALERT_AFTER", timedelta(seconds=0.1))
    source = FakeSource()
    source.fetch_error = retro.SourceError("exit 1")
    asyncio.run(run_worker(tmp_path, source, seconds=0.3))
    assert alerts == ["athena: Retro not working"]


# ---- Child process ----

def test_child_source_reads_the_childs_answer(tmp_path):
    answer = {"posts": [{"key": "u1/w/m", "storagePath": "media/u1/w/m.jpg", "postedAt": 5.0, "name": "Sam on Retro"}]}
    script = f"import sys, json; sys.stdout.write({json.dumps(json.dumps(answer))})"
    source = retro.ChildSource("rt", asyncio.Event(), command=[sys.executable, "-c", script])
    assert asyncio.run(source.fetch()) == [(retro.Post("u1/w/m", "media/u1/w/m.jpg", 5.0), "Sam on Retro")]


def test_child_source_gets_only_the_token(tmp_path, monkeypatch):
    monkeypatch.setenv("ATHENA_SIGNAL_TOKEN", "household-secret")
    script = "import os, sys, json; sys.stdout.write(json.dumps({'posts': [], 'env': sorted(os.environ)}))"
    source = retro.ChildSource("rt", asyncio.Event(), command=[sys.executable, "-c", script])

    async def env():
        return json.loads(await source._run([], 30))["env"]

    names = asyncio.run(env())
    assert "ATHENA_RETRO_REFRESH_TOKEN" in names and "ATHENA_SIGNAL_TOKEN" not in names


@pytest.mark.parametrize("script, error", [("import sys; sys.exit(1)", "exit 1"), ("print('not json')", "bad output")])
def test_child_source_failures(script, error):
    source = retro.ChildSource("rt", asyncio.Event(), command=[sys.executable, "-c", script])
    with pytest.raises(retro.SourceError, match=error):
        asyncio.run(source.fetch())


def test_a_stuck_child_is_killed_when_the_hub_stops():
    async def run():
        stop = asyncio.Event()
        source = retro.ChildSource("rt", stop, command=[sys.executable, "-c", "import time; time.sleep(60)"])
        task = asyncio.create_task(source.fetch())
        await asyncio.sleep(0.5)
        started = time.monotonic()
        stop.set()
        with pytest.raises(retro.SourceError, match="stopped"):
            await task
        return time.monotonic() - started

    assert asyncio.run(run()) < 5


def test_child_exit_code_for_a_too_large_photo():
    source = retro.ChildSource("rt", asyncio.Event(), command=[sys.executable, "-c", f"import sys; sys.exit({retro.EXIT_TOO_LARGE})"])
    with pytest.raises(retro.PostTooLarge):
        asyncio.run(source.image("media/u1/w/m.jpg"))


def test_worker_passes_the_latest_listing_to_delivery(tmp_path, monkeypatch):
    # Many delivery tries within the test
    monkeypatch.setattr(retro, "RETRY_EVERY", timedelta(0))
    monkeypatch.setattr(retro, "DELIVER_EVERY", timedelta(0))
    source = FakeSource([post(1, timedelta(hours=1), at=datetime.now(timezone.utc))], image=retro.PostUnavailable("unavailable"))
    asyncio.run(run_worker(tmp_path, source, seconds=0.3))
    # Still listed, so Retro's trouble: never given up
    assert states(tmp_path / "hub.db") == {"u1/2026_49/m1": "queued"}


def test_child_exit_code_for_a_gone_photo():
    source = retro.ChildSource("rt", asyncio.Event(), command=[sys.executable, "-c", f"import sys; sys.exit({retro.EXIT_UNAVAILABLE})"])
    with pytest.raises(retro.PostUnavailable):
        asyncio.run(source.image("media/u1/w/m.jpg"))


def test_a_cancelled_call_kills_its_child(tmp_path):
    marker = tmp_path / "alive"
    script = f"import time, pathlib; time.sleep(1.5); pathlib.Path({str(marker)!r}).write_text('still here')"

    async def run():
        source = retro.ChildSource("rt", asyncio.Event(), command=[sys.executable, "-c", script])
        task = asyncio.create_task(source.fetch())
        await asyncio.sleep(0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(2)

    asyncio.run(run())
    assert not marker.exists()


def test_a_stuck_child_times_out(monkeypatch):
    monkeypatch.setattr(retro, "FETCH_TIMEOUT", 0.5)
    source = retro.ChildSource("rt", asyncio.Event(), command=[sys.executable, "-c", "import time; time.sleep(60)"])
    with pytest.raises(retro.SourceError, match="timeout"):
        asyncio.run(source.fetch())


def test_child_fetch_reads_only_keyed_friends():
    class FakeRetro:
        def get_friend_statuses(self, filter):
            assert filter == ("hasReceivedKey", "==", True)
            return [{"id": "u1", "status": "accepted"}, {"id": "u2", "status": "outboundRequestPending"}]

        def get_user(self, uid):
            return {"fullName": "Sam"}

        def profile_weeks(self, uid):
            assert uid == "u1"
            return ["2026_47", "2026_49", "2026_48"]

        def get_week_media(self, uid, week):
            return [{"id": f"m{week}", "cloudId": f"{week}.jpg", "uploadedAt": 1.0}]

    posts = retro_child.fetch(FakeRetro(), lambda *a: a)
    assert [p["key"] for p in posts] == ["u1/2026_48/m2026_48", "u1/2026_49/m2026_49"]
    assert {p["name"] for p in posts} == {"Sam on Retro"}


def test_child_refuses_odd_requests(monkeypatch):
    monkeypatch.delenv("ATHENA_RETRO_REFRESH_TOKEN", raising=False)
    assert retro_child.main(["fetch"]) == 2
    monkeypatch.setenv("ATHENA_RETRO_REFRESH_TOKEN", "rt")
    assert retro_child.main(["delete"]) == 2
    assert retro_child.main(["image"]) == 2
    assert retro_child.main(["image", "users/u1/private.json"]) == 2
    assert retro_child.main(["image", "media/../users/x"]) == 2


def test_settings_never_show_the_token(tmp_path):
    assert "secret-rt" not in repr(Settings(data_dir=tmp_path, retro_refresh_token="secret-rt"))
