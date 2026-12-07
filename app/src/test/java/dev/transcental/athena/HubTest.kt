package dev.transcental.athena

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.IOException

class HubTest {
    @get:Rule val tmp = TemporaryFolder()

    private val hubA = "https://hub-a.example"
    private val hubB = "https://hub-b.example"
    private val config = Config.load(File("/nonexistent")).copy(hubUrl = hubA, hubToken = "t")

    /** A fake hub: answers with [body], or throws [failure] when it is set. Counts the calls. */
    private class FakeHub(var body: String = """{"slideSeconds": 30}""", var failure: Exception? = null) {
        val urls = ArrayList<String>()
        val tokens = ArrayList<String>()
        fun fetch(url: String, token: String): String {
            urls += url; tokens += token
            failure?.let { throw it }
            return body
        }
    }

    private var now = 1_000L
    private val logged = ArrayList<String>()

    private fun hub(fake: FakeHub, dir: File = tmp.root) =
        Hub(dir, fake::fetch, clock = { now }, log = { m, _ -> logged += m })

    private val file get() = File(tmp.root, "state/frame-settings.json")

    @Test fun fetchesWithTheTokenAndKeepsTheSettings() {
        val fake = FakeHub()
        val h = hub(fake)
        assertNull(h.settingsFor(hubA))
        assertTrue(h.syncSettings(config))
        assertEquals(listOf("$hubA/v1/frame/settings"), fake.urls)
        assertEquals(listOf("t"), fake.tokens)
        assertEquals(30, h.settingsFor(hubA)!!.getInt("slideSeconds"))
        assertEquals(1_000L, h.settingsAt)
        assertFalse(h.settingsCached)
        assertNull(h.settingsError)
    }

    @Test fun keepsTheLastGoodCopyWhenTheHubFails() {
        val fake = FakeHub()
        val h = hub(fake)
        h.syncSettings(config)
        for (failure in listOf(IOException("timeout"), HubHttpException(500), HubHttpException(403))) {
            fake.failure = failure
            now += 300_000
            assertFalse(h.syncSettings(config))
            assertEquals(30, h.settingsFor(hubA)!!.getInt("slideSeconds"))
            assertEquals(1_000L, h.settingsAt)
            assertNotNull(h.settingsError)
            assertTrue(file.exists())
        }
        assertEquals("hub settings HTTP 403", h.settingsError)
    }

    @Test fun badJsonFromTheHubKeepsTheLastGoodCopy() {
        val fake = FakeHub()
        val h = hub(fake)
        h.syncSettings(config)
        fake.body = "<html>proxy error</html>"
        assertFalse(h.syncSettings(config))
        assertEquals(30, h.settingsFor(hubA)!!.getInt("slideSeconds"))
    }

    @Test fun aRejectedTokenDropsTheSettings() {
        val fake = FakeHub()
        val h = hub(fake)
        h.syncSettings(config)
        fake.failure = HubHttpException(401)
        assertTrue(h.syncSettings(config))
        assertNull(h.settingsFor(hubA))
        assertFalse(file.exists())
        assertNull(hub(FakeHub()).settingsFor(hubA))
        // Nothing left to drop, so nothing changes
        assertFalse(h.syncSettings(config))
    }

    @Test fun loadsTheSavedCopyAtStart() {
        now = 5_000L
        hub(FakeHub()).syncSettings(config)
        val restarted = hub(FakeHub(failure = IOException("no network")))
        assertEquals(30, restarted.settingsFor(hubA)!!.getInt("slideSeconds"))
        assertEquals(5_000L, restarted.settingsAt)
        assertTrue(restarted.settingsCached)
        // The hub still unreachable: the saved copy stays in force and stays marked as saved
        assertFalse(restarted.syncSettings(config))
        assertTrue(restarted.settingsCached)
        assertEquals(30, restarted.settingsFor(hubA)!!.getInt("slideSeconds"))
    }

    @Test fun reachingTheHubClearsTheCachedFlag() {
        hub(FakeHub()).syncSettings(config)
        now = 9_000L
        val restarted = hub(FakeHub())
        assertTrue(restarted.settingsCached)
        assertFalse(restarted.syncSettings(config))
        assertFalse(restarted.settingsCached)
        assertEquals(9_000L, restarted.settingsAt)
    }

    @Test fun writesOnlyWhenTheSettingsChange() {
        val fake = FakeHub()
        val h = hub(fake)
        assertTrue(h.syncSettings(config))
        val first = file.readText()
        file.setLastModified(0)
        now += 300_000
        assertFalse(h.syncSettings(config))
        assertEquals(0L, file.lastModified())
        assertEquals(first, file.readText())

        fake.body = """{"slideSeconds": 60}"""
        now += 300_000
        assertTrue(h.syncSettings(config))
        assertEquals(60, JSONObject(file.readText()).getJSONObject("settings").getInt("slideSeconds"))
        assertFalse(File(file.path + ".tmp").exists())
    }

