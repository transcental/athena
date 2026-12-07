package dev.transcental.athena

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class FeedbackNewsTest {
    private fun item(id: String, status: String, note: String = "") = FeedbackNews.Item(id, status, note)

    @Test fun parsesAndSkipsBadItems() {
        assertEquals(
            listOf(item("a", "received"), item("b", "building", "A clearer caption")),
            FeedbackNews.parse(JSONObject("""{"items": [{"id": "a", "status": "received", "note": null}, 3, {"status": "building"},
                {"id": "b", "status": "building", "note": "A clearer caption"}]}""")),
        )
        assertEquals(emptyList<FeedbackNews.Item>(), FeedbackNews.parse(JSONObject("{}")))
    }

    @Test fun theFirstListIsOldNews() {
        assertNull(FeedbackNews.caption(null, listOf(item("a", "building", "x"))))
    }

    @Test fun eachStepIsAnnouncedOnce() {
        val received = listOf(item("a", "received"))
        val building = listOf(item("a", "building", "A clearer caption"))
        val shipped = listOf(item("a", "shipped", "Done"))
        assertEquals("New feedback received", FeedbackNews.caption(emptyList(), received))
        assertNull(FeedbackNews.caption(received, received))
        assertEquals("Building: A clearer caption", FeedbackNews.caption(received, building))
        assertEquals("Shipped: Done", FeedbackNews.caption(building, shipped))
        assertEquals("Building some feedback", FeedbackNews.caption(received, listOf(item("a", "building"))))
        // A reworded note isn't news, nor is an item dropping off the list
        assertNull(FeedbackNews.caption(building, listOf(item("a", "building", "Reworded"))))
        assertNull(FeedbackNews.caption(shipped, emptyList()))
    }

    @Test fun theNewestChangeWins() {
        assertEquals("New feedback received", FeedbackNews.caption(listOf(item("a", "received")), listOf(item("b", "received"), item("a", "building", "x"))))
    }
}
