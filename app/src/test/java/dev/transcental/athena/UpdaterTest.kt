package dev.transcental.athena

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.ByteArrayInputStream
import java.io.File
import java.io.IOException
import java.io.InputStream
import java.security.MessageDigest

class UpdaterTest {
    @get:Rule val tmp = TemporaryFolder()

    private val hub = "https://hub.example"
    private val config = Config.load(File("/nonexistent")).copy(hubUrl = hub, hubToken = "t")

    private fun sha(bytes: ByteArray) = MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it) }

    private fun releaseJson(code: Int, bytes: ByteArray, url: String = "/v1/updates/assets/${sha(bytes)}") =
        JSONObject().put("versionCode", code).put("versionName", "0.3.0-ci.$code")
            .put("sha256", sha(bytes)).put("size", bytes.size).put("url", url).toString()

    /** A fake hub: [release] is the GET /v1/frame/release body (null for 204), [files] what each URL downloads. */
    private class FakeHub {
        var release: String? = null
        var failure: Exception? = null
        val files = HashMap<String, ByteArray>()
        val fetched = ArrayList<Pair<String, String>>()
        val opened = ArrayList<Pair<String, String>>()
        fun fetch(url: String, token: String): String? {
            fetched += url to token
            failure?.let { throw it }
            return release
        }
        fun open(url: String, token: String): InputStream {
            opened += url to token
            return ByteArrayInputStream(files[url] ?: throw HubHttpException(404))
        }
    }

    private var free = 1L shl 40
    private val logged = ArrayList<String>()

    private fun updater(fake: FakeHub, running: Int = 103) =
        Updater(tmp.root, running, fake::fetch, fake::open, freeBytes = { free }, clock = { 5_000L }, log = { m, _ -> logged += m })

    private val dir get() = File(tmp.root, "update")
    private val apk get() = File(dir, "athena.apk")
    private val ready get() = File(dir, "ready")

    /** A fake hub offering [code], whose APK is [bytes]. */
    private fun offering(code: Int, bytes: ByteArray) = FakeHub().apply {
        release = releaseJson(code, bytes)
        files["$hub/v1/updates/assets/${sha(bytes)}"] = bytes
    }

    // ---- Parsing and the decision ----

    @Test fun parsesARelease() {
        val bytes = "apk".toByteArray()
        val r = Release.parse(JSONObject(releaseJson(105, bytes)))
        assertEquals(Release(105, "0.3.0-ci.105", sha(bytes), 3L, "/v1/updates/assets/${sha(bytes)}"), r)
    }

    @Test fun rejectsAnswersItShouldNotActOn() {
        val good = JSONObject(releaseJson(105, "apk".toByteArray()))
        val bad = listOf(
            JSONObject(good.toString()).put("versionCode", 0),
            JSONObject(good.toString()).put("sha256", "ABC"),
            JSONObject(good.toString()).put("sha256", sha("x".toByteArray()).uppercase()),
            JSONObject(good.toString()).put("size", 0),
            JSONObject(good.toString()).put("size", Release.MAX_SIZE + 1),
            JSONObject(good.toString()).put("url", "https://elsewhere.example/athena.apk"),
            JSONObject(good.toString()).put("url", "//elsewhere.example/athena.apk"),
            JSONObject(good.toString()).apply { remove("sha256") },
        )
        for (json in bad) {
            try {
                Release.parse(json)
                fail("accepted $json")
            } catch (e: Exception) {
                // expected: IllegalArgumentException or JSONException
            }
        }
    }

    @Test fun readyMarkerRoundTrips() {
        val m = ReadyMarker(105, "ab".repeat(32))
        assertEquals(m, ReadyMarker.parse(m.format()))
        assertEquals(m, ReadyMarker.parse(m.format() + "\n"))
        assertNull(ReadyMarker.parse(""))
        assertNull(ReadyMarker.parse("105"))
        assertNull(ReadyMarker.parse("x ${"ab".repeat(32)}"))
    }

    @Test fun decides() {
        val r = Release(105, "n", "ab".repeat(32), 10, "/a")
        val marker = ReadyMarker(105, r.sha256)
        assertEquals(UpdateDecision.UP_TO_DATE, Updater.decide(103, null, null, false))
        assertEquals(UpdateDecision.UP_TO_DATE, Updater.decide(105, r, null, false))
        assertEquals(UpdateDecision.UP_TO_DATE, Updater.decide(106, r, marker, true))
        assertEquals(UpdateDecision.DOWNLOAD, Updater.decide(103, r, null, false))
        assertEquals(UpdateDecision.ALREADY_READY, Updater.decide(103, r, marker, true))
        // The marker without its APK, an older marker, or one for a rebuilt APK with the same number
        assertEquals(UpdateDecision.DOWNLOAD, Updater.decide(103, r, marker, false))
        assertEquals(UpdateDecision.DOWNLOAD, Updater.decide(103, r, ReadyMarker(104, r.sha256), true))
        assertEquals(UpdateDecision.DOWNLOAD, Updater.decide(103, r, ReadyMarker(105, "cd".repeat(32)), true))
    }

    // ---- Downloads and files ----

    @Test fun downloadsANewerReleaseAndMarksItReady() {
        val bytes = ByteArray(200_000) { (it * 7).toByte() }
        val fake = offering(105, bytes)
        val u = updater(fake)
        u.check(config)
        assertEquals(listOf("$hub/v1/frame/release" to "t"), fake.fetched)
        assertEquals(listOf("$hub/v1/updates/assets/${sha(bytes)}" to "t"), fake.opened)
        assertTrue(apk.readBytes().contentEquals(bytes))
        assertEquals("105 ${sha(bytes)}", ready.readText())
        assertEquals(setOf("athena.apk", "ready"), dir.list()!!.toSet())
        assertEquals(105, u.newest!!.versionCode)
        assertEquals("105 ready, waiting for the installer", u.state)
        assertNull(u.lastError)
        assertEquals(5_000L, u.lastCheck)
    }

    @Test fun doesNotDownloadTheSameReleaseTwice() {
        val bytes = "apk".toByteArray()
        val fake = offering(105, bytes)
        updater(fake).check(config)
        // Also after a restart
        val u = updater(fake)
        u.check(config)
        u.check(config)
        assertEquals(1, fake.opened.size)
        assertEquals("105 ready, waiting for the installer", u.state)
        assertTrue(apk.exists())
    }

    @Test fun aWrongHashKeepsNothing() {
        val fake = offering(105, "apk".toByteArray())
        fake.files["$hub/v1/updates/assets/${sha("apk".toByteArray())}"] = "evil".toByteArray()
        val u = updater(fake)
        u.check(config)
        assertFalse(apk.exists())
        assertFalse(ready.exists())
        assertEquals(emptyList<String>(), dir.list()!!.toList())
        assertEquals("download of 105 failed", u.state)
        assertNotNull(u.lastError)
    }

    @Test fun aDownloadLongerOrShorterThanAnnouncedFails() {
        for (served in listOf("apk!".toByteArray(), "ap".toByteArray())) {
            val target = File(tmp.root, "x")
            try {
                Updater.copy(ByteArrayInputStream(served), target, 3)
                fail("accepted ${served.size} bytes")
            } catch (e: IOException) {
                // expected
            }
        }
        assertEquals(sha("apk".toByteArray()), Updater.copy(ByteArrayInputStream("apk".toByteArray()), File(tmp.root, "y"), 3))
    }

    @Test fun needsThreeTimesTheSizeFree() {
        val bytes = ByteArray(1000)
        val fake = offering(105, bytes)
        free = 2999
        val u = updater(fake)
        u.check(config)
        assertTrue(fake.opened.isEmpty())
        assertFalse(ready.exists())
        assertTrue(u.lastError!!.startsWith("not enough space"))
        free = 3000
        u.check(config)
        assertTrue(ready.exists())
        assertNull(u.lastError)
    }

    @Test fun aNewerReleaseReplacesTheReadyOne() {
        val old = "old".toByteArray()
        updater(offering(105, old)).check(config)
        val new = "new!".toByteArray()
        updater(offering(106, new)).check(config)
        assertTrue(apk.readBytes().contentEquals(new))
        assertEquals("106 ${sha(new)}", ready.readText())
        assertEquals(setOf("athena.apk", "ready"), dir.list()!!.toSet())
    }

    @Test fun onceInstalledTheFilesGo() {
        val bytes = "apk".toByteArray()
        val fake = offering(105, bytes)
        updater(fake, running = 103).check(config)
        // The installer installed 105 and started it, but couldn't delete the marker
        val u = updater(fake, running = 105)
        u.check(config)
        assertEquals(emptyList<String>(), dir.list()!!.toList())
        assertEquals("up to date", u.state)
        assertEquals(1, fake.opened.size)
    }

    @Test fun staleFilesGoButTheInstallersStay() {
        dir.mkdirs()
        File(dir, "athena.apk.part").writeText("half")
        val u = updater(FakeHub())
        assertFalse(File(dir, "athena.apk.part").exists())
        File(dir, "old.apk").writeText("x")
        File(dir, "failed").writeText("104")
        u.check(config)
        assertEquals(listOf("failed"), dir.list()!!.toList())
        assertEquals("no release on the hub", u.state)
        assertNull(u.newest)
    }

    @Test fun aFailedCheckKeepsWhatItHas() {
        val bytes = "apk".toByteArray()
        val fake = offering(105, bytes)
        val u = updater(fake)
        u.check(config)
        fake.failure = HubHttpException(502, "hub release HTTP 502")
        u.check(config)
        assertEquals(105, u.newest!!.versionCode)
        assertEquals("check failed", u.state)
        assertEquals("hub release HTTP 502", u.lastError)
        assertTrue(ready.exists())
        assertTrue(apk.exists())
        assertEquals(listOf("update check failed"), logged)
    }

    @Test fun aBadAnswerDownloadsNothing() {
        val fake = FakeHub().apply { release = releaseJson(105, "apk".toByteArray(), url = "https://elsewhere.example/a.apk") }
        val u = updater(fake)
        u.check(config)
        assertTrue(fake.opened.isEmpty())
        assertEquals("check failed", u.state)
        assertEquals("release url isn't on the hub", u.lastError)
    }
}
