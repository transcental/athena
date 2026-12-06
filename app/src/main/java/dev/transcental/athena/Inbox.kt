package dev.transcental.athena

import android.util.Log
import okhttp3.OkHttpClient
import okhttp3.Request
import org.json.JSONObject
import java.io.File

/**
 * Photos sent to the frame (from the companion app, the visitor page or Quick Share), via
 * athena-hub. The hub holds a long-poll open; when a photo arrives it answers straight away
 * and the frame downloads the hub's screen-sized copy, so the photo shows within a second or
 * two. The original reaches the Immich album separately.
 */
class Inbox(
    dir: File,
    /** [source] is where the hub got it: "app", "web", "quickshare", or "retro" for a friend's Retro post. */
    private val onPhoto: (file: File, sha1: String, from: String?, source: String) -> Unit,
    /** Someone used this frame's code: "joined" (with their name) or "visitor". */
    private val onEvent: (type: String, name: String?) -> Unit,
) {
    private val inbox = File(dir, "inbox").apply { mkdirs() }

    @Volatile var lastError: String? = null; private set
    @Volatile var connected = false; private set

    /** Runs forever on its own thread. */
    fun run(config: () -> Config, ready: () -> Boolean) {
        var after = -1L
        var backoff = 5_000L
        while (!Thread.currentThread().isInterrupted) {
            val c = config()
            if (!c.hasHub || !ready()) {
                connected = false
                Thread.sleep(10_000)
                continue
            }
            try {
                val client = Http.longPoll("")
                val json = get(client, c, "/v1/frame/inbox?after=$after").use { r ->
                    if (!r.isSuccessful) throw RuntimeException("inbox HTTP ${r.code}")
                    JSONObject(r.body.string())
                }
                connected = true
                lastError = null
                backoff = 5_000L
                val items = json.optJSONArray("items")
                // The first answer only tells us where the inbox is; don't replay old photos
                if (after >= 0 && items != null) {
                    for (i in 0 until items.length()) {
                        val item = items.getJSONObject(i)
                        val type = item.optString("type", "photo")
                        if (type != "photo") {
                            onEvent(type, item.optString("name").takeIf { it.isNotEmpty() && it != "null" })
                            continue
                        }
                        val sha1 = item.getString("sha1")
                        val file = File(inbox, "$sha1.jpg")
                        if (!file.exists()) download(client, c, item.getString("url"), file)
                        val from = item.optJSONObject("from")?.optString("name")?.takeIf { it.isNotEmpty() }
                        onPhoto(file, sha1, from, item.optString("source"))
                    }
                }
                after = maxOf(after, json.getLong("seq"))
                prune()
            } catch (e: InterruptedException) {
                return
            } catch (e: Exception) {
                connected = false
                lastError = e.message ?: e.javaClass.simpleName
                Log.w(TAG, "inbox poll failed", e)
                Thread.sleep(backoff)
                backoff = minOf(backoff * 2, 60_000L)
            }
        }
    }

    private fun get(client: OkHttpClient, c: Config, path: String) =
        client.newCall(Request.Builder().url(c.hubUrl + path).header("Authorization", "Bearer ${c.hubToken}").build()).execute()

    private fun download(client: OkHttpClient, c: Config, path: String, target: File) {
        get(client, c, path).use { r ->
            if (!r.isSuccessful) throw RuntimeException("inbox photo HTTP ${r.code}")
            val tmp = File(target.path + ".part")
            tmp.outputStream().use { r.body.byteStream().copyTo(it) }
            tmp.renameTo(target)
        }
    }

    /** These copies are only for the instant display; the album copy takes over afterwards. */
    private fun prune() {
        val files = inbox.listFiles()?.sortedByDescending { it.lastModified() } ?: return
        files.drop(20).forEach { it.delete() }
    }

    companion object {
        private const val TAG = "athena"
    }
}
