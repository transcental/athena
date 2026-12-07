package dev.transcental.athena

import org.json.JSONObject

/** Where feedback about athena has got to, from athena-hub: its status and the agent's one-line note, never what was sent. */
object FeedbackNews {
    data class Item(val id: String, val status: String, val note: String)

    /** Newest first, as the hub sends them. */
    fun parse(json: JSONObject): List<Item> {
        val items = json.optJSONArray("items") ?: return emptyList()
        return (0 until items.length()).mapNotNull { i ->
            val o = items.optJSONObject(i) ?: return@mapNotNull null
            val id = o.optString("id")
            if (id.isEmpty()) null else Item(id, o.optString("status"), if (o.isNull("note")) "" else o.optString("note"))
        }
    }

    /**
     * What to say on screen about the newest change since [before], or null if there's nothing new.
     * The first list after a start ([before] null) is old news.
     */
    fun caption(before: List<Item>?, now: List<Item>): String? {
        if (before == null) return null
        val known = before.associateBy { it.id }
        return now.firstNotNullOfOrNull { item ->
            if (known[item.id]?.status == item.status) null
            else when (item.status) {
                "received" -> "New feedback received"
                "building" -> if (item.note.isEmpty()) "Building some feedback" else "Building: ${item.note}"
                "shipped" -> if (item.note.isEmpty()) "Feedback shipped" else "Shipped: ${item.note}"
                else -> null
            }
        }
    }
}
