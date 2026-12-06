package dev.transcental.athena

import java.time.LocalTime

/**
 * When the small calendar card shows on the photo screen: "HH:mm-HH:mm" windows separated by commas,
 * for example "09:00-10:00,17:00-19:00". An empty value turns the card off.
 */
object CalendarTimes {
    const val DEFAULT = "09:00-10:00,17:00-19:00"

    data class Window(val start: LocalTime, val end: LocalTime) {
        /** Start inclusive, end exclusive; a window past midnight ("22:00-01:00") wraps. */
        fun contains(t: LocalTime): Boolean = if (start <= end) t >= start && t < end else t >= start || t < end
    }

    /** The windows, or null if the value isn't valid (so the caller keeps its current one). */
    fun parse(value: String): List<Window>? {
        if (value.isBlank()) return emptyList()
        if (value.length > 100) return null
        val windows = value.split(",").map { part ->
            val ends = part.trim().split("-")
            if (ends.size != 2) return null
            val start = runCatching { LocalTime.parse(ends[0].trim()) }.getOrNull() ?: return null
            val end = runCatching { LocalTime.parse(ends[1].trim()) }.getOrNull() ?: return null
            if (start == end) return null
            Window(start, end)
        }
        return windows.takeIf { it.size <= 6 }
    }

    fun shows(value: String, t: LocalTime): Boolean = parse(value)?.any { it.contains(t) } == true
}
