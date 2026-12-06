package dev.transcental.athena

import org.json.JSONObject
import java.io.File
import java.time.LocalTime

/**
 * Settings and secrets, read from files/config.json in the app's private storage.
 * The file is pushed over adb (scripts/push-config.sh) and never committed; see
 * config/athena.example.json for the shape.
 */
data class Config(
    val immichUrl: String,
    val immichApiKey: String,
    val immichAlbumId: String,
    val haUrl: String,
    val haToken: String,
    val roomTemperature: String,
    val roomHumidity: String,
    val weather: String,
    val calendars: List<String>,
    val factoryUrl: String,
    val factoryProxy: String,
    val hubUrl: String,
    val hubToken: String,
    val slideSeconds: Int,
    /** How long each photo stays behind the night clock. */
    val nightSlideSeconds: Int,
    val zoneId: String,
    val zoneLabel: String,
    val nightStart: LocalTime,
    val nightEnd: LocalTime,
    val dashboardSeconds: Int,
    val mixAimor: Boolean,
    /** Send the AiMOR app's photos to the hub (every 30 min), so admins can add them to Immich; see [AimorSync]. */
    val shareAimor: Boolean,
    /** When the small calendar card shows on the photo screen; see [CalendarTimes]. */
    val calendarTimes: String,
    /** Also show the night clock whenever the room is dark (needs a working light sensor). */
    val autoNight: Boolean,
) {
    val hasImmich get() = immichUrl.isNotEmpty() && immichApiKey.isNotEmpty() && immichAlbumId.isNotEmpty()
    val hasHa get() = haUrl.isNotEmpty() && haToken.isNotEmpty()
    val hasFactory get() = factoryUrl.isNotEmpty()
    val hasHub get() = hubUrl.isNotEmpty() && hubToken.isNotEmpty()

    fun isNight(now: LocalTime): Boolean =
        if (nightStart <= nightEnd) now >= nightStart && now < nightEnd
        else now >= nightStart || now < nightEnd

    companion object {
        fun load(file: File): Config {
            val root = if (file.exists()) JSONObject(file.readText()) else JSONObject()
            val immich = root.optJSONObject("immich") ?: JSONObject()
            val ha = root.optJSONObject("ha") ?: JSONObject()
            val factory = root.optJSONObject("factory") ?: JSONObject()
            val display = root.optJSONObject("display") ?: JSONObject()
            val hub = root.optJSONObject("hub") ?: JSONObject()
            val calendars = ha.optJSONArray("calendars")
            return Config(
                immichUrl = immich.optString("url").trimEnd('/'),
                immichApiKey = immich.optString("apiKey"),
                immichAlbumId = immich.optString("albumId"),
                haUrl = ha.optString("url").trimEnd('/'),
                haToken = ha.optString("token"),
                roomTemperature = ha.optString("roomTemperature"),
                roomHumidity = ha.optString("roomHumidity"),
                weather = ha.optString("weather"),
                calendars = (0 until (calendars?.length() ?: 0)).map { calendars!!.getString(it) },
                factoryUrl = factory.optString("url"),
                factoryProxy = factory.optString("proxy"),
                hubUrl = hub.optString("url").trimEnd('/'),
                hubToken = hub.optString("token"),
                slideSeconds = display.optInt("slideSeconds", 45).coerceIn(10, 600),
                nightSlideSeconds = display.optInt("nightSlideSeconds", 300).coerceIn(60, 3600),
                zoneId = display.optString("zone", "Europe/London"),
                zoneLabel = display.optString("zoneLabel", "UK"),
                nightStart = LocalTime.parse(display.optString("nightStart", "23:00")),
                nightEnd = LocalTime.parse(display.optString("nightEnd", "07:00")),
                dashboardSeconds = display.optInt("dashboardSeconds", 60).coerceIn(10, 600),
                mixAimor = display.optBoolean("mixAimor", false),
                shareAimor = display.optBoolean("shareAimor", true),
                calendarTimes = display.optString("calendarTimes", CalendarTimes.DEFAULT)
                    .takeIf { CalendarTimes.parse(it) != null } ?: CalendarTimes.DEFAULT,
                autoNight = display.optBoolean("autoNight", true),
            )
        }
    }
}
