package dev.transcental.athena

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class SlideHistoryTest {
    @Test fun backThenForwardRetracesThenTheShuffleCarriesOn() {
        val h = SlideHistory<String>()
        listOf("a", "b", "c").forEach(h::push)
        assertNull(h.forward())
        assertEquals("b", h.back())
        assertEquals("a", h.back())
        assertNull(h.back())
        assertEquals("b", h.forward())
        assertEquals("c", h.forward())
        assertNull(h.forward())
        h.push("d")
        assertEquals("c", h.back())
    }

    @Test fun aNewPhotoAfterGoingBackDropsWhatWasAhead() {
        val h = SlideHistory<String>()
        listOf("a", "b", "c").forEach(h::push)
        h.back()
        h.back()
        h.push("x")
        assertNull(h.forward())
        assertEquals("a", h.back())
    }

    @Test fun keepsOnlyTheNewest() {
        val h = SlideHistory<Int>(max = 3)
        (1..5).forEach(h::push)
        assertEquals(4, h.back())
        assertEquals(3, h.back())
        assertNull(h.back())
    }

    @Test fun photosThatLeftAreForgotten() {
        val h = SlideHistory<String>()
        listOf("a", "b", "c", "d").forEach(h::push)
        h.back()  // at c
        h.removeIf { it == "b" || it == "d" }
        assertEquals("a", h.back())
        assertEquals("c", h.forward())
        assertNull(h.forward())
        assertNull(SlideHistory<String>().back())
    }
}
