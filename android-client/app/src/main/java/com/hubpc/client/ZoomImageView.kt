package com.hubpc.client

import android.annotation.SuppressLint
import android.content.Context
import android.graphics.Matrix
import android.graphics.drawable.Drawable
import android.view.GestureDetector
import android.view.MotionEvent
import android.view.ScaleGestureDetector
import androidx.appcompat.widget.AppCompatImageView
import kotlin.math.max
import kotlin.math.min

/** Foto a tutto schermo come in una galleria: due dita o doppio tocco per ingrandire, poi si trascina. */
class ZoomImageView(context: Context) : AppCompatImageView(context) {
    var onZoomChanged: (Boolean) -> Unit = {}
    var onTap: () -> Unit = {}

    private val base = Matrix()
    private var zoom = 1f
    private var moveX = 0f
    private var moveY = 0f

    init { scaleType = ScaleType.MATRIX }

    private val pinch = ScaleGestureDetector(context, object : ScaleGestureDetector.SimpleOnScaleGestureListener() {
        override fun onScale(detector: ScaleGestureDetector): Boolean {
            zoomTo(zoom * detector.scaleFactor, detector.focusX, detector.focusY)
            return true
        }
    })
    private val gestures = GestureDetector(context, object : GestureDetector.SimpleOnGestureListener() {
        override fun onDown(e: MotionEvent) = true
        override fun onSingleTapConfirmed(e: MotionEvent): Boolean { onTap(); return true }
        override fun onDoubleTap(e: MotionEvent): Boolean {
            zoomTo(if (zoom > 1.01f) 1f else 2.5f, e.x, e.y)
            return true
        }
        override fun onScroll(e1: MotionEvent?, e2: MotionEvent, distanceX: Float, distanceY: Float): Boolean {
            if (zoom <= 1.01f) return false
            moveX -= distanceX
            moveY -= distanceY
            apply()
            return true
        }
    })

    @SuppressLint("ClickableViewAccessibility")
    override fun onTouchEvent(event: MotionEvent): Boolean {
        // con due dita, o da ingrandita, il gesto e' della foto e non dello scorrimento tra foto
        parent?.requestDisallowInterceptTouchEvent(event.pointerCount > 1 || zoom > 1.01f)
        pinch.onTouchEvent(event)
        gestures.onTouchEvent(event)
        return true
    }

    override fun setImageDrawable(drawable: Drawable?) {
        super.setImageDrawable(drawable)
        reset()
    }

    override fun onSizeChanged(w: Int, h: Int, oldw: Int, oldh: Int) {
        super.onSizeChanged(w, h, oldw, oldh)
        reset()
    }

    fun reset() {
        val image = drawable ?: return
        val w = width.toFloat()
        val h = height.toFloat()
        if (w <= 0 || h <= 0 || image.intrinsicWidth <= 0) return
        val scale = min(w / image.intrinsicWidth, h / image.intrinsicHeight)
        base.reset()
        base.postScale(scale, scale)
        base.postTranslate((w - image.intrinsicWidth * scale) / 2, (h - image.intrinsicHeight * scale) / 2)
        zoom = 1f; moveX = 0f; moveY = 0f
        imageMatrix = base
        onZoomChanged(false)
    }

    private fun zoomTo(target: Float, focusX: Float, focusY: Float) {
        val next = max(1f, min(target, 6f))
        val ratio = next / zoom
        // il punto sotto le dita resta fermo
        moveX = (moveX - (focusX - width / 2f)) * ratio + (focusX - width / 2f)
        moveY = (moveY - (focusY - height / 2f)) * ratio + (focusY - height / 2f)
        zoom = next
        apply()
        onZoomChanged(zoom > 1.01f)
    }

    private fun apply() {
        val image = drawable ?: return
        val scale = min(width / image.intrinsicWidth.toFloat(), height / image.intrinsicHeight.toFloat()) * zoom
        val spareX = max(0f, (image.intrinsicWidth * scale - width) / 2)
        val spareY = max(0f, (image.intrinsicHeight * scale - height) / 2)
        moveX = moveX.coerceIn(-spareX, spareX)
        moveY = moveY.coerceIn(-spareY, spareY)
        imageMatrix = Matrix(base).apply {
            postScale(zoom, zoom, width / 2f, height / 2f)
            postTranslate(moveX, moveY)
        }
    }
}
