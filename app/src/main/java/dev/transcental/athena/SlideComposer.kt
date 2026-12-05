package dev.transcental.athena

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.Rect
import android.graphics.RectF
import java.io.File

/**
 * Turns a photo into one ready-to-show 1280x800 bitmap, so the GPU only ever fades
 * between two screen-sized images.
 *  - Photos are shown whole over a soft blurred copy of themselves, like the stock frame
 *    software. Only photos almost exactly the screen's shape are cropped to fill it.
 */
object SlideComposer {
    const val WIDTH = 1280
    const val HEIGHT = 800
    private const val MAX_CROP_LOSS = 0.03f

    fun compose(file: File): Bitmap? {
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeFile(file.path, bounds)
        val w = bounds.outWidth
        val h = bounds.outHeight
        if (w <= 0 || h <= 0) return null

        val screenRatio = WIDTH.toFloat() / HEIGHT
        val ratio = w.toFloat() / h
        val cropLoss = 1f - minOf(ratio, screenRatio) / maxOf(ratio, screenRatio)
        val fill = cropLoss <= MAX_CROP_LOSS

        // Scale the photo will be drawn at, then the largest power-of-2 subsample that stays above it
        val scale = if (fill) maxOf(WIDTH.toFloat() / w, HEIGHT.toFloat() / h)
        else minOf(WIDTH.toFloat() / w, HEIGHT.toFloat() / h)
        var sample = 1
        while (scale * sample * 2 <= 1f) sample *= 2

        val photo = BitmapFactory.decodeFile(file.path, BitmapFactory.Options().apply {
            inSampleSize = sample
            inPreferredConfig = Bitmap.Config.ARGB_8888
        }) ?: return null

        val out = Bitmap.createBitmap(WIDTH, HEIGHT, Bitmap.Config.ARGB_8888)
        val canvas = Canvas(out)
        val paint = Paint(Paint.FILTER_BITMAP_FLAG or Paint.ANTI_ALIAS_FLAG)
        val pw = photo.width.toFloat()
        val ph = photo.height.toFloat()

        if (fill) {
            val s = maxOf(WIDTH / pw, HEIGHT / ph)
            val dw = pw * s
            val dh = ph * s
            canvas.drawBitmap(photo, null, RectF((WIDTH - dw) / 2, (HEIGHT - dh) / 2, (WIDTH + dw) / 2, (HEIGHT + dh) / 2), paint)
        } else {
            drawBlurredBackground(canvas, photo, paint)
            val s = minOf(WIDTH / pw, HEIGHT / ph)
            val dw = pw * s
            val dh = ph * s
            canvas.drawBitmap(photo, null, RectF((WIDTH - dw) / 2, (HEIGHT - dh) / 2, (WIDTH + dw) / 2, (HEIGHT + dh) / 2), paint)
        }
        photo.recycle()
        out.prepareToDraw()
        return out
    }

    /** A tiny copy of the photo, blurred and stretched to fill the screen, slightly dimmed. */
    private fun drawBlurredBackground(canvas: Canvas, photo: Bitmap, paint: Paint) {
        val small = Bitmap.createScaledBitmap(photo, 96, 60, true)
        boxBlur(small, 2)
        canvas.drawBitmap(small, null, Rect(0, 0, WIDTH, HEIGHT), paint)
        small.recycle()
        canvas.drawColor(Color.argb(40, 0, 0, 0))
    }

    private fun boxBlur(bmp: Bitmap, radius: Int) {
        val w = bmp.width
        val h = bmp.height
        val px = IntArray(w * h)
        bmp.getPixels(px, 0, w, 0, 0, w, h)
        val tmp = IntArray(w * h)
        repeat(2) {
            blurPass(px, tmp, w, h, radius, horizontal = true)
            blurPass(tmp, px, w, h, radius, horizontal = false)
        }
        bmp.setPixels(px, 0, w, 0, 0, w, h)
    }

    private fun blurPass(src: IntArray, dst: IntArray, w: Int, h: Int, r: Int, horizontal: Boolean) {
        val lines = if (horizontal) h else w
        val len = if (horizontal) w else h
        for (line in 0 until lines) {
            for (i in 0 until len) {
                var rs = 0; var gs = 0; var bs = 0; var n = 0
                for (k in -r..r) {
                    val j = (i + k).coerceIn(0, len - 1)
                    val c = if (horizontal) src[line * w + j] else src[j * w + line]
                    rs += (c shr 16) and 0xFF; gs += (c shr 8) and 0xFF; bs += c and 0xFF; n++
                }
                val idx = if (horizontal) line * w + i else i * w + line
                dst[idx] = Color.rgb(rs / n, gs / n, bs / n)
            }
        }
    }
}
