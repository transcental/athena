package dev.transcental.athena

import java.time.Instant

/** The moon's phase for the night clock, from the mean synodic month (good to within about a day). */
object Moon {
    private const val SYNODIC_DAYS = 29.530588853
    // A new moon: 2000-01-06 18:14 UTC
    private const val REFERENCE_NEW_MOON_MS = 947_182_440_000L

    /** Days since the last new moon, 0 until [SYNODIC_DAYS]. */
    fun age(at: Instant): Double {
        val days = (at.toEpochMilli() - REFERENCE_NEW_MOON_MS) / 86_400_000.0
        return ((days % SYNODIC_DAYS) + SYNODIC_DAYS) % SYNODIC_DAYS
    }

    private val names = listOf(
        "New moon", "Waxing crescent", "First quarter", "Waxing gibbous",
        "Full moon", "Waning gibbous", "Last quarter", "Waning crescent",
    )

    /** One of eight phase names, each covering an eighth of the month centred on its moment. */
    fun phase(at: Instant): String {
        val eighth = SYNODIC_DAYS / 8
        return names[(((age(at) + eighth / 2) / eighth).toInt()) % 8]
    }
}
