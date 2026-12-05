package dev.transcental.athena

import org.json.JSONObject
import java.time.LocalDate
import java.time.LocalDateTime
import java.time.OffsetDateTime
import java.time.ZoneId

/** Someone in the household whose phone shares calendars through athena-hub. */
data class Person(val name: String, val colour: String)

/** One agenda row, from Home Assistant or from a household member's phone. */
data class CalendarEvent(
    /** Null for busy-only events: the person shares when they're busy, not what they're doing. */
    val title: String?,
    val allDay: Boolean,
    val start: LocalDateTime,
    val end: LocalDateTime,
    val people: List<Person> = emptyList(),
)

object Agenda {
    const val DEFAULT_COLOUR = "#9AA3AF"
    private val hex = Regex("^#[0-9A-Fa-f]{6}$")

    /** HA-shaped `{date}` or `{dateTime}` as local time; all-day ends are exclusive midnights. */
    fun parseWhen(obj: JSONObject, zone: ZoneId): LocalDateTime =
        if (obj.has("date")) LocalDate.parse(obj.getString("date")).atStartOfDay()
        else OffsetDateTime.parse(obj.getString("dateTime")).atZoneSameInstant(zone).toLocalDateTime()

    /**
     * GET /v1/frame/calendar: `{people: [{id, name, colour, lastSyncedAt}], events: [{person, start, end, title}]}`.
     * Phones control these strings, so names and titles lose control characters and get capped, and
     * a malformed event is skipped rather than costing everyone else's.
     */
    fun parseHub(json: JSONObject, zone: ZoneId): List<CalendarEvent> {
        val people = HashMap<String, Person>()
        val ps = json.optJSONArray("people")
        for (i in 0 until (ps?.length() ?: 0)) {
            val p = ps!!.optJSONObject(i) ?: continue
            if (p.isNull("id")) continue
            val name = if (p.isNull("name")) "" else clean(p.optString("name"), 24)
            val colour = if (p.isNull("colour")) "" else p.optString("colour")
            people[p.opt("id").toString()] = Person(name.ifEmpty { "Someone" }, colour.takeIf { hex.matches(it) } ?: DEFAULT_COLOUR)
        }
        val out = ArrayList<CalendarEvent>()
        val es = json.optJSONArray("events")
        for (i in 0 until (es?.length() ?: 0)) {
            val e = es!!.optJSONObject(i) ?: continue
            val person = if (e.isNull("person")) null else people[e.opt("person").toString()]
            if (person == null) continue
            try {
                val s = e.getJSONObject("start")
                out += CalendarEvent(
                    title = if (e.isNull("title")) null else clean(e.optString("title"), 200).ifEmpty { null },
                    allDay = s.has("date"),
                    start = parseWhen(s, zone),
                    end = parseWhen(e.getJSONObject("end"), zone),
                    people = listOf(person),
                )
            } catch (ex: Exception) {
                continue
            }
        }
        return out
    }

    /**
     * Home Assistant and household events in one list, all-day first, then by start. The same
     * event from several sources (a shared family event on two phones, or on a phone and in HA)
     * becomes one row carrying everyone's name.
     */
    fun merge(vararg sources: List<CalendarEvent>): List<CalendarEvent> {
        val rows = LinkedHashMap<List<Any?>, CalendarEvent>()
        for (e in sources.asList().flatten()) {
            val key = listOf(e.title, e.allDay, e.start, e.end)
            val seen = rows[key]
            rows[key] = if (seen == null) e else seen.copy(people = (seen.people + e.people).distinct())
        }
        return rows.values.sortedWith(compareBy({ !it.allDay }, { it.start }))
    }

    /**
     * The names beside an event: one name, or the first and how many more ("Sam +2"), so a family
     * event doesn't push its title off the row. The row also caps the label's width and ellipsizes it.
     */
    fun peopleLabel(people: List<Person>): String = when (people.size) {
        0 -> ""
        1 -> people[0].name
        else -> "${people[0].name} +${people.size - 1}"
    }

    private fun clean(s: String, max: Int) = s.filterNot { it.isISOControl() }.trim().take(max)
}
