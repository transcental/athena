package dev.transcental.athena

import android.util.Log
import okhttp3.Request
import org.json.JSONObject

/**
 * Software factory stats from pictor's read-only /v1/factory endpoint, reached over the
 * tailnet through the frame's tailscaled HTTP proxy. Unknown or missing fields are tolerated.
 */
class Factory {
    data class Agent(val project: String, val status: String, val sinceS: Long)
    data class Window(val label: String, val usedPct: Int, val resetsAt: String)
    data class Stats(
        val working: Int,
        val waiting: Int,
        val idle: Int,
        val agents: List<Agent>,
        val windows: List<Window>,
        val tempC: Double?,
        val cpuPct: Double?,
        val memUsedPct: Int?,
        val undervoltage: Boolean,
        val fetchedAt: Long,
    )

    @Volatile var stats: Stats? = null; private set
    @Volatile var lastError: String? = null; private set

    fun sync(config: Config) {
        try {
            val client = if (config.factoryProxy.isNotEmpty()) Http.viaProxy(config.factoryProxy) else Http.client
            val body = client.newCall(Request.Builder().url(config.factoryUrl).build()).execute().use { response ->
                if (!response.isSuccessful) throw RuntimeException("factory HTTP ${response.code}")
                response.body.string()
            }
            stats = parse(JSONObject(body))
            lastError = null
        } catch (e: Exception) {
            Log.w(TAG, "factory sync failed", e)
            lastError = e.message ?: e.javaClass.simpleName
        }
    }

    private fun parse(root: JSONObject): Stats {
        val agents = root.optJSONObject("agents") ?: JSONObject()
        val items = agents.optJSONArray("items")
        val usage = root.optJSONObject("usage") ?: JSONObject()
        val windows = usage.optJSONArray("windows")
        val system = root.optJSONObject("system") ?: JSONObject()
        return Stats(
            working = agents.optInt("working"),
            waiting = agents.optInt("needsInput"),
            idle = agents.optInt("idle"),
            agents = (0 until (items?.length() ?: 0)).map {
                val a = items!!.getJSONObject(it)
                Agent(a.optString("project", "?"), a.optString("status"), a.optLong("sinceS"))
            },
            windows = (0 until (windows?.length() ?: 0)).map {
                val w = windows!!.getJSONObject(it)
                Window(w.optString("label"), w.optInt("usedPct"), w.optString("resetsAt"))
            },
            tempC = system.optDouble("tempC").takeIf { !it.isNaN() },
            cpuPct = system.optDouble("cpuPct").takeIf { !it.isNaN() },
            memUsedPct = system.optInt("memUsedPct", -1).takeIf { it >= 0 },
            undervoltage = system.optJSONObject("throttled")?.optBoolean("now") ?: false,
            fetchedAt = System.currentTimeMillis(),
        )
    }

    companion object {
        private const val TAG = "athena"
    }
}
