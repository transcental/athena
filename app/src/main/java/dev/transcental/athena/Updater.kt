package dev.transcental.athena

import android.util.Log
import okhttp3.Request
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.io.InputStream
import java.security.MessageDigest
import java.util.concurrent.TimeUnit

/** A release CI published to athena-hub (GET /v1/frame/release). [path] is relative to the hub. */
data class Release(val versionCode: Int, val versionName: String, val sha256: String, val size: Long, val path: String) {
    companion object {
        /** The hub limits update files to 50 MB; anything bigger is a bad answer. */
        const val MAX_SIZE = 100L * 1024 * 1024
        private val HEX = Regex("^[0-9a-f]{64}$")

        /** Throws IllegalArgumentException for an answer the frame shouldn't act on. */
        fun parse(json: JSONObject): Release {
            val r = Release(
                versionCode = json.getInt("versionCode"),
                versionName = json.optString("versionName"),
                sha256 = json.getString("sha256"),
                size = json.getLong("size"),
                path = json.getString("url"),
            )
            require(r.versionCode > 0) { "bad versionCode ${r.versionCode}" }
            require(HEX.matches(r.sha256)) { "bad sha256" }
            require(r.size in 1..MAX_SIZE) { "bad size ${r.size}" }
            // Only the hub itself: the download carries the frame's token
            require(r.path.startsWith("/") && !r.path.startsWith("//")) { "release url isn't on the hub" }
            return r
        }
    }
}

/** files/update/ready: "<versionCode> <sha256>", the APK the root installer should install. */
data class ReadyMarker(val versionCode: Int, val sha256: String) {
    fun format() = "$versionCode $sha256"

    companion object {
        fun parse(text: String): ReadyMarker? {
            val parts = text.trim().split(" ")
            if (parts.size != 2) return null
            val code = parts[0].toIntOrNull() ?: return null
            return ReadyMarker(code, parts[1])
        }
    }
}

enum class UpdateDecision { UP_TO_DATE, ALREADY_READY, DOWNLOAD }

/**
 * Self-update, the frame's half. CI publishes every release build of this app to athena-hub; [check] (every
 * 30 minutes) asks the hub for the newest and, when it is newer than the running build, downloads it to
 * files/update/athena.apk, checks its SHA-256, then writes files/update/ready. A root script on the frame (not
 * in this repo) watches for that file, installs the APK with `pm install -r` and starts the app again. Android
 * refuses an APK signed with another key or with a lower versionCode, so the hub can't install anything the
 * release key didn't sign.
 *
 * At most one APK is kept. [fetch] does an authenticated GET and returns the body, or null for 204, throwing
 * [HubHttpException] on a non-2xx answer; [open] starts a download the same way. Tests swap them (and
 * [freeBytes], [clock] and [log]) for fakes.
 */
