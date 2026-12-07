package dev.transcental.athena

import android.content.Context
import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.Path
import android.graphics.RectF
import android.util.AttributeSet
import android.view.View
import kotlin.math.abs
import kotlin.math.min

/** The moon as it looks tonight from the northern hemisphere, in the night clock's warm colours. */
class MoonView(context: Context, attrs: AttributeSet?) : View(context, attrs) {
    /** From [Moon.fraction]. */
    var fraction = 0.0
        set(value) {
            if (field == value) return
            field = value
            invalidate()
        }

    private val dark = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = 0xFF3A332C.toInt() }
    private val light = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = 0xFFD8C4AE.toInt() }
    /** Keeps the whole disc visible near new moon and over bright photos. */
    private val rim = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = 0xFF7D7063.toInt()
        style = Paint.Style.STROKE
        strokeWidth = RIM_PX
    }
    private val sea = Paint(Paint.ANTI_ALIAS_FLAG).apply { color = 0x30000000 }
    private val lit = Path()
    private val oval = RectF()

    override fun onDraw(canvas: Canvas) {
        val r = min(width, height) / 2f - RIM_PX
        if (r <= 0f) return
        canvas.save()
        canvas.translate(width / 2f, height / 2f)
        canvas.drawCircle(0f, 0f, r, dark)

        // The lit limb down the right, then back up along the terminator (half an ellipse)
        val edge = (Moon.terminator(fraction) * r).toFloat()
        val rx = abs(edge).coerceAtLeast(0.01f)
        lit.rewind()
        oval.set(-r, -r, r, r)
        lit.arcTo(oval, -90f, 180f, true)
        oval.set(-rx, -r, rx, r)
        lit.arcTo(oval, 90f, if (edge > 0) -180f else 180f, false)
        lit.close()
        canvas.save()
        if (fraction > 0.5) canvas.scale(-1f, 1f)
        canvas.drawPath(lit, light)
        canvas.restore()

        // A few seas, so a full moon doesn't look like a plain dot
        canvas.drawCircle(-0.3f * r, -0.35f * r, 0.28f * r, sea)
        canvas.drawCircle(0.3f * r, -0.2f * r, 0.2f * r, sea)
        canvas.drawCircle(-0.1f * r, 0.4f * r, 0.17f * r, sea)
        canvas.drawCircle(0f, 0f, r, rim)
        canvas.restore()
    }

    companion object {
        private const val RIM_PX = 2f
    }
}
