package dev.transcental.athena

import org.json.JSONArray
import org.json.JSONObject
import java.time.LocalTime
import java.time.ZoneId

/**
 * Frame settings from athena-hub (GET /v1/frame/settings), which admins change from the web
 * dashboard. Every field is optional: a missing field keeps the pushed config's value, and so
 * does an invalid one, so a bad value on the hub can't take the frame down.
 */
object FrameSettings {
    /** API names, in the order diagnostics lists them. */
    val FIELDS = listOf(
        "slideSeconds", "nightSlideSeconds", "dashboardSeconds", "nightStart", "nightEnd", "zone", "zoneLabel", "mixAimor", "calendarTimes",
        "roomTemperature", "roomHumidity", "weather", "calendars",
    )

    data class Parsed(val values: Map<String, Any>, val invalid: List<String>)

    // Entity ids end up in Home Assistant URL paths, so nothing but the plain id shape gets through
    private val entity = Regex("^[a-z0-9_]+\\.[a-z0-9_]+$")

    fun parse(json: JSONObject): Parsed {
        val values = LinkedHashMap<String, Any>()
        val invalid = ArrayList<String>()
        for (key in FIELDS) {
            if (json.isNull(key)) continue
            val v = value(key, json.opt(key))
            if (v != null) values[key] = v else invalid += key
        }
        return Parsed(values, invalid)
    }

    /** A config's value for one field, as diagnostics shows it. */
    fun show(c: Config, key: String): String = when (key) {
        "slideSeconds" -> "${c.slideSeconds}"
        "nightSlideSeconds" -> "${c.nightSlideSeconds}"
        "dashboardSeconds" -> "${c.dashboardSeconds}"
        "nightStart" -> "${c.nightStart}"
        "nightEnd" -> "${c.nightEnd}"
        "zone" -> c.zoneId
        "zoneLabel" -> c.zoneLabel
        "mixAimor" -> "${c.mixAimor}"
        "calendarTimes" -> c.calendarTimes.ifEmpty { "off" }
        "roomTemperature" -> c.roomTemperature.ifEmpty { "none" }
        "roomHumidity" -> c.roomHumidity.ifEmpty { "none" }
        "weather" -> c.weather.ifEmpty { "none" }
        "calendars" -> c.calendars.joinToString(",").ifEmpty { "none" }
        else -> "?"
    }

    private fun value(key: String, raw: Any?): Any? = when (key) {
        "slideSeconds", "dashboardSeconds" -> seconds(raw, 10..600)
        "nightSlideSeconds" -> seconds(raw, 60..3600)
        "nightStart", "nightEnd" -> (raw as? String)?.let { runCatching { LocalTime.parse(it) }.getOrNull() }
        "zone" -> (raw as? String)?.takeIf { runCatching { ZoneId.of(it) }.isSuccess }
        "zoneLabel" -> (raw as? String)?.trim()?.takeIf { it.isNotEmpty() && it.length <= 16 && it.none(Char::isISOControl) }
        "mixAimor" -> raw as? Boolean
        "calendarTimes" -> (raw as? String)?.takeIf { CalendarTimes.parse(it) != null }
        // An empty entity reads as "not set" (a cleared form field), not as "hide this reading"
        "roomTemperature", "roomHumidity", "weather" -> (raw as? String)?.takeIf { entity.matches(it) }
        "calendars" -> calendars(raw)
        else -> null
    }

    private fun seconds(raw: Any?, range: IntRange): Int? {
        val n = raw as? Number ?: return null
        val d = n.toDouble()
        if (d % 1.0 != 0.0) return null
        if (d < range.first || d > range.last) return null
        return d.toInt()
    }

    /** All or nothing: one bad entry means the admin typo'd, so keep the frame's own list. */
    private fun calendars(raw: Any?): List<String>? {
        val arr = raw as? JSONArray ?: return null
        if (arr.length() > 20) return null
        val out = (0 until arr.length()).map { arr.opt(it) as? String ?: return null }
        return out.takeIf { list -> list.all { it.startsWith("calendar.") && entity.matches(it) } }
    }
}

/** This config with the hub's frame settings laid over it. */
fun Config.withOverrides(json: JSONObject): Config = withOverrides(FrameSettings.parse(json).values)

@Suppress("UNCHECKED_CAST")
fun Config.withOverrides(values: Map<String, Any>): Config = copy(
    slideSeconds = values["slideSeconds"] as? Int ?: slideSeconds,
    nightSlideSeconds = values["nightSlideSeconds"] as? Int ?: nightSlideSeconds,
    dashboardSeconds = values["dashboardSeconds"] as? Int ?: dashboardSeconds,
    nightStart = values["nightStart"] as? LocalTime ?: nightStart,
    nightEnd = values["nightEnd"] as? LocalTime ?: nightEnd,
    zoneId = values["zone"] as? String ?: zoneId,
    zoneLabel = values["zoneLabel"] as? String ?: zoneLabel,
    mixAimor = values["mixAimor"] as? Boolean ?: mixAimor,
    calendarTimes = values["calendarTimes"] as? String ?: calendarTimes,
    roomTemperature = values["roomTemperature"] as? String ?: roomTemperature,
    roomHumidity = values["roomHumidity"] as? String ?: roomHumidity,
    weather = values["weather"] as? String ?: weather,
    calendars = values["calendars"] as? List<String> ?: calendars,
)
