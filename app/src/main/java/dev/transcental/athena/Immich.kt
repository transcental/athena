package dev.transcental.athena

import android.util.Log
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.concurrent.ConcurrentHashMap

/**
 * Keeps a local copy of one Immich album's photos as preview JPEGs.
 * Needs an API key with album.read, asset.read and asset.view.
 */
class Immich(private val dir: File) {
    data class Photo(val id: String, val file: File, val sha1: String = "")

    private val previews = File(dir, "previews").apply { mkdirs() }
    private val indexFile = File(dir, "immich-index.json")
    // Place names by asset id, "" for photos without one. Written on the sync thread, read when a slide shows.
    private val placesFile = File(dir, "immich-places.json")
    private val places: MutableMap<String, String> = ConcurrentHashMap(loadPlaces())

    /** Where a photo was taken ("" if unknown or not looked up yet); see [PhotoPlace]. Any thread. */
    fun placeOf(id: String): String = places[id] ?: ""
    private var fingerprint = ""
    private var lastList = 0L
    // Set at the first sync (the clock is only valid by then), so a restart doesn't sweep the album straight away
    private var lastPlaceRecheck = 0L

    /** Photos already on disk, in album order. Safe to call from any thread. */
    @Volatile var photos: List<Photo> = loadIndex()
        private set

    var lastError: String? = null
        private set

    private val fresh = ArrayList<Photo>()
    /** Photos that just arrived, looked up first so they show their place the first time round. */
    private var newIds: Set<String> = emptySet()
    /** Failed place lookups per asset since start, so one broken asset can't hold up the rest. */
    private val placeFailures = HashMap<String, Int>()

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
            // Once a day, photos without a place are looked up again: Immich may have found one since
            if (lastPlaceRecheck == 0L) lastPlaceRecheck = now
            if (now - lastPlaceRecheck > 24 * 3600_000L) {
                lastPlaceRecheck = now
                val it = places.entries.iterator()
                while (it.hasNext()) if (it.next().value.isEmpty()) it.remove()
            }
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
                    val arrived = kept.filter { it.id !in known }
                    synchronized(this) { fresh += arrived }
                    newIds = arrived.map { it.id }.toSet()
                }
                // Drop previews of photos that have left the album
                val keep = ids.toSet()
                previews.listFiles()?.forEach { if (it.nameWithoutExtension !in keep) it.delete() }
                if (places.keys.retainAll(keep)) savePlaces()
                photos = kept
                saveIndex(kept)
                lastSync = now
                if (failed > 0) {
                    fillPlaces(config)
                    // Leave the fingerprint alone so the next sync retries the missing ones
                    lastError = "$failed of ${ids.size} previews failed to download"
                    return
                }
                fingerprint = fp
                lastList = now
            }
            fillPlaces(config)
            lastSync = now
            lastError = null
        } catch (e: Exception) {
            Log.w(TAG, "immich sync failed", e)
            lastError = e.message ?: e.javaClass.simpleName
        }
    }

    /**
     * Looks up where photos were taken, a batch per sync so a big album doesn't hold up the slideshow.
     * Photos that just arrived go first and ones that failed before go last. A network error or a slow
     * server ends the batch (retried next sync). A photo without a place, one the server says is gone or
     * unreadable (4xx other than auth, timeouts or rate limits), or one whose lookup failed on the
     * server's side [MAX_PLACE_FAILURES] times is remembered as "" (looked up again once a day).
     */
    private fun fillPlaces(config: Config) {
        val missing = photos.filter { it.id !in places }
            .sortedWith(compareBy({ if (it.id in newIds) 0 else 1 }, { placeFailures[it.id] ?: 0 }))
            .take(PLACES_PER_SYNC)
        newIds = emptySet()
        if (missing.isEmpty()) return
        val deadline = System.currentTimeMillis() + PLACES_BUDGET_MS
        var changed = false
        for (photo in missing) {
            if (System.currentTimeMillis() > deadline) break
            try {
                val request = Request.Builder().url("${config.immichUrl}/api/assets/${photo.id}")
                    .header("x-api-key", config.immichApiKey).header("Accept", "application/json").build()
                val place = Http.client.newCall(request).execute().use { response ->
                    when {
                        response.isSuccessful -> PhotoPlace.from(JSONObject(response.body.string()).optJSONObject("exifInfo"))
                        // Gone or unreadable asset; a key or rate-limit problem (401, 403, 429) is retried instead
                        response.code in 400..499 && response.code !in setOf(401, 403, 408, 429) -> ""
                        // Not about this photo: end the batch and try again next sync, like a network error
                        response.code in setOf(401, 403, 408, 429) -> throw java.io.IOException("asset lookups refused: HTTP ${response.code}")
                        else -> throw RuntimeException("asset ${photo.id}: HTTP ${response.code}")
                    }
                }
                places[photo.id] = place
                placeFailures.remove(photo.id)
                changed = true
            } catch (e: Exception) {
                Log.w(TAG, "place for ${photo.id} failed", e)
                val failures = (placeFailures[photo.id] ?: 0) + 1
                // Only the server's own errors give up on a photo; network trouble just moves it back
                if (failures >= MAX_PLACE_FAILURES && e !is java.io.IOException) {
                    places[photo.id] = ""
                    placeFailures.remove(photo.id)
                    changed = true
                } else {
                    placeFailures[photo.id] = failures
                }
                // The server or network is struggling: try again next sync rather than hammer it
                if (e is java.io.IOException) break
            }
        }
        if (changed) savePlaces()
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

    private fun loadPlaces(): MutableMap<String, String> = try {
        val o = JSONObject(placesFile.readText())
        o.keys().asSequence().associateWith { o.optString(it) }.toMutableMap()
    } catch (e: Exception) {
        HashMap()
    }

    private fun savePlaces() {
        val tmp = File(dir, "immich-places.json.tmp")
        tmp.writeText(JSONObject(HashMap(places) as Map<*, *>).toString())
        tmp.renameTo(placesFile)
    }

    private fun saveIndex(list: List<Photo>) {
        val tmp = File(dir, "immich-index.json.tmp")
        tmp.writeText(JSONArray(list.map { it.id }).toString())
        tmp.renameTo(indexFile)
    }

    companion object {
        private const val TAG = "athena"
        private const val PLACES_PER_SYNC = 60
        private const val PLACES_BUDGET_MS = 60_000L
        private const val MAX_PLACE_FAILURES = 5
    }
}
