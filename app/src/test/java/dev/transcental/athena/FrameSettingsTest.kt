package dev.transcental.athena

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.time.LocalTime

class FrameSettingsTest {
    private val base = Config.load(File("/nonexistent")).copy(
        roomTemperature = "sensor.lounge_temperature",
        calendars = listOf("calendar.house"),
    )

    @Test fun emptySettingsKeepTheConfig() {
        assertEquals(base, base.withOverrides(JSONObject("{}")))
    }

    @Test fun everyFieldOverlays() {
        val c = base.withOverrides(JSONObject("""
            {"slideSeconds": 30, "nightSlideSeconds": 600, "dashboardSeconds": 90, "nightStart": "22:30", "nightEnd": "06:45",
             "zone": "America/New_York", "zoneLabel": "NYC", "mixAimor": true, "calendarTimes": "08:00-09:00",
             "roomTemperature": "sensor.x", "roomHumidity": "sensor.y", "weather": "weather.z",
             "calendars": ["calendar.a", "calendar.b_2"]}
        """))
        assertEquals(30, c.slideSeconds)
        assertEquals(600, c.nightSlideSeconds)
        assertEquals(90, c.dashboardSeconds)
        assertEquals(LocalTime.of(22, 30), c.nightStart)
        assertEquals(LocalTime.of(6, 45), c.nightEnd)
        assertEquals("America/New_York", c.zoneId)
        assertEquals("NYC", c.zoneLabel)
        assertEquals(true, c.mixAimor)
        assertEquals("08:00-09:00", c.calendarTimes)
        assertEquals("sensor.x", c.roomTemperature)
        assertEquals("sensor.y", c.roomHumidity)
        assertEquals("weather.z", c.weather)
        assertEquals(listOf("calendar.a", "calendar.b_2"), c.calendars)
        // Not settings: the hub can't move the frame's secrets or servers
        assertEquals(base.hubUrl, c.hubUrl)
        assertEquals(base.haToken, c.haToken)
    }

    @Test fun invalidValuesAreIgnoredAndReported() {
        val json = JSONObject("""
            {"slideSeconds": 5, "nightSlideSeconds": 30, "dashboardSeconds": 30.5, "nightStart": "25:00", "nightEnd": 7,
             "zone": "Mars/Olympus", "zoneLabel": "", "mixAimor": "yes", "calendarTimes": "9-10",
             "roomTemperature": "../config/core", "roomHumidity": "", "weather": "Weather.Home",
             "calendars": ["calendar.a", "sensor.b"]}
        """)
        assertEquals(base, base.withOverrides(json))
        val parsed = FrameSettings.parse(json)
        assertTrue(parsed.values.isEmpty())
        assertEquals(FrameSettings.FIELDS, parsed.invalid)
    }

    @Test fun nightSlideSecondsHasItsOwnRange() {
        assertEquals(mapOf("nightSlideSeconds" to 3600), FrameSettings.parse(JSONObject("""{"nightSlideSeconds": 3600}""")).values)
        assertEquals(listOf("nightSlideSeconds"), FrameSettings.parse(JSONObject("""{"nightSlideSeconds": 3601}""")).invalid)
        assertEquals(listOf("nightSlideSeconds"), FrameSettings.parse(JSONObject("""{"nightSlideSeconds": 1e12}""")).invalid)
        assertEquals(300, Config.load(File("/nonexistent")).nightSlideSeconds)
    }

    @Test fun nullAndUnknownFieldsAreMissingNotInvalid() {
        val parsed = FrameSettings.parse(JSONObject("""{"slideSeconds": null, "brightness": 3, "zoneLabel": "Home"}"""))
        assertEquals(mapOf("zoneLabel" to "Home"), parsed.values)
        assertTrue(parsed.invalid.isEmpty())
    }

    @Test fun mixOfGoodAndBadKeepsTheGood() {
        val c = base.withOverrides(JSONObject("""{"slideSeconds": 120, "nightStart": "nope"}"""))
        assertEquals(120, c.slideSeconds)
        assertEquals(base.nightStart, c.nightStart)
    }

    @Test fun emptyCalendarListTurnsHomeAssistantCalendarsOff() {
        assertEquals(emptyList<String>(), base.withOverrides(JSONObject("""{"calendars": []}""")).calendars)
    }

    @Test fun rangeEndsAreAllowed() {
        assertEquals(10, base.withOverrides(JSONObject("""{"slideSeconds": 10}""")).slideSeconds)
        assertEquals(600, base.withOverrides(JSONObject("""{"slideSeconds": 600}""")).slideSeconds)
        assertEquals(base.slideSeconds, base.withOverrides(JSONObject("""{"slideSeconds": 601}""")).slideSeconds)
    }

    @Test fun showDescribesEachField() {
        assertEquals("45", FrameSettings.show(base, "slideSeconds"))
        assertEquals("23:00", FrameSettings.show(base, "nightStart"))
        assertEquals("none", FrameSettings.show(base, "weather"))
        assertEquals("calendar.house", FrameSettings.show(base, "calendars"))
        FrameSettings.FIELDS.forEach { assertTrue(it, FrameSettings.show(base, it) != "?") }
    }

    @Test fun overridingWithNothingReturnsAnEqualConfig() {
        val same = base.withOverrides(emptyMap())
        assertEquals(base, same)
        assertSame(base.calendars, same.calendars)
    }
}
