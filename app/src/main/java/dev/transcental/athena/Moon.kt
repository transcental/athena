package dev.transcental.athena

import java.time.Instant
import kotlin.math.PI
import kotlin.math.cos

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

    /** How far through the month it is: 0 at new moon, 0.5 at full, until 1. */
    fun fraction(at: Instant): Double = age(at) / SYNODIC_DAYS

    /**
     * Where the edge between light and dark crosses the middle of a disc of radius 1 that is lit on the
     * right: 1 with nothing lit, 0 at half, -1 fully lit. A waning moon is the mirror image.
     */
    fun terminator(fraction: Double): Double = cos(2 * PI * fraction)

    private val names = listOf(
        "New moon", "Waxing crescent moon", "First quarter moon", "Waxing gibbous moon",
        "Full moon", "Waning gibbous moon", "Last quarter moon", "Waning crescent moon",
    )

    /** One of eight phase names, each covering an eighth of the month centred on its moment. */
    fun phase(at: Instant): String {
        val eighth = SYNODIC_DAYS / 8
        return names[(((age(at) + eighth / 2) / eighth).toInt()) % 8]
    }
}
