package dev.transcental.athena

/**
 * Whether the room is dark, from the frame's ambient light sensor, so the night clock can come on
 * outside the night hours too. The sensor is untested on this panel, so it only counts once it has
 * reported a properly lit room at least once: a sensor that is missing, stuck at zero or never
 * reports leaves night mode on the schedule alone.
 *
 * Dark means at most [darkLux] for [darkForMs] (a light switched off for a moment doesn't count);
 * it lasts until a reading of at least [lightLux], so the dim night screen can't flicker it.
 * Times are elapsedRealtime milliseconds.
 */
class RoomLight(
    private val darkLux: Float = 5f,
    private val lightLux: Float = 15f,
    private val trustLux: Float = 30f,
    private val darkForMs: Long = 120_000L,
) {
    /** The last reading, or null before the first one. */
    var lux: Float? = null
        private set

    /** True once a reading of at least [trustLux] has shown the sensor can see a lit room. */
    var trusted = false
        private set

    private var darkSince: Long? = null

    fun reading(value: Float, now: Long) {
        if (!value.isFinite() || value < 0f) return
        val wasDark = isDark(now)
        lux = value
        if (value >= trustLux) trusted = true
        darkSince = when {
            value <= darkLux -> darkSince ?: now
            // Between the two thresholds: a confirmed dark room stays dark, a dimming one starts over
            value < lightLux && wasDark -> darkSince
            else -> null
        }
    }

    fun isDark(now: Long): Boolean = trusted && darkSince?.let { now - it >= darkForMs } == true

    /** Milliseconds until a dark spell that has started would count, or null if none has. */
    fun msUntilDark(now: Long): Long? {
        val since = darkSince ?: return null
        if (!trusted) return null
        return (since + darkForMs - now).coerceAtLeast(0L)
    }
}