    @Test fun aCorruptSavedFileIsIgnored() {
        file.parentFile!!.mkdirs()
        for (junk in listOf("", "{\"hubUrl\": \"$hubA\", \"settings\": {\"slideSe", "[]", "{\"hubUrl\": \"$hubA\"}")) {
            file.writeText(junk)
            val h = hub(FakeHub())
            assertNull(junk, h.settingsFor(hubA))
            assertFalse(h.settingsCached)
            assertTrue(h.syncSettings(config))
            assertEquals(30, h.settingsFor(hubA)!!.getInt("slideSeconds"))
        }
        assertTrue(logged.contains("saved frame settings unreadable"))
    }

    @Test fun aLeftoverTempFileIsIgnoredAndRemoved() {
        hub(FakeHub()).syncSettings(config)
        val leftover = File(file.path + ".tmp").apply { writeText("{\"hubUrl\": \"$hubA\", \"sett") }
        val h = hub(FakeHub())
        assertEquals(30, h.settingsFor(hubA)!!.getInt("slideSeconds"))
        assertFalse(leftover.exists())
    }

    @Test fun settingsFromAnotherHubDoNotApply() {
        hub(FakeHub()).syncSettings(config)
        val restarted = hub(FakeHub(failure = IOException("no network")))
        assertNull(restarted.settingsFor(hubB))
        assertNull(restarted.settingsFor(""))
        // The new hub answers: its settings replace the old hub's, on disk too
        val moved = config.copy(hubUrl = hubB)
        val fake = FakeHub(body = """{"slideSeconds": 30}""")
        val h = hub(fake)
        assertTrue(h.syncSettings(moved))
        assertEquals(listOf("$hubB/v1/frame/settings"), fake.urls)
        assertNull(h.settingsFor(hubA))
        assertEquals(30, h.settingsFor(hubB)!!.getInt("slideSeconds"))
        assertEquals(hubB, JSONObject(file.readText()).getString("hubUrl"))
    }

    @Test fun aRejectionFromAnotherHubKeepsNothingAndDropsNothing() {
        hub(FakeHub()).syncSettings(config)
        val h = hub(FakeHub(failure = HubHttpException(401)))
        assertFalse(h.syncSettings(config.copy(hubUrl = hubB)))
        assertNull(h.settingsFor(hubB))
        assertTrue(file.exists())
    }

    @Test fun copiesSavedBeforeTheHubWasRecordedAreIgnored() {
        file.parentFile!!.mkdirs()
        file.writeText("""{"fetchedAt": 5, "settings": {"slideSeconds": 30}}""")
        val h = hub(FakeHub())
        assertNull(h.settingsFor(hubA))
        assertFalse(h.settingsCached)
    }

    @Test fun calendarFailuresKeepTheLastEvents() {
        val fake = FakeHub(body = """
            {"people": [{"id": 1, "name": "Sam", "colour": "#6CCB8F"}],
             "events": [{"person": 1, "start": {"date": "2026-12-05"}, "end": {"date": "2026-12-06"}, "title": "Bins"}]}
        """)
        val h = hub(fake)
        h.syncCalendar(config)
        assertTrue(fake.urls.single().startsWith("$hubA/v1/frame/calendar?start="))
        assertEquals(listOf("Bins"), h.events.map { it.title })
        assertEquals(1, h.calendarPeople)
        assertEquals(1_000L, h.calendarSync)
        fake.failure = HubHttpException(502)
        now = 2_000L
        h.syncCalendar(config)
        assertEquals(listOf("Bins"), h.events.map { it.title })
        assertEquals(1_000L, h.calendarSync)
        assertEquals("hub calendar HTTP 502", h.calendarError)
    }

    @Test fun durableWriteReplacesTheFileWhole() {
        val f = File(tmp.root, "x.json")
        f.writeText("old")
        writeDurably(f, "new")
        assertEquals("new", f.readText())
        assertFalse(File(f.path + ".tmp").exists())
    }

    @Test fun aFailedDurableWriteLeavesTheOldFile() {
        val f = File(tmp.root, "y.json")
        f.writeText("old")
        // A directory where the temp file goes makes the write fail before the rename
        File(f.path + ".tmp").mkdirs()
        try {
            writeDurably(f, "new")
            throw AssertionError("expected an IOException")
        } catch (_: IOException) {
        }
        assertEquals("old", f.readText())
    }

    @Test fun feedbackNewsIsPerHubAndDroppedWhenTheHubRejectsTheFrame() {
        val fake = FakeHub(body = """{"items": []}""")
        val hub = hub(fake)
        assertNull(hub.syncFeedback(config))
        fake.body = """{"items": [{"id": "a", "status": "received", "note": null}]}"""
        assertEquals("New feedback received", hub.syncFeedback(config))
        assertNull(hub.syncFeedback(config))
        assertEquals("$hubA/v1/frame/feedback", fake.urls.last())
        // Another hub's items are all old news at first
        fake.body = """{"items": [{"id": "b", "status": "building", "note": "x"}]}"""
        assertNull(hub.syncFeedback(config.copy(hubUrl = hubB)))
        // A hiccup or an older hub keeps the list; a rejected token drops it
        fake.failure = HubHttpException(404)
        assertNull(hub.syncFeedback(config.copy(hubUrl = hubB)))
        assertEquals(1, hub.feedback?.size)
        assertTrue(logged.isEmpty())
        fake.failure = HubHttpException(401)
        assertNull(hub.syncFeedback(config.copy(hubUrl = hubB)))
        assertNull(hub.feedback)
    }
}
