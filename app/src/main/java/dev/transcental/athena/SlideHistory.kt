package dev.transcental.athena

/**
 * The photos shown lately, so a swipe can go back and then forward again. Going forward from the newest one is
 * the slideshow's own business (the next photo in the shuffle), which [push] then records.
 */
class SlideHistory<T>(private val max: Int = 30) {
    private val shown = ArrayList<T>()
    private var at = -1

    /** The photo after the current one, if the slideshow went back; null at the newest. */
    fun forward(): T? = if (at < shown.size - 1) shown[++at] else null

    /** The photo before the current one, or null at the oldest kept. */
    fun back(): T? = if (at > 0) shown[--at] else null

    /** A new photo from the shuffle: it becomes the newest, and anything ahead of the current one is dropped. */
    fun push(item: T) {
        while (shown.size > at + 1) shown.removeAt(shown.size - 1)
        shown += item
        if (shown.size > max) shown.removeAt(0)
        at = shown.size - 1
    }

    /** Forgets what's ahead of the current photo, so the slideshow goes on with the shuffle (new photos, say). */
    fun dropAhead() {
        while (shown.size > at + 1) shown.removeAt(shown.size - 1)
    }

    /**
     * The current photo couldn't be shown: forget it, and step to the one still on screen, which is the one
     * before it after going forward ([wentBack] false) or the one after it after going back.
     */
    fun failed(wentBack: Boolean) {
        if (at !in shown.indices) return
        shown.removeAt(at)
        if (!wentBack) at -= 1
        at = at.coerceIn(-1, shown.size - 1)
    }

    /** Photos that have left the album. Positions count, not equality: the same photo can be in here twice. */
    fun removeIf(gone: (T) -> Boolean) {
        var newAt = at
        var currentGone = false
        val kept = ArrayList<T>()
        for ((index, item) in shown.withIndex()) {
            if (gone(item)) {
                if (index < at) newAt -= 1 else if (index == at) currentGone = true
            } else kept += item
        }
        if (kept.size == shown.size) return
        shown.clear()
        shown += kept
        // If the current one went, the one before it stands in
        at = (if (currentGone) newAt - 1 else newAt).coerceIn(-1, shown.size - 1)
    }
}