class Updater(
    dir: File,
    private val running: Int = BuildConfig.VERSION_CODE,
    private val fetch: (url: String, token: String) -> String? = ::httpGet,
    private val open: (url: String, token: String) -> InputStream = ::httpOpen,
    private val freeBytes: (File) -> Long = { it.usableSpace },
    private val clock: () -> Long = System::currentTimeMillis,
    private val log: (String, Throwable) -> Unit = { m, e -> Log.w(TAG, m, e) },
) {
    private val dir = File(dir, "update").apply { mkdirs() }
    private val apk = File(this.dir, APK)
    private val part = File(this.dir, "$APK.part")
    private val ready = File(this.dir, READY)

    /** The newest release the hub has named, kept when a later check fails. */
    @Volatile var newest: Release? = null; private set
    @Volatile var state = "not checked yet"; private set
    @Volatile var lastError: String? = null; private set
    /** Wall-clock ms of the last check. */
    @Volatile var lastCheck = 0L; private set

    init {
        // Left by a download that a crash or power cut interrupted
        part.delete()
        File(ready.path + ".tmp").delete()
    }

    fun check(config: Config) {
        lastCheck = clock()
        var stage = "check"
        try {
            val body = fetch("${config.hubUrl}/v1/frame/release", config.hubToken)
            val release = body?.let { Release.parse(JSONObject(it)) }
            newest = release
            when (decide(running, release, readMarker(), apk.isFile)) {
                UpdateDecision.UP_TO_DATE -> {
                    clear(keepApk = false)
                    state = if (release == null) "no release on the hub" else "up to date"
                }
                UpdateDecision.ALREADY_READY -> {
                    clear(keepApk = true)
                    state = "${release!!.versionCode} ready, waiting for the installer"
                }
                UpdateDecision.DOWNLOAD -> {
                    stage = "download of ${release!!.versionCode}"
                    download(config, release)
                    state = "${release.versionCode} ready, waiting for the installer"
                }
            }
            lastError = null
        } catch (e: InterruptedException) {
            Thread.currentThread().interrupt()
        } catch (e: Exception) {
            log("update $stage failed", e)
            state = "$stage failed"
            lastError = e.message ?: e.javaClass.simpleName
        }
    }

    private fun download(config: Config, release: Release) {
        state = "downloading ${release.versionCode}"
        // The installer must never see a marker for an APK that is being replaced
        ready.delete()
        clear(keepApk = false)
        val free = freeBytes(dir)
        if (free < 3 * release.size) throw IOException("not enough space: ${mb(release.size)} update, ${mb(free)} free")
        try {
            val sha = open(config.hubUrl + release.path, config.hubToken).use { input -> copy(input, part, release.size) }
            if (sha != release.sha256) throw IOException("SHA-256 mismatch: got ${sha.take(12)}…, expected ${release.sha256.take(12)}…")
            if (!part.renameTo(apk)) throw IOException("could not rename ${part.name} to ${apk.name}")
            writeDurably(ready, ReadyMarker(release.versionCode, release.sha256).format())
        } catch (e: Exception) {
            part.delete()
            apk.delete()
            throw e
        }
    }

    private fun readMarker(): ReadyMarker? = try {
        if (ready.isFile) ReadyMarker.parse(ready.readText()) else null
    } catch (e: IOException) {
        null
    }

    /** Deletes everything in files/update/ except the ready APK and its marker (when kept) and the installer's files. */
    private fun clear(keepApk: Boolean) {
        val keep = if (keepApk) setOf(APK, READY) + INSTALLER_FILES else INSTALLER_FILES
        dir.listFiles()?.filter { it.name !in keep }?.forEach { it.deleteRecursively() }
    }

    companion object {
        private const val TAG = "athena"
        const val APK = "athena.apk"
        const val READY = "ready"
        /** The root installer may keep a marker for a build it couldn't install here; it is not ours to delete. */
        private val INSTALLER_FILES = setOf("failed")

        fun decide(running: Int, release: Release?, ready: ReadyMarker?, apkPresent: Boolean): UpdateDecision = when {
            release == null || release.versionCode <= running -> UpdateDecision.UP_TO_DATE
            apkPresent && ready == ReadyMarker(release.versionCode, release.sha256) -> UpdateDecision.ALREADY_READY
            else -> UpdateDecision.DOWNLOAD
        }

        /**
         * Copies [input] to [target], fsynced (the frame has no battery), and returns the SHA-256 of what was
         * written, in hex. Fails if the download is longer or shorter than [size].
         */
        internal fun copy(input: InputStream, target: File, size: Long): String {
            val digest = MessageDigest.getInstance("SHA-256")
            var total = 0L
            FileOutputStream(target).use { out ->
                val buf = ByteArray(64 * 1024)
                while (true) {
                    val n = input.read(buf)
                    if (n < 0) break
                    total += n
                    if (total > size) throw IOException("download is larger than the ${size} bytes announced")
                    digest.update(buf, 0, n)
                    out.write(buf, 0, n)
                }
                out.flush()
                out.fd.sync()
            }
            if (total != size) throw IOException("download ended after $total of $size bytes")
            return digest.digest().joinToString("") { "%02x".format(it) }
        }

        private fun mb(bytes: Long) = "${bytes / 1_048_576} MB"

        private fun request(url: String, token: String) = Request.Builder().url(url).header("Authorization", "Bearer $token").build()

        private fun httpGet(url: String, token: String): String? {
            Http.client.newCall(request(url, token)).execute().use { r ->
                if (!r.isSuccessful) throw HubHttpException(r.code, "hub release HTTP ${r.code}")
                return if (r.code == 204) null else r.body.string()
            }
        }

        private fun httpOpen(url: String, token: String): InputStream {
            val r = Http.client.newBuilder().readTimeout(60, TimeUnit.SECONDS).build().newCall(request(url, token)).execute()
            if (!r.isSuccessful) {
                r.close()
                throw HubHttpException(r.code, "hub update download HTTP ${r.code}")
            }
            // Closing the stream closes the response
            return r.body.byteStream()
        }
    }
}
