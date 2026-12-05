package dev.transcental.athena

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test
import java.time.LocalDateTime
import java.time.ZoneId

class AgendaTest {
    private val london = ZoneId.of("Europe/London")
    private val sam = Person("Sam", "#6CCB8F")
    private val alex = Person("Alex", "#F2B84B")

    private fun at(h: Int, m: Int = 0, day: Int = 5) = LocalDateTime.of(2026, 12, day, h, m)

    @Test fun parsesTheHubResponse() {
        val json = JSONObject("""
            {"people": [{"id": 1, "name": "Sam", "colour": "#6CCB8F", "lastSyncedAt": "2026-12-05T08:00:00+00:00"},
                        {"id": 2, "name": "Alex", "colour": "#F2B84B", "lastSyncedAt": "2026-12-05T08:00:00+00:00"}],
             "events": [{"person": 1, "start": {"dateTime": "2026-12-05T10:00:00+00:00"}, "end": {"dateTime": "2026-12-05T11:30:00+00:00"}, "title": "Dentist"},
                        {"person": 2, "start": {"dateTime": "2026-12-05T14:00:00-05:00"}, "end": {"dateTime": "2026-12-05T15:00:00-05:00"}, "title": null},
                        {"person": 1, "start": {"date": "2026-12-06"}, "end": {"date": "2026-12-07"}, "title": "Away"}]}
        """)
        val events = Agenda.parseHub(json, london)
        assertEquals(3, events.size)
        assertEquals(CalendarEvent("Dentist", false, at(10), at(11, 30), listOf(sam)), events[0])
        // Busy-only, converted to the frame's zone
        assertNull(events[1].title)
        assertEquals(at(19), events[1].start)
        assertEquals(listOf(alex), events[1].people)
        assertEquals(CalendarEvent("Away", true, at(0, day = 6), at(0, day = 7), listOf(sam)), events[2])
    }

    @Test fun cleansWhatPhonesSend() {
        val json = JSONObject("""
            {"people": [{"id": 7, "name": "Sam\u0007 with a very long name indeed", "colour": "red"},
                        {"id": 8, "name": "", "colour": null}],
             "events": [{"person": 7, "start": {"dateTime": "2026-12-05T10:00:00Z"}, "end": {"dateTime": "2026-12-05T11:00:00Z"}, "title": "Line\none"},
                        {"person": 8, "start": {"dateTime": "2026-12-05T12:00:00Z"}, "end": {"dateTime": "2026-12-05T13:00:00Z"}, "title": "  "},
                        {"person": 9, "start": {"dateTime": "2026-12-05T12:00:00Z"}, "end": {"dateTime": "2026-12-05T13:00:00Z"}, "title": "stranger"},
                        {"person": 7, "start": {"dateTime": "not a time"}, "end": {"dateTime": "2026-12-05T13:00:00Z"}, "title": "broken"},
                        {"person": 7, "start": {"dateTime": "2026-12-05T12:00:00Z"}, "title": "no end"}]}
        """)
        val events = Agenda.parseHub(json, london)
        assertEquals(2, events.size)
        assertEquals("Sam with a very long nam", events[0].people[0].name)
        assertEquals(Agenda.DEFAULT_COLOUR, events[0].people[0].colour)
        assertEquals("Lineone", events[0].title)
        assertEquals(Person("Someone", Agenda.DEFAULT_COLOUR), events[1].people[0])
        assertNull(events[1].title)
    }

    @Test fun emptyOrOddResponsesGiveNoEvents() {
        assertEquals(emptyList<CalendarEvent>(), Agenda.parseHub(JSONObject("{}"), london))
        assertEquals(emptyList<CalendarEvent>(), Agenda.parseHub(JSONObject("""{"people": [], "events": [1, "x"]}"""), london))
    }

    @Test fun mergesAndSortsAllDayFirst() {
        val ha = listOf(
            CalendarEvent("Bins", true, at(0), at(0, day = 6)),
            CalendarEvent("Plumber", false, at(13), at(14)),
        )
        val hub = listOf(
            CalendarEvent("Dentist", false, at(10), at(11), listOf(sam)),
            CalendarEvent(null, false, at(9), at(17), listOf(alex)),
        )
        val merged = Agenda.merge(ha, hub)
        assertEquals(listOf("Bins", null, "Dentist", "Plumber"), merged.map { it.title })
    }

    @Test fun sameEventFromSeveralSourcesBecomesOneRow() {
        val ha = listOf(CalendarEvent("Family dinner", false, at(18), at(20)))
        val hub = listOf(
            CalendarEvent("Family dinner", false, at(18), at(20), listOf(sam)),
            CalendarEvent("Family dinner", false, at(18), at(20), listOf(alex)),
            CalendarEvent("Family dinner", false, at(18), at(20), listOf(sam)),
            CalendarEvent("Family dinner", false, at(19), at(20), listOf(alex)),
        )
        val merged = Agenda.merge(ha, hub)
        assertEquals(2, merged.size)
        assertEquals(listOf(sam, alex), merged[0].people)
        assertEquals(listOf(alex), merged[1].people)
    }

    @Test fun busyBlocksAtTheSameTimeShareARow() {
        val merged = Agenda.merge(listOf(
            CalendarEvent(null, false, at(9), at(10), listOf(sam)),
            CalendarEvent(null, false, at(9), at(10), listOf(alex)),
        ))
        assertEquals(listOf(CalendarEvent(null, false, at(9), at(10), listOf(sam, alex))), merged)
    }

    @Test fun withoutTheHubTheAgendaIsJustHomeAssistant() {
        val ha = listOf(CalendarEvent("B", false, at(12), at(13)), CalendarEvent("A", true, at(0), at(0, day = 6)))
        assertEquals(listOf(ha[1], ha[0]), Agenda.merge(ha, emptyList()))
    }

    @Test fun peopleLabelNamesOneAndCountsTheRest() {
        val jo = Person("Jo", "#6CCB8F")
        assertEquals("", Agenda.peopleLabel(emptyList()))
        assertEquals("Sam", Agenda.peopleLabel(listOf(sam)))
        assertEquals("Sam +1", Agenda.peopleLabel(listOf(sam, alex)))
        assertEquals("Sam +2", Agenda.peopleLabel(listOf(sam, alex, jo)))
    }
}
