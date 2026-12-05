package dev.transcental.athena

import android.util.Log
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.Request
import org.json.JSONObject
import java.io.File
import java.time.LocalDate
import java.time.ZoneId

/**
 * athena-hub besides the inbox: frame settings, which admins change from the web dashboard, and
 * the calendars household members share from their phones.
 */
class Hub(dir: File) {
    private val settingsFile = File(File(dir, "state").apply { mkdirs() }, "frame-settings.json")

    /** The last settings object the hub sent, or null if it never has. */
    @Volatile var settings: JSONObject? = null; private set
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

    init {
        // So a reboot without network still has the admin's settings
        try {
            if (settingsFile.exists()) {
                val saved = JSONObject(settingsFile.readText())
                settings = saved.getJSONObject("settings")
                settingsAt = saved.optLong("fetchedAt")
                settingsCached = true
            }
        } catch (e: Exception) {
            Log.w(TAG, "saved frame settings unreadable", e)
        }
    }

    /** Returns true if the settings changed. On any failure the last good copy stays in force. */
    fun syncSettings(config: Config): Boolean {
        try {
            val fresh = JSONObject(get(config, "${config.hubUrl}/v1/frame/settings", "settings"))
            val changed = fresh.toString() != settings?.toString()
            settings = fresh
            settingsAt = System.currentTimeMillis()
            settingsCached = false
            settingsError = null
            if (changed) save(fresh)
            return changed
        } catch (e: Exception) {
            Log.w(TAG, "frame settings failed", e)
            settingsError = e.message ?: e.javaClass.simpleName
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
            calendarSync = System.currentTimeMillis()
            calendarError = null
        } catch (e: Exception) {
            Log.w(TAG, "hub calendar failed", e)
            calendarError = e.message ?: e.javaClass.simpleName
        }
    }

    private fun save(json: JSONObject) {
        val tmp = File(settingsFile.path + ".tmp")
        tmp.writeText(JSONObject().put("fetchedAt", settingsAt).put("settings", json).toString())
        if (!tmp.renameTo(settingsFile)) Log.w(TAG, "could not save frame settings")
    }

    private fun get(config: Config, url: String, what: String): String {
        val request = Request.Builder().url(url)
            .header("Authorization", "Bearer ${config.hubToken}")
            .header("Accept", "application/json").build()
        Http.client.newCall(request).execute().use { r ->
            if (!r.isSuccessful) throw RuntimeException("hub $what HTTP ${r.code}")
            return r.body.string()
        }
    }

    companion object {
        private const val TAG = "athena"
    }
}
