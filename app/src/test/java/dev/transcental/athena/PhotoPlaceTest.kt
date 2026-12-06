package dev.transcental.athena

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Test

class PhotoPlaceTest {
    @Test fun cityAndCountry() {
        assertEquals("Edinburgh, United Kingdom", PhotoPlace.from(JSONObject("""
            {"city": "Edinburgh", "state": "Scotland", "country": "United Kingdom", "latitude": 55.95, "longitude": -3.19}
        """)))
    }

    @Test fun stateWhenThereIsNoCity() {
        assertEquals("Vermont, United States of America", PhotoPlace.from(JSONObject("""
            {"city": null, "state": "Vermont", "country": "United States of America"}
        """)))
    }

    @Test fun countryAlone() {
        assertEquals("Iceland", PhotoPlace.from(JSONObject("""{"city": "", "state": null, "country": "Iceland"}""")))
    }

    @Test fun noPlaceWithoutNames() {
        // Coordinates alone are never shown
        assertEquals("", PhotoPlace.from(JSONObject("""{"city": null, "state": null, "country": null, "latitude": 1.0, "longitude": 2.0}""")))
        assertEquals("", PhotoPlace.from(JSONObject("{}")))
        assertEquals("", PhotoPlace.from(null))
    }

    @Test fun repeatsAndControlCharactersDropped() {
        assertEquals("Singapore", PhotoPlace.from(JSONObject("""{"city": "Singapore", "country": "Singapore"}""")))
        assertEquals("Paris, France", PhotoPlace.from(JSONObject("""{"city": " Pa\nris ", "country": "France"}""")))
    }

    @Test fun longNamesAreCut() {
        val place = PhotoPlace.from(JSONObject("""{"city": "${"x".repeat(80)}", "country": "Y"}"""))
        assertEquals(60, place.length)
        assertEquals('…', place.last())
    }
}
