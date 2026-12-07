package dev.transcental.athena

import android.util.Log
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.Request
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.time.LocalDate
import java.time.ZoneId

/** A non-2xx answer from athena-hub. 401 means the hub doesn't (or no longer) accept this frame's token. */
class HubHttpException(val code: Int, message: String = "HTTP $code") : IOException(message)

/**
 * athena-hub besides the inbox: frame settings, which admins change from the web dashboard, and
 * the calendars household members share from their phones.
 *
 * [fetch] does an authenticated GET and returns the body, throwing [HubHttpException] on a non-2xx
 * answer; tests swap it (and [clock] and [log]) for fakes.
 */
class Hub(
    dir: File,
    private val fetch: (url: String, token: String) -> String = ::httpGet,
    private val clock: () -> Long = System::currentTimeMillis,
    private val log: (String, Throwable) -> Unit = { m, e -> Log.w(TAG, m, e) },
) {
    private val settingsFile = File(File(dir, "state").apply { mkdirs() }, "frame-settings.json")

    /** The last settings object a hub sent, or null if none has. */
    @Volatile private var settings: JSONObject? = null
    /** Which hub [settings] came from, so a config pushed with another hub doesn't inherit them. */
    @Volatile private var settingsHub: String? = null
    /**
     * Wall-clock ms of the last fetch; from disk, when that copy was saved (only changes are
     * written, so the flash isn't written every 5 minutes).
     */
    @Volatile var settingsAt = 0L; private set
    /** True while that copy only came from disk: the hub hasn't answered since start. */
    @Volatile var settingsCached = false; private set
    @Volatile var settingsError: String? = null; private set

    @Volatile var events: List<CalendarEvent> = emptyList(); private set
    @Volatile var calendarPeople = 0; private set
    @Volatile var calendarSync = 0L; private set
    @Volatile var calendarError: String? = null; private set

    /** Recent feedback, or null until a hub has answered. */
    @Volatile var feedback: List<FeedbackNews.Item>? = null; private set
    private var feedbackHub: String? = null

    init {
        // So a reboot without network still has the admin's settings
        File(settingsFile.path + ".tmp").delete()
        try {
            if (settingsFile.exists()) {
                val saved = JSONObject(settingsFile.readText())
                val hub = saved.optString("hubUrl")
                // Copies from before the hub was recorded can't be matched to one, so they're dropped
                if (hub.isNotEmpty()) {
                    settings = saved.getJSONObject("settings")
                    settingsHub = hub
                    settingsAt = saved.optLong("fetchedAt")
                    settingsCached = true
                }
            }
        } catch (e: Exception) {
            log("saved frame settings unreadable", e)
        }
    }

    /** The last good settings from [hubUrl], or null if that hub hasn't sent any. */
    fun settingsFor(hubUrl: String): JSONObject? = settings.takeIf { settingsHub == hubUrl && hubUrl.isNotEmpty() }

    /**
     * Returns true if the settings in force for [Config.hubUrl] changed. On a network or server
     * failure the last good copy stays in force; a 401 means the hub has rejected this frame, so
     * its settings are dropped and the frame falls back to config.json.
     */
    fun syncSettings(config: Config): Boolean {
        try {
            val fresh = JSONObject(get(config, "${config.hubUrl}/v1/frame/settings", "settings"))
            val changed = fresh.toString() != settingsFor(config.hubUrl)?.toString()
            settings = fresh
            settingsHub = config.hubUrl
            settingsAt = clock()
            settingsCached = false
            settingsError = null
            if (changed) save(config.hubUrl, fresh)
            return changed
        } catch (e: Exception) {
            log("frame settings failed", e)
            settingsError = e.message ?: e.javaClass.simpleName
            if (e is HubHttpException && e.code == 401 && settingsHub == config.hubUrl && settings != null) {
                settings = null
                settingsHub = null
                settingsAt = 0L
                settingsCached = false
                settingsFile.delete()
                return true
            }
            return false
        }
    }

    /** Today 00:00 to the end of tomorrow, local time, like the Home Assistant calendars. */
    fun syncCalendar(config: Config) {
        try {
            val zone = ZoneId.systemDefault()
            val start = LocalDate.now().atStartOfDay(zone)
            val url = "${config.hubUrl}/v1/frame/calendar".toHttpUrl().newBuilder()
                .addQueryParameter("start", start.toOffsetDateTime().toString())
                .addQueryParameter("end", start.plusDays(2).toOffsetDateTime().toString())
                .build().toString()
            val json = JSONObject(get(config, url, "calendar"))
            events = Agenda.parseHub(json, zone)
            calendarPeople = json.optJSONArray("people")?.length() ?: 0
            calendarSync = clock()
            calendarError = null
        } catch (e: Exception) {
            log("hub calendar failed", e)
            calendarError = e.message ?: e.javaClass.simpleName
        }
    }

    /** Returns what to say on screen about feedback that has moved on, or null. A failure keeps the last list. */
    fun syncFeedback(config: Config): String? = try {
        val fresh = FeedbackNews.parse(JSONObject(get(config, "${config.hubUrl}/v1/frame/feedback", "feedback")))
        // Another hub's list is no guide to what's new on this one
        FeedbackNews.caption(feedback.takeIf { feedbackHub == config.hubUrl }, fresh).also {
            feedback = fresh
            feedbackHub = config.hubUrl
        }
    } catch (e: Exception) {
        // A hub from before this route answers 404 every time; that's not worth a log line a minute
        val code = (e as? HubHttpException)?.code
        if (code != 404) log("hub feedback failed", e)
        if (code == 401) feedback = null
        null
    }

    private fun save(hubUrl: String, json: JSONObject) {
        try {
            writeDurably(settingsFile, JSONObject().put("hubUrl", hubUrl).put("fetchedAt", settingsAt).put("settings", json).toString())
        } catch (e: IOException) {
            log("could not save frame settings", e)
        }
    }

    private fun get(config: Config, url: String, what: String): String = try {
        fetch(url, config.hubToken)
    } catch (e: HubHttpException) {
        throw HubHttpException(e.code, "hub $what HTTP ${e.code}")
    }

    companion object {
        private const val TAG = "athena"

        private fun httpGet(url: String, token: String): String {
            val request = Request.Builder().url(url)
                .header("Authorization", "Bearer $token")
                .header("Accept", "application/json").build()
            Http.client.newCall(request).execute().use { r ->
                if (!r.isSuccessful) throw HubHttpException(r.code)
                return r.body.string()
            }
        }
    }
}

/**
 * Replaces [file] with [text] so a power cut (the frame has no battery) leaves either the old
 * file or the new one, never a truncated one: the data is fsynced to a temporary file before it
 * is renamed over the old one. The same steps as android.util.AtomicFile, but testable on the JVM.
 */
internal fun writeDurably(file: File, text: String) {
    val tmp = File(file.path + ".tmp")
    try {
        FileOutputStream(tmp).use { out ->
            out.write(text.toByteArray(Charsets.UTF_8))
            out.flush()
            out.fd.sync()
        }
        if (!tmp.renameTo(file)) throw IOException("could not rename ${tmp.name} to ${file.name}")
    } catch (e: IOException) {
        tmp.delete()
        throw e
    }
}
