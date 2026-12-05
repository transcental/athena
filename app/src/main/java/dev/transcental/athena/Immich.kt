package dev.transcental.athena

import android.util.Log
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

/**
 * Keeps a local copy of one Immich album's photos as preview JPEGs.
 * Needs an API key with album.read, asset.read and asset.view.
 */
class Immich(private val dir: File) {
    data class Photo(val id: String, val file: File, val sha1: String = "")

    private val previews = File(dir, "previews").apply { mkdirs() }
    private val indexFile = File(dir, "immich-index.json")
    private var fingerprint = ""
    private var lastList = 0L

    /** Photos already on disk, in album order. Safe to call from any thread. */
    @Volatile var photos: List<Photo> = loadIndex()
        private set

    var lastError: String? = null
        private set

    private val fresh = ArrayList<Photo>()

    /** Photos that arrived since the last call, newest sync first. */
    @Synchronized fun takeFresh(): List<Photo> = ArrayList(fresh).also { fresh.clear() }
    var lastSync = 0L
        private set

    /** Checks the album for changes and downloads any missing previews. Blocking. */
    fun sync(config: Config) {
        try {
            val album = getJson(config, "/api/albums/${config.immichAlbumId}")
            val now = System.currentTimeMillis()
            val fp = "${album.optString("updatedAt")}|${album.optInt("assetCount")}"
            if (fp != fingerprint || now - lastList > 24 * 3600_000L) {
                val listed = listImages(config)
                val ids = listed.map { it.first }
                val sums = listed.toMap()
                var failed = 0
                for (id in ids) {
                    try {
                        download(config, id)
                    } catch (e: Exception) {
                        Log.w(TAG, "preview $id failed", e)
                        failed++
                    }
                }
                val kept = ids.map { Photo(it, File(previews, "$it.jpg"), sums[it] ?: "") }.filter { it.file.exists() }
                // On the very first sync everything is new; only flag arrivals after that
                if (photos.isNotEmpty() || fingerprint.isNotEmpty()) {
                    val known = photos.map { it.id }.toSet()
                    synchronized(this) { fresh += kept.filter { it.id !in known } }
                }
                // Drop previews of photos that have left the album
                val keep = ids.toSet()
                previews.listFiles()?.forEach { if (it.nameWithoutExtension !in keep) it.delete() }
                photos = kept
                saveIndex(kept)
                lastSync = now
                if (failed > 0) {
                    // Leave the fingerprint alone so the next sync retries the missing ones
                    lastError = "$failed of ${ids.size} previews failed to download"
                    return
                }
                fingerprint = fp
                lastList = now
            }
            lastSync = now
            lastError = null
        } catch (e: Exception) {
            Log.w(TAG, "immich sync failed", e)
            lastError = e.message ?: e.javaClass.simpleName
        }
    }

    /** (asset id, SHA-1 hex) for every image in the album. */
    private fun listImages(config: Config): List<Pair<String, String>> {
        val ids = ArrayList<Pair<String, String>>()
        var cursor: String? = null
        do {
            val body = JSONObject()
                .put("filter", JSONObject()
                    .put("albumIds", JSONObject().put("any", JSONArray().put(config.immichAlbumId)))
                    .put("type", JSONObject().put("eq", "IMAGE"))
                    .put("trashedAt", JSONObject().put("eq", JSONObject.NULL)))
                .put("size", 1000)
            if (cursor != null) body.put("cursor", cursor)
            val result = postJson(config, "/api/search/metadata", body).getJSONObject("assets")
            val items = result.getJSONArray("items")
            for (i in 0 until items.length()) {
                val item = items.getJSONObject(i)
                ids += item.getString("id") to sha1Hex(item.optString("checksum"))
            }
            cursor = result.optString("nextCursor").takeIf { it.isNotEmpty() && it != "null" }
        } while (cursor != null)
        return ids
    }

    private fun download(config: Config, id: String) {
        val target = File(previews, "$id.jpg")
        if (target.exists()) return
        // Previews come back as upright JPEGs with the short side at 1440 px
        val request = Request.Builder()
            .url("${config.immichUrl}/api/assets/$id/thumbnail?size=preview")
            .header("x-api-key", config.immichApiKey)
            .build()
        Http.client.newCall(request).execute().use { response ->
            if (!response.isSuccessful) throw RuntimeException("preview $id: HTTP ${response.code}")
            val tmp = File(previews, "$id.part")
            tmp.outputStream().use { response.body.byteStream().copyTo(it) }
            tmp.renameTo(target)
        }
    }

    private fun getJson(config: Config, path: String): JSONObject {
        val request = Request.Builder().url(config.immichUrl + path)
            .header("x-api-key", config.immichApiKey).header("Accept", "application/json").build()
        Http.client.newCall(request).execute().use { response ->
            if (!response.isSuccessful) throw RuntimeException("$path: HTTP ${response.code}")
            return JSONObject(response.body.string())
        }
    }

    private fun postJson(config: Config, path: String, body: JSONObject): JSONObject {
        val request = Request.Builder().url(config.immichUrl + path)
            .header("x-api-key", config.immichApiKey).header("Accept", "application/json")
            .post(body.toString().toRequestBody("application/json".toMediaType())).build()
        Http.client.newCall(request).execute().use { response ->
            if (!response.isSuccessful) throw RuntimeException("$path: HTTP ${response.code}")
            return JSONObject(response.body.string())
        }
    }

    /** Immich reports checksums as base64 SHA-1. */
    private fun sha1Hex(b64: String): String = try {
        android.util.Base64.decode(b64, android.util.Base64.DEFAULT).joinToString("") { "%02x".format(it) }
    } catch (e: Exception) {
        ""
    }

    private fun loadIndex(): List<Photo> = try {
        val arr = JSONArray(indexFile.readText())
        (0 until arr.length()).map { Photo(arr.getString(it), File(previews, "${arr.getString(it)}.jpg")) }
            .filter { it.file.exists() }
    } catch (e: Exception) {
        emptyList()
    }

    private fun saveIndex(list: List<Photo>) {
        val tmp = File(dir, "immich-index.json.tmp")
        tmp.writeText(JSONArray(list.map { it.id }).toString())
        tmp.renameTo(indexFile)
    }

    companion object {
        private const val TAG = "athena"
    }
}
