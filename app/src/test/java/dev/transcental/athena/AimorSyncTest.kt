package dev.transcental.athena

import okhttp3.RequestBody
import okio.Buffer
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.IOException

class AimorSyncTest {
    @get:Rule val tmp = TemporaryFolder()

    private val hubUrl = "https://hub.example"
    private val config = Config.load(File("/nonexistent")).copy(hubUrl = hubUrl, hubToken = "t")

    private fun photo(name: String, content: String, modified: Long): File =
        File(tmp.root, name).apply { writeText(content); setLastModified(modified) }

    /** A fake hub: records each PUT and answers the list with [missing]; [fail] picks uploads to refuse. */
    private class FakeHub(var missing: (List<String>) -> List<String> = { it }) {
        val puts = ArrayList<Pair<String, String>>()
        var fail: (String) -> Exception? = { null }
        fun send(url: String, token: String, body: RequestBody): String {
            val text = Buffer().also { body.writeTo(it) }.readUtf8()
            puts += url to text
            assertEquals("t", token)
            if (url.endsWith("/v1/frame/aimor")) {
                val items = JSONObject(text).getJSONArray("items")
                val listed = (0 until items.length()).map { items.getJSONObject(it).getString("sha1") }
                return JSONObject().put("missing", missing(listed)).toString()
            }
            fail(url)?.let { throw it }
            return """{"sha1": "x"}"""
        }
    }

    private fun sync(fake: FakeHub) = AimorSync(tmp.root, fake::send, clock = { 5_000L }, log = { _, _ -> })

    @Test fun listsJpegsAndPngsNewestFirst() {
        photo("old.jpg", "a", 1_000_000)
        photo("new.PNG", "b", 3_000_000)
        photo("mid.jpeg", "c", 2_000_000)
        photo("notes.txt", "d", 4_000_000)
        photo("empty.jpg", "", 4_000_000)
        File(tmp.root, "dir.jpg").mkdir()
        val names = AimorSync.photoFiles(tmp.root.listFiles()!!.toList()).map { it.name }
        assertEquals(listOf("new.PNG", "mid.jpeg", "old.jpg"), names)
    }

    @Test fun capsTheList() {
        val files = (0 until AimorSync.MAX_PHOTOS + 5).map { photo("p$it.jpg", "x$it", 1_000_000L + it * 1000) }
        val kept = AimorSync.photoFiles(files)
        assertEquals(AimorSync.MAX_PHOTOS, kept.size)
        assertEquals("p${AimorSync.MAX_PHOTOS + 4}.jpg", kept.first().name)
    }

    @Test fun sha1IsLowerCaseHex() {
        val f = photo("a.jpg", "abc", 1_000_000)
        assertEquals("a9993e364706816aba3e25717850c26c9cd0d89d", AimorSync.sha1Of(f))
    }

    @Test fun hashesAreCachedByPathSizeAndTime() {
        val f = photo("a.jpg", "abc", 1_000_000)
        val s = sync(FakeHub())
        assertEquals("a9993e364706816aba3e25717850c26c9cd0d89d", s.scan().single().sha1)
        // Same size and time: the cached hash stands, the file isn't read again
        f.writeText("xyz"); f.setLastModified(1_000_000)
        assertEquals("a9993e364706816aba3e25717850c26c9cd0d89d", s.scan().single().sha1)
        // A new time means a new read
        f.setLastModified(2_000_000)
        assertEquals(AimorSync.sha1Of(f), s.scan().single().sha1)
    }

    @Test fun duplicatesAreOnePhoto() {
        photo("a.jpg", "same", 2_000_000)
        photo("copy.jpg", "same", 1_000_000)
        assertEquals(listOf("a.jpg"), sync(FakeHub()).scan().map { it.file.name })
    }

