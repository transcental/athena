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

    @Test fun theSamePhotoTwiceDoesNotSendItBackInTime() {
        val h = SlideHistory<String>()
        listOf("x", "a", "b", "x").forEach(h::push)  // a small album comes round again
        h.removeIf { false }
        h.removeIf { it == "gone" }
        assertNull(h.forward())
        assertEquals("b", h.back())
        h.removeIf { it == "a" }
        assertEquals("x", h.back())
        assertEquals("b", h.forward())
        assertEquals("x", h.forward())
        assertNull(h.forward())
    }

    @Test fun losingTheCurrentPhotoFallsBackToTheOneBefore() {
        val h = SlideHistory<String>()
        listOf("a", "b", "c").forEach(h::push)
        h.back()  // at b
        h.removeIf { it == "b" }
        assertEquals("c", h.forward())
        assertEquals("a", h.back())
    }

    @Test fun aPhotoThatWontShowIsSkipped() {
        val h = SlideHistory<String>()
        listOf("a", "b", "c").forEach(h::push)  // c failed after going forward: b is on screen
        h.failed(wentBack = false)
        assertEquals("a", h.back())
        assertEquals("b", h.forward())
        assertNull(h.forward())
        h.push("d")
        h.back()
        h.back()  // a failed after going back: b is on screen
        h.failed(wentBack = true)
        assertNull(h.back())
        assertEquals("d", h.forward())
    }

    @Test fun newPhotosCutInAfterGoingBack() {
        val h = SlideHistory<String>()
        listOf("a", "b", "c").forEach(h::push)
        h.back()
        h.dropAhead()
        assertNull(h.forward())
        h.push("new")
        assertEquals("b", h.back())
    }
}
