package dev.transcental.athena

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.time.LocalTime

class CalendarTimesTest {
    private fun t(s: String) = LocalTime.parse(s)

    @Test fun defaultMorningAndEvening() {
        val d = CalendarTimes.DEFAULT
        assertFalse(CalendarTimes.shows(d, t("08:59")))
        assertTrue(CalendarTimes.shows(d, t("09:00")))
        assertTrue(CalendarTimes.shows(d, t("09:59")))
        assertFalse(CalendarTimes.shows(d, t("10:00")))
        assertFalse(CalendarTimes.shows(d, t("16:59")))
        assertTrue(CalendarTimes.shows(d, t("17:00")))
        assertTrue(CalendarTimes.shows(d, t("18:59")))
        assertFalse(CalendarTimes.shows(d, t("19:00")))
    }

    @Test fun pastMidnightWraps() {
        assertTrue(CalendarTimes.shows("22:00-01:00", t("23:30")))
        assertTrue(CalendarTimes.shows("22:00-01:00", t("00:30")))
        assertFalse(CalendarTimes.shows("22:00-01:00", t("12:00")))
    }

    @Test fun emptyTurnsItOff() {
        assertEquals(emptyList<CalendarTimes.Window>(), CalendarTimes.parse(""))
        assertFalse(CalendarTimes.shows("", t("09:30")))
    }

    @Test fun invalidValuesAreRejected() {
        listOf("9-10", "09:00", "09:00-25:00", "09:00-09:00", "09:00-10:00,,", "a-b", "x".repeat(101),
            (1..7).joinToString(",") { "0$it:00-0$it:30" }).forEach {
            assertNull(it, CalendarTimes.parse(it))
        }
        assertEquals(2, CalendarTimes.parse(" 07:30 - 08:00 , 20:00-21:00 ")?.size)
    }
}