    @Test fun listBodyAndMissing() {
        val f = photo("a.jpg", "abc", 1_000_000)
        val body = JSONObject(AimorSync.listBody(listOf(AimorSync.Item(f, "a9993e364706816aba3e25717850c26c9cd0d89d"))))
        val item = body.getJSONArray("items").getJSONObject(0)
        assertEquals("a9993e364706816aba3e25717850c26c9cd0d89d", item.getString("sha1"))
        assertEquals("a.jpg", item.getString("name"))
        assertEquals(3L, item.getLong("bytes"))
        assertEquals(listOf("x", "y"), AimorSync.parseMissing("""{"missing": ["x", "y"]}"""))
        assertEquals(emptyList<String>(), AimorSync.parseMissing("{}"))
    }

    @Test fun listsThenUploadsWhatTheHubWants() {
        photo("a.jpg", "a", 2_000_000)
        photo("b.jpg", "b", 1_000_000)
        val b = AimorSync.sha1Of(File(tmp.root, "b.jpg"))
        val fake = FakeHub(missing = { listOf(b) })
        val s = sync(fake)
        s.sync(config)
        assertEquals(listOf("$hubUrl/v1/frame/aimor", "$hubUrl/v1/frame/aimor/$b"), fake.puts.map { it.first })
        assertEquals("b", fake.puts[1].second)
        assertEquals(5_000L, s.lastSync)
        assertEquals(2, s.count)
        assertEquals(1, s.uploaded)
        assertEquals(0, s.waiting)
        assertNull(s.lastError)
    }

    @Test fun aBacklogGoesUpInOneRun() {
        repeat(260) { photo("p$it.jpg", "x$it", 1_000_000L + it * 1000) }
        val fake = FakeHub()
        val s = sync(fake)
        assertFalse(s.sync(config))
        assertEquals(1 + 260, fake.puts.size)
        assertEquals(0, s.waiting)
    }

    @Test fun aRunStopsAtItsTimeBudgetAndAsksToRunAgainSoon() {
        repeat(25) { photo("p$it.jpg", "x$it", 1_000_000L + it * 1000) }
        val fake = FakeHub()
        var now = 0L
        // Each upload takes a minute here: ten fit in the budget
        val s = AimorSync(folder = tmp.root, send = { url, token, body -> now += 60_000; fake.send(url, token, body) },
            clock = { 5_000L }, elapsed = { now }, log = { _, _ -> })
        assertTrue(s.sync(config))
        assertEquals(10, s.uploaded)
        assertEquals(15, s.waiting)
    }

    @Test fun failuresAreRetriedNextRunAndRefusalsAreNot() {
        photo("bad.jpg", "bad", 2_000_000)
        photo("good.jpg", "good", 1_000_000)
        val bad = AimorSync.sha1Of(File(tmp.root, "bad.jpg"))
        val fake = FakeHub()
        val s = sync(fake)

        // The hub is down: nothing more is tried this run
        fake.fail = { HubHttpException(503) }
        s.sync(config)
        assertEquals(2, fake.puts.size)
        assertTrue(s.lastError!!.contains("503"))
        assertEquals(2, s.waiting)

        // Next run: the bad one is refused for good, the good one goes
        fake.puts.clear()
        fake.fail = { url -> if (url.endsWith(bad)) HubHttpException(415) else null }
        s.sync(config)
        assertEquals(3, fake.puts.size)
        assertEquals(1, s.uploaded)
        assertTrue(s.lastError!!.contains("bad.jpg"))

        fake.puts.clear()
        fake.missing = { listOf(bad) }
        s.sync(config)
        assertEquals(listOf("$hubUrl/v1/frame/aimor"), fake.puts.map { it.first })
        assertNull(s.lastError)
    }

    @Test fun aFailedListKeepsTheLastGoodRun() {
        photo("a.jpg", "a", 1_000_000)
        val s = AimorSync(tmp.root, { _, _, _ -> throw IOException("timeout") }, clock = { 5_000L }, log = { _, _ -> })
        s.sync(config)
        assertEquals(0L, s.lastSync)
        assertEquals("list: timeout", s.lastError)
    }

