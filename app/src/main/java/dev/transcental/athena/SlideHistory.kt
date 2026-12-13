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

    /** Photos that have left the album. */
    fun removeIf(gone: (T) -> Boolean) {
        val current = shown.getOrNull(at)
        shown.removeAll(gone)
        at = if (current != null && current in shown) shown.indexOf(current) else shown.size - 1
    }
}
