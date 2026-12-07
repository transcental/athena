package dev.transcental.athena

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.time.Instant

class RoomLightTest {
    private val minute = 60_000L

    @Test fun neverDarkUntilTheSensorHasSeenALitRoom() {
        val r = RoomLight()
        r.reading(0f, 0)
        assertFalse(r.isDark(60 * minute))
        assertNull(r.msUntilDark(60 * minute))
        assertFalse(r.trusted(60 * minute))
    }

    @Test fun darkAfterTwoMinutesBelowTheThreshold() {
        val r = RoomLight()
        r.reading(200f, 0)
        r.reading(2f, minute)
        assertFalse(r.isDark(2 * minute))
        assertEquals(minute, r.msUntilDark(2 * minute))
        assertTrue(r.isDark(3 * minute))
        assertEquals(0L, r.msUntilDark(4 * minute))
    }

    @Test fun aBriefDarkSpellDoesNotCount() {
        val r = RoomLight()
        r.reading(200f, 0)
        r.reading(1f, minute)
        r.reading(150f, 2 * minute)
        assertFalse(r.isDark(10 * minute))
        assertNull(r.msUntilDark(10 * minute))
    }

    @Test fun dimmingBetweenTheThresholdsStartsOver() {
        val r = RoomLight()
        r.reading(200f, 0)
        r.reading(1f, minute)
        r.reading(10f, 2 * minute)
        assertFalse(r.isDark(10 * minute))
    }

    @Test fun aDarkRoomStaysDarkUntilProperlyLit() {
        val r = RoomLight()
        r.reading(200f, 0)
        r.reading(1f, minute)
        assertTrue(r.isDark(4 * minute))
        // The night screen's own glow, or a phone screen nearby
        r.reading(10f, 5 * minute)
        assertTrue(r.isDark(6 * minute))
        r.reading(15f, 7 * minute)
        assertFalse(r.isDark(7 * minute))
    }

    @Test fun darkExpiresWhenTheSensorGoesQuiet() {
        val hour = 60 * minute
        val r = RoomLight()
        r.reading(200f, 0)
        r.reading(1f, hour)
        assertTrue(r.isDark(hour + 3 * minute))
        assertTrue(r.isDark(4 * hour))
        // No reading for over three hours: back to the night hours alone
        assertFalse(r.isDark(4 * hour + 1))
        // A fresh dark reading counts again straight away; the spell never ended
        r.reading(1f, 5 * hour)
        assertTrue(r.isDark(5 * hour))
    }

    @Test fun trustLapsesWithoutALitRoom() {
        val hour = 60 * minute
        val r = RoomLight()
        r.reading(200f, 0)
        assertTrue(r.trusted(36 * hour))
        assertFalse(r.trusted(36 * hour + 1))
        r.reading(0f, 40 * hour)
        assertFalse(r.isDark(41 * hour))
        assertNull(r.msUntilDark(41 * hour))
    }

    @Test fun badReadingsAreIgnored() {
        val r = RoomLight()
        r.reading(Float.NaN, 0)
        r.reading(Float.POSITIVE_INFINITY, 0)
        r.reading(-3f, 0)
        assertNull(r.lux)
        assertFalse(r.trusted(0))
    }
}

class MoonTest {
    @Test fun knownPhases() {
        // New moon 2024-04-08 18:21 UTC (the total solar eclipse), full moon 2024-04-23 23:49 UTC
        assertEquals("New moon", Moon.phase(Instant.parse("2024-04-08T18:21:00Z")))
        assertEquals("Full moon", Moon.phase(Instant.parse("2024-04-23T23:49:00Z")))
        // First quarter 2024-04-15 19:13 UTC, last quarter 2024-05-01 11:27 UTC
        assertEquals("First quarter moon", Moon.phase(Instant.parse("2024-04-15T19:13:00Z")))
        assertEquals("Last quarter moon", Moon.phase(Instant.parse("2024-05-01T11:27:00Z")))
        assertEquals("Waxing crescent moon", Moon.phase(Instant.parse("2024-04-11T12:00:00Z")))
        assertEquals("Waning gibbous moon", Moon.phase(Instant.parse("2024-04-27T12:00:00Z")))
    }

    @Test fun ageWrapsBeforeTheReference() {
        val age = Moon.age(Instant.parse("1990-01-01T00:00:00Z"))
        assertTrue(age >= 0.0 && age < 29.6)
    }

    @Test fun theTerminatorAndFractionMatchThePhase() {
        val full = Moon.fraction(Instant.parse("2024-04-23T23:49:00Z"))
        val new = Moon.fraction(Instant.parse("2024-04-08T18:21:00Z"))
        assertEquals(-1.0, Moon.terminator(full), 0.05)
        assertEquals(1.0, Moon.terminator(new), 0.05)
        // Before half the month MoonView lights the right side, after it the left
        assertTrue(Moon.fraction(Instant.parse("2024-04-11T12:00:00Z")) < 0.25)
        assertTrue(Moon.fraction(Instant.parse("2024-04-27T12:00:00Z")) in 0.5..0.75)
    }
}