    @Test fun aFolderThatCantBeListedSendsNothing() {
        val fake = FakeHub()
        val s = AimorSync(File(tmp.root, "missing"), fake::send, clock = { 5_000L }, log = { _, _ -> })
        s.sync(config)
        assertTrue(fake.puts.isEmpty())
        assertTrue(s.lastError!!.startsWith("scan: could not list"))
        assertEquals(0L, s.lastSync)
    }

    @Test fun aPhotoThatCantBeReadSendsNothing() {
        photo("a.jpg", "a", 2_000_000)
        val locked = photo("b.jpg", "b", 1_000_000)
        assertTrue(locked.setReadable(false))
        try {
            val fake = FakeHub()
            val s = sync(fake)
            s.sync(config)
            // A list without b would make the hub forget it
            assertTrue(fake.puts.isEmpty())
            assertTrue(s.lastError!!.contains("could not read b.jpg"))
        } finally {
            locked.setReadable(true)
        }
    }

    @Test fun hashesSurviveARestart() {
        val cache = File(tmp.root, "state/aimor-sha1.json")
        val folder = tmp.newFolder("aimor")
        val f = File(folder, "a.jpg").apply { writeText("abc"); setLastModified(1_000_000) }
        val first = AimorSync(folder, FakeHub()::send, cacheFile = cache, log = { _, _ -> })
        assertEquals("a9993e364706816aba3e25717850c26c9cd0d89d", first.scan().single().sha1)
        assertTrue(cache.exists())
        assertTrue(cache.readText().contains("a9993e364706816aba3e25717850c26c9cd0d89d"))

        // A new instance (the app restarted) takes the hash from the file without reading the photo
        f.writeText("xyz"); f.setLastModified(1_000_000)
        val second = AimorSync(folder, FakeHub()::send, cacheFile = cache, log = { _, _ -> })
        assertEquals("a9993e364706816aba3e25717850c26c9cd0d89d", second.scan().single().sha1)

        // Gone files leave the cache
        f.delete()
        assertEquals(emptyList<AimorSync.Item>(), second.scan())
        assertTrue(!cache.readText().contains("a9993e364706816aba3e25717850c26c9cd0d89d"))
    }

    @Test fun aBrokenCacheIsReadAgain() {
        val cache = File(tmp.root, "state/aimor-sha1.json").apply { parentFile!!.mkdirs(); writeText("{not json") }
        val folder = tmp.newFolder("aimor")
        File(folder, "a.jpg").apply { writeText("abc"); setLastModified(1_000_000) }
        val logged = ArrayList<String>()
        val s = AimorSync(folder, FakeHub()::send, cacheFile = cache, log = { m, _ -> logged += m })
        assertEquals("a9993e364706816aba3e25717850c26c9cd0d89d", s.scan().single().sha1)
        assertEquals(listOf("aimor hash cache unreadable"), logged)
        assertTrue(JSONObject(cache.readText()).getJSONArray("items").length() == 1)
    }

    @Test fun aFullHubStopsTheRun() {
        repeat(3) { photo("p$it.jpg", "x$it", 1_000_000L + it * 1000) }
        val fake = FakeHub()
        fake.fail = { HubHttpException(507, "hub aimor HTTP 507") }
        val s = sync(fake)
        s.sync(config)
        assertEquals(2, fake.puts.size)
        assertEquals(3, s.waiting)
        assertTrue(s.lastError!!.contains("507"))
    }

    @Test fun aBacklogGoesUpABatchAMinute() {
        assertTrue(AimorSync.moreSoon(120, 140, null))
        assertFalse(AimorSync.moreSoon(260, 0, null))                // all done
        assertFalse(AimorSync.moreSoon(0, 260, null))                // nothing went up: wait the usual half hour
        assertFalse(AimorSync.moreSoon(120, 140, "upload x: HTTP 507"))
    }
}
