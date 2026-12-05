package dev.transcental.athena

import android.util.Log
import okhttp3.HttpUrl.Companion.toHttpUrl
import okhttp3.Request
import org.json.JSONArray
import org.json.JSONObject
import java.time.LocalDate
import java.time.LocalDateTime
import java.time.OffsetDateTime
import java.time.ZoneId
import java.time.ZonedDateTime

/** Reads temperatures, weather and calendars from Home Assistant's REST API. */
class HomeAssistant {
    data class Reading(val value: Double?, val unit: String)
    data class Weather(val temperature: Double?, val unit: String, val condition: String)
    data class Event(
        val title: String,
        val location: String,
        val allDay: Boolean,
        val start: LocalDateTime,
        val end: LocalDateTime,
    )

    @Volatile var room: Reading? = null; private set
    @Volatile var humidity: Reading? = null; private set
    @Volatile var weather: Weather? = null; private set
    @Volatile var events: List<Event> = emptyList(); private set
    @Volatile var lastError: String? = null; private set
    @Volatile var lastSync = 0L; private set

    fun syncStates(config: Config) {
        try {
            if (config.roomTemperature.isNotEmpty()) room = reading(config, config.roomTemperature)
            if (config.roomHumidity.isNotEmpty()) humidity = reading(config, config.roomHumidity)
            if (config.weather.isNotEmpty()) {
                val s = state(config, config.weather)
                val a = s.getJSONObject("attributes")
                weather = Weather(
                    a.optDouble("temperature").takeIf { !it.isNaN() },
                    a.optString("temperature_unit", "°"),
                    s.optString("state"),
                )
            }
            lastSync = System.currentTimeMillis()
            lastError = null
        } catch (e: Exception) {
            Log.w(TAG, "home assistant states failed", e)
            lastError = e.message ?: e.javaClass.simpleName
        }
    }

    /** Events from today 00:00 to the end of tomorrow, local time. */
    fun syncCalendars(config: Config) {
        try {
            val zone = ZoneId.systemDefault()
            val start = LocalDate.now().atStartOfDay(zone)
            val end = start.plusDays(2)
            val all = ArrayList<Event>()
            for (entity in config.calendars) all += calendar(config, entity, start, end, zone)
            events = all.sortedWith(compareBy({ !it.allDay }, { it.start }))
            lastError = null
        } catch (e: Exception) {
            Log.w(TAG, "home assistant calendars failed", e)
            lastError = e.message ?: e.javaClass.simpleName
        }
    }

    private fun reading(config: Config, entity: String): Reading {
        val s = state(config, entity)
        return Reading(s.optString("state").toDoubleOrNull(), s.getJSONObject("attributes").optString("unit_of_measurement"))
    }

    private fun state(config: Config, entity: String): JSONObject =
        JSONObject(get(config, "${config.haUrl}/api/states/$entity"))

    private fun calendar(config: Config, entity: String, start: ZonedDateTime, end: ZonedDateTime, zone: ZoneId): List<Event> {
        val url = "${config.haUrl}/api/calendars/$entity".toHttpUrl().newBuilder()
            .addQueryParameter("start", start.toOffsetDateTime().toString())
            .addQueryParameter("end", end.toOffsetDateTime().toString())
            .build().toString()
        val arr = JSONArray(get(config, url))
        return (0 until arr.length()).map { i ->
            val e = arr.getJSONObject(i)
            val s = e.getJSONObject("start")
            val en = e.getJSONObject("end")
            val allDay = s.has("date")
            Event(
                title = e.optString("summary").ifEmpty { "(no title)" },
                location = e.optString("location"),
                allDay = allDay,
                start = parse(s, zone),
                end = parse(en, zone),
            )
        }
    }

    private fun parse(obj: JSONObject, zone: ZoneId): LocalDateTime =
        if (obj.has("date")) LocalDate.parse(obj.getString("date")).atStartOfDay()
        else OffsetDateTime.parse(obj.getString("dateTime")).atZoneSameInstant(zone).toLocalDateTime()

    private fun get(config: Config, url: String): String {
        val request = Request.Builder().url(url)
            .header("Authorization", "Bearer ${config.haToken}")
            .header("Accept", "application/json").build()
        Http.client.newCall(request).execute().use { response ->
            if (!response.isSuccessful) throw RuntimeException("HA ${response.code} for ${url.substringAfter("/api/").substringBefore("?")}")
            return response.body.string()
        }
    }

    companion object {
        private const val TAG = "athena"
    }
}
