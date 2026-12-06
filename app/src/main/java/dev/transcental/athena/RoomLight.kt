package dev.transcental.athena

/**
 * Whether the room is dark, from the frame's ambient light sensor, so the night clock can come on
 * outside the night hours too. The sensor is untested on this panel, so it only counts once it has
 * reported a properly lit room at least once: a sensor that is missing, stuck at zero or never
 * reports leaves night mode on the schedule alone.
 *
 * Dark means at most [darkLux] for [darkForMs] (a light switched off for a moment doesn't count);
 * it lasts until a reading of at least [lightLux], so the dim night screen can't flicker it.
 *
 * So a sensor that hangs or goes wrong can't hold the frame on the night clock through the day, the
 * room stops counting as dark [quietMs] after the last reading (light sensors usually report only
 * on change, so overnight the night hours take over), and the sensor stops being trusted [trustMs]
 * after it last saw a lit room. Times are elapsedRealtime milliseconds.
 */
class RoomLight(
    private val darkLux: Float = 5f,
    private val lightLux: Float = 15f,
    private val trustLux: Float = 30f,
    private val darkForMs: Long = 120_000L,
    private val quietMs: Long = 3 * 3_600_000L,
    private val trustMs: Long = 36 * 3_600_000L,
) {
    /** The last reading, or null before the first one. */
    var lux: Float? = null
        private set

    private var litAt: Long? = null
    private var readAt: Long? = null
    private var darkSince: Long? = null

    /** True while a reading of at least [trustLux] in the last [trustMs] shows the sensor can see a lit room. */
    fun trusted(now: Long): Boolean = litAt?.let { now - it <= trustMs } == true

    fun reading(value: Float, now: Long) {
        if (!value.isFinite() || value < 0f) return
        val wasDark = isDark(now)
        lux = value
        readAt = now
        if (value >= trustLux) litAt = now
        darkSince = when {
            value <= darkLux -> darkSince ?: now
            // Between the two thresholds: a confirmed dark room stays dark, a dimming one starts over
            value < lightLux && wasDark -> darkSince
            else -> null
        }
    }

    fun isDark(now: Long): Boolean {
        val since = darkSince ?: return false
        return trusted(now) && now - since >= darkForMs && readAt?.let { now - it <= quietMs } == true
    }

    /** Milliseconds until a dark spell that has started would count, or null if none has. */
    fun msUntilDark(now: Long): Long? {
        val since = darkSince ?: return null
        if (!trusted(now)) return null
        return (since + darkForMs - now).coerceAtLeast(0L)
    }
}
