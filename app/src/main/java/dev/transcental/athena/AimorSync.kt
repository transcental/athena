package dev.transcental.athena

import android.util.Log
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.RequestBody.Companion.asRequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.IOException
import java.security.MessageDigest
import java.util.concurrent.TimeUnit

/**
 * Sends the photos in the frame's stock AiMOR app to athena-hub, so admins can see them in the
 * web dashboard and add any of them to Immich. Each run lists the folder to the hub (which
 * forgets photos that have gone), then uploads the ones the hub asks for, newest first, a few
 * per run. Anything that fails is tried again next run. The hub forgets whatever isn't listed, so a
 * run that can't read the whole folder sends nothing at all.
 *
 * SHA-1s are kept by path, size and modification time in [cacheFile], so a restart doesn't read
 * every photo again.
 *
 * [send] does an authenticated PUT and returns the body, throwing [HubHttpException] on a non-2xx
 * answer; tests swap it (and [clock] and [log]) for fakes.
 */
class AimorSync(
    val folder: File = File(FOLDER),
    private val send: (url: String, token: String, body: RequestBody) -> String = ::httpPut,
    private val clock: () -> Long = System::currentTimeMillis,
    /** Monotonic milliseconds, for the run's time budget. */
    private val elapsed: () -> Long = { System.nanoTime() / 1_000_000 },
    private val log: (String, Throwable) -> Unit = { m, e -> Log.w(TAG, m, e) },
    private val cacheFile: File? = null,
) {
    /** A photo on the frame: its file and the SHA-1 the hub knows it by. */
    data class Item(val file: File, val sha1: String)

    private data class Stamp(val path: String, val size: Long, val modified: Long)

    /** SHA-1s by path, size and modification time, so each file is read once. */
    private val hashes = HashMap<Stamp, String>()
    /** [cacheFile] is read on the first scan, off the main thread. */
    private var cacheLoaded = false
    /** Photos the hub turned down for good (not an image, too big): not sent again while the app runs. */
    private val refused = HashSet<String>()

    /** Wall-clock ms of the last run that reached the hub. */
    @Volatile var lastSync = 0L; private set
    /** Photos listed in that run. */
    @Volatile var count = 0; private set
    /** Photos the hub still wants after that run. */
    @Volatile var waiting = 0; private set
    @Volatile var uploaded = 0; private set
    @Volatile var lastError: String? = null; private set

    fun available() = folder.isDirectory

    /**
     * One run: list, then upload the missing photos one at a time for up to [RUN_BUDGET_MS]. Returns true when the
     * budget ran out with more still waiting (and nothing failed), so the caller can run again soon instead of in half
     * an hour.
     */
    fun sync(config: Config): Boolean {
        val items = try {
            scan()
        } catch (e: Exception) {
            log("aimor scan failed", e)
            lastError = "scan: ${e.message ?: e.javaClass.simpleName}"
            return false
        }
        val missing = try {
            parseMissing(send("${config.hubUrl}/v1/frame/aimor", config.hubToken, listBody(items).toRequestBody(JSON)))
        } catch (e: Exception) {
            log("aimor list failed", e)
            lastError = "list: ${describe(e)}"
            return false
        }
        lastSync = clock()
        count = items.size
        val bySha1 = items.associateBy { it.sha1 }
        val wanted = missing.mapNotNull { bySha1[it] }.filter { it.sha1 !in refused }
        var error: String? = null
        var sent = 0
        val started = elapsed()
        for (item in wanted) {
            if (Thread.currentThread().isInterrupted || elapsed() - started >= RUN_BUDGET_MS) break
            try {
                send("${config.hubUrl}/v1/frame/aimor/${item.sha1}", config.hubToken, item.file.asRequestBody(mediaType(item.file)))
                sent++
            } catch (e: Exception) {
                log("aimor upload failed: ${item.file.name}", e)
                error = "upload ${item.file.name}: ${describe(e)}"
                if (e is HubHttpException && e.code in PERMANENT) refused += item.sha1
                // The hub is down, full (507 low_disk or aimor_full) or rejected this frame: the rest would fail the same way
                if (e !is HubHttpException || e.code == 401 || e.code == 507 || e.code >= 500) break
            }
        }
        uploaded += sent
        waiting = wanted.size - sent
        lastError = error
        return moreSoon(sent, waiting, error)
    }

    /**
     * The folder's photos, newest first, capped at [MAX_PHOTOS], each with its SHA-1. Throws if the
     * folder can't be listed or a photo can't be read: a partial list would make the hub drop the rest.
     */
    fun scan(): List<Item> {
        if (!cacheLoaded) {
            loadCache()
            cacheLoaded = true
        }
        val listed = folder.listFiles() ?: throw IOException("could not list ${folder.path}")
        val files = photoFiles(listed.toList())
        val seen = HashSet<Stamp>()
        var changed = false
        val items = files.map { f ->
            val stamp = Stamp(f.path, f.length(), f.lastModified())
            seen += stamp
            val sha1 = hashes[stamp] ?: try {
                sha1Of(f).also { hashes[stamp] = it; changed = true }
            } catch (e: IOException) {
                throw IOException("could not read ${f.name}: ${e.message ?: e.javaClass.simpleName}", e)
            }
            Item(f, sha1)
        }
        // Forget files that have gone or changed
        if (hashes.keys.retainAll(seen)) changed = true
        if (changed) saveCache()
        // The same picture saved twice is one photo to the hub
        return items.distinctBy { it.sha1 }
    }

    private fun loadCache() {
        val file = cacheFile ?: return
        File(file.path + ".tmp").delete()
        if (!file.exists()) return
        try {
            val items = JSONObject(file.readText()).getJSONArray("items")
            for (i in 0 until items.length()) {
                val o = items.getJSONObject(i)
                val sha1 = o.getString("sha1")
                if (SHA1.matches(sha1)) hashes[Stamp(o.getString("path"), o.getLong("size"), o.getLong("modified"))] = sha1
            }
        } catch (e: Exception) {
            // Only a cache: the photos are read again
            log("aimor hash cache unreadable", e)
            hashes.clear()
        }
    }

    private fun saveCache() {
        val file = cacheFile ?: return
        val items = JSONArray()
        for ((stamp, sha1) in hashes) {
            items.put(JSONObject().put("path", stamp.path).put("size", stamp.size).put("modified", stamp.modified).put("sha1", sha1))
        }
        try {
            file.parentFile?.mkdirs()
            writeDurably(file, JSONObject().put("items", items).toString())
        } catch (e: IOException) {
            log("could not save the aimor hash cache", e)
        }
    }

    companion object {
        private const val TAG = "athena"
        /** Where the AiMOR app keeps its photos. */
        @Suppress("SdCardPath") const val FOLDER = "/sdcard/aimor/image"
        const val MAX_PHOTOS = 2000
        private val SHA1 = Regex("[0-9a-f]{40}")
        /** An upload of up to 40 MB on the frame's Wi-Fi, with the hub's thumbnail on top. */
        private const val UPLOAD_TIMEOUT_MINUTES = 5L
        /**
         * Uploads go back to back (the hub takes one at a time per frame anyway), so a backlog such as a frame that just
         * started sharing goes up as fast as the Wi-Fi allows; the budget only keeps one run from holding the thread for
         * ever. A run that hits it with photos left runs again a minute later.
         */
        const val RUN_BUDGET_MS = 10 * 60_000L

        fun moreSoon(sent: Int, waiting: Int, error: String?): Boolean = error == null && sent > 0 && waiting > 0
        /** The hub's upload limit. */
        const val MAX_BYTES = 40L * 1024 * 1024
        /** Answers that mean the hub will never take this photo. */
        private val PERMANENT = setOf(400, 413, 415, 422)
        private val JSON = "application/json".toMediaType()

        /** JPEGs and PNGs the hub can take, newest first, at most [MAX_PHOTOS]. */
        fun photoFiles(files: List<File>): List<File> = files
            .filter { f ->
                val name = f.name.lowercase()
                f.isFile && (name.endsWith(".jpg") || name.endsWith(".jpeg") || name.endsWith(".png")) &&
                    f.length() in 1..MAX_BYTES
            }
            .sortedWith(compareByDescending<File> { it.lastModified() }.thenBy { it.name })
            .take(MAX_PHOTOS)

        fun sha1Of(file: File): String {
            val digest = MessageDigest.getInstance("SHA-1")
            file.inputStream().use { input ->
                val buffer = ByteArray(64 * 1024)
                while (true) {
                    val n = input.read(buffer)
                    if (n < 0) break
                    digest.update(buffer, 0, n)
                }
            }
            return digest.digest().joinToString("") { "%02x".format(it) }
        }

        fun listBody(items: List<Item>): String {
            val list = JSONArray()
            for (item in items) list.put(JSONObject().put("sha1", item.sha1).put("name", item.file.name).put("bytes", item.file.length()))
            return JSONObject().put("items", list).toString()
        }

        fun parseMissing(body: String): List<String> {
            val missing = JSONObject(body).optJSONArray("missing") ?: return emptyList()
            return (0 until missing.length()).map { missing.getString(it) }
        }

        private fun mediaType(file: File) =
            (if (file.name.lowercase().endsWith(".png")) "image/png" else "image/jpeg").toMediaType()

        private fun describe(e: Exception) = e.message ?: e.javaClass.simpleName

        /** Every call ends within [UPLOAD_TIMEOUT_MINUTES], so a stalled upload can't hold the AiMOR thread for ever. */
        private val uploads by lazy {
            Http.client.newBuilder().callTimeout(UPLOAD_TIMEOUT_MINUTES, TimeUnit.MINUTES).writeTimeout(60, TimeUnit.SECONDS).build()
        }

        private fun httpPut(url: String, token: String, body: RequestBody): String {
            val request = Request.Builder().url(url).put(body)
                .header("Authorization", "Bearer $token")
                .header("Accept", "application/json").build()
            uploads.newCall(request).execute().use { r ->
                if (!r.isSuccessful) throw HubHttpException(r.code, "hub aimor HTTP ${r.code}")
                return r.body.string()
            }
        }
    }
}
