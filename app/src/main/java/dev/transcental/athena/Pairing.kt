package dev.transcental.athena

import android.graphics.Bitmap
import android.graphics.Color
import com.google.zxing.BarcodeFormat
import com.google.zxing.EncodeHintType
import com.google.zxing.qrcode.QRCodeWriter
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject

/** Short-lived codes from athena-hub that let a phone pair, or a visitor open the upload page. */
object Pairing {
    data class Code(val code: String, val url: String, val expiresAt: Long)

    /** Blocking; call off the main thread. */
    fun newCode(config: Config): Code {
        val request = Request.Builder().url("${config.hubUrl}/v1/frame/pairing-codes")
            .header("Authorization", "Bearer ${config.hubToken}")
            .post("".toRequestBody("application/json".toMediaType())).build()
        Http.client.newCall(request).execute().use { r ->
            if (r.code == 429) throw RuntimeException("Too many codes this hour. Try again later.")
            if (!r.isSuccessful) throw RuntimeException("Couldn't get a code (HTTP ${r.code})")
            val json = JSONObject(r.body.string())
            return Code(json.getString("code"), json.getString("url"),
                System.currentTimeMillis() + json.getLong("expiresInS") * 1000)
        }
    }

    fun qr(text: String, size: Int): Bitmap {
        val matrix = QRCodeWriter().encode(text, BarcodeFormat.QR_CODE, size, size, mapOf(EncodeHintType.MARGIN to 1))
        val pixels = IntArray(size * size) { i -> if (matrix.get(i % size, i / size)) Color.BLACK else Color.WHITE }
        return Bitmap.createBitmap(pixels, size, size, Bitmap.Config.RGB_565)
    }
}
