package dev.transcental.athena

import org.json.JSONObject

/**
 * Where a photo was taken, as a short place name for the slideshow ("Edinburgh, United Kingdom").
 * Only Immich's reverse-geocoded names are used, never coordinates; a photo without them has no place.
 */
object PhotoPlace {
    private const val MAX_LENGTH = 60

    /** The place for an Immich asset's exifInfo, or "" when it has none. */
    fun from(exif: JSONObject?): String {
        if (exif == null) return ""
        val city = field(exif, "city")
        val state = field(exif, "state")
        val country = field(exif, "country")
        val local = city.ifEmpty { state }
        val place = listOf(local, country).filter { it.isNotEmpty() }.distinct().joinToString(", ")
        return if (place.length <= MAX_LENGTH) place else place.take(MAX_LENGTH - 1).trimEnd() + "…"
    }

    // optString turns JSON null into "null"
    private fun field(o: JSONObject, key: String): String =
        if (o.isNull(key)) "" else o.optString(key).filterNot(Char::isISOControl).trim()
}
