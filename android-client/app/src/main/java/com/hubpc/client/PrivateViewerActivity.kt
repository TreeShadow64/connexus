package com.hubpc.client

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Color
import android.graphics.Matrix
import android.media.ExifInterface
import android.os.Bundle
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.widget.FrameLayout
import android.widget.TextView
import android.widget.Toast
import androidx.annotation.OptIn
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.media3.common.MediaItem
import androidx.media3.common.PlaybackException
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.datasource.okhttp.OkHttpDataSource
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.exoplayer.source.DefaultMediaSourceFactory
import androidx.media3.ui.PlayerView
import androidx.recyclerview.widget.RecyclerView
import androidx.viewpager2.widget.ViewPager2
import java.io.ByteArrayInputStream
import java.util.concurrent.Executors

/** Visore a tutto schermo: si scorre tra foto e video della cartella. Le foto stanno solo in memoria e i
 * video arrivano a pezzi dal PC mentre si guardano: sul telefono non resta nulla. */
@OptIn(UnstableApi::class)
class PrivateViewerActivity : AppCompatActivity() {
    private lateinit var pager: ViewPager2
    private lateinit var title: TextView
    private var player: ExoPlayer? = null
    private var screen: PlayerView? = null      // la pagina a cui e' attaccato il lettore
    private val worker = Executors.newFixedThreadPool(2)
    private var media: List<PrivateSession.Media> = emptyList()
    private var current = 0
    @Volatile private var alive = true

    private class Page(val frame: FrameLayout) : RecyclerView.ViewHolder(frame) {
        var key = ""
        var video: PlayerView? = null
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val client = PrivateSession.client
        media = PrivateSession.media
        if (client == null || media.isEmpty()) { finish(); return }
        current = (savedInstanceState?.getInt("at") ?: intent.getIntExtra("at", 0)).coerceIn(0, media.lastIndex)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)

        pager = ViewPager2(this)
        title = TextView(this).apply {
            setTextColor(Color.WHITE)
            setBackgroundColor(0x99000000.toInt())
            setPadding(32, 24, 32, 24)
            textSize = 13f
            maxLines = 1
        }
        val root = FrameLayout(this).apply {
            setBackgroundColor(Color.BLACK)
            addView(pager, FrameLayout.LayoutParams(-1, -1))
            addView(title, FrameLayout.LayoutParams(-1, -2, Gravity.TOP))
        }
        setContentView(root)
        ViewCompat.setOnApplyWindowInsetsListener(root) { view, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars())
            view.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            insets
        }

        pager.adapter = Pages(client)
        pager.setCurrentItem(current, false)
        pager.registerOnPageChangeCallback(object : ViewPager2.OnPageChangeCallback() {
            override fun onPageSelected(position: Int) {
                current = position
                pager.isUserInputEnabled = true
                showTitle()
                pager.post { playCurrent() }
            }
        })
        showTitle()
    }

    private fun showTitle() {
        title.text = "${current + 1} / ${media.size}   ${media[current].entry.name}"
    }

    private fun page(position: Int) =
        (pager.getChildAt(0) as? RecyclerView)?.findViewHolderForAdapterPosition(position) as? Page

    /** Un solo lettore: si sposta sulla pagina visibile, se e' un video. */
    private fun playCurrent() {
        val holder = page(current)
        val video = media.getOrNull(current)?.takeIf { it.video }
        player?.stop()
        screen?.player = null
        screen = null
        if (video == null || holder == null) return
        val client = PrivateSession.client ?: return
        val exo = player ?: ExoPlayer.Builder(this)
            .setMediaSourceFactory(DefaultMediaSourceFactory(OkHttpDataSource.Factory(client.httpClient)))
            .build().also { created ->
                player = created
                created.addListener(object : Player.Listener {
                    override fun onPlayerError(error: PlaybackException) {
                        Toast.makeText(this@PrivateViewerActivity, "Questo video non si può riprodurre qui: tienilo premuto nella griglia per aprirlo con un'altra app", Toast.LENGTH_LONG).show()
                    }
                })
            }
        holder.video?.let { view ->
            view.player = exo
            screen = view
            worker.execute {
                val url = try { client.url(video.path) } catch (e: Exception) { null } ?: return@execute
                runOnUiThread {
                    if (alive && media.getOrNull(current) === video) {
                        exo.setMediaItem(MediaItem.fromUri(url))
                        exo.prepare()
                        exo.play()
                    }
                }
            }
        }
    }

    private inner class Pages(private val client: PrivateFolderClient) : RecyclerView.Adapter<Page>() {
        override fun getItemCount() = media.size
        override fun getItemViewType(position: Int) = if (media[position].video) 1 else 0

        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): Page {
            val frame = FrameLayout(parent.context).apply { layoutParams = RecyclerView.LayoutParams(-1, -1) }
            val holder = Page(frame)
            if (viewType == 1) {
                holder.video = PlayerView(parent.context).apply {
                    setShowBuffering(PlayerView.SHOW_BUFFERING_WHEN_PLAYING)
                    setShowNextButton(false)
                    setShowPreviousButton(false)
                    setControllerVisibilityListener(PlayerView.ControllerVisibilityListener { title.visibility = it })
                }
                frame.addView(holder.video, FrameLayout.LayoutParams(-1, -1))
            } else {
                frame.addView(ZoomImageView(parent.context).apply {
                    onZoomChanged = { zoomed -> pager.isUserInputEnabled = !zoomed }
                    onTap = { title.visibility = if (title.visibility == View.VISIBLE) View.GONE else View.VISIBLE }
                }, FrameLayout.LayoutParams(-1, -1))
            }
            return holder
        }

        override fun onBindViewHolder(holder: Page, position: Int) {
            val item = media[position]
            holder.key = item.path
            if (item.video) {
                holder.video?.player = null
                if (position == current) pager.post { playCurrent() }
                return
            }
            val image = holder.frame.getChildAt(0) as ZoomImageView
            image.setImageDrawable(null)
            worker.execute {
                if (holder.key != item.path) return@execute
                // prima l'anteprima (arriva subito), poi la foto vera
                val preview = try {
                    client.thumbnail(item.path, 1024)?.let { BitmapFactory.decodeByteArray(it, 0, it.size) }
                } catch (e: Exception) { null }
                if (preview != null) show(holder, item.path, image, preview)
                if (holder.key != item.path) return@execute
                try {
                    decode(client.bytes(item.path))?.let { show(holder, item.path, image, it) }
                } catch (e: Exception) {
                    if (preview == null) runOnUiThread {
                        if (alive) Toast.makeText(this@PrivateViewerActivity, e.message ?: "Foto non leggibile", Toast.LENGTH_SHORT).show()
                    }
                } catch (e: OutOfMemoryError) { /* resta l'anteprima */ }
            }
        }
    }

    private fun show(holder: Page, key: String, image: ZoomImageView, bitmap: Bitmap) {
        runOnUiThread { if (alive && holder.key == key) image.setImageBitmap(bitmap) }
    }

    /** Ridotta a misura di schermo (con margine per lo zoom) e raddrizzata come dice la fotocamera. */
    private fun decode(data: ByteArray): Bitmap? {
        val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeByteArray(data, 0, data.size, bounds)
        var sample = 1
        while (maxOf(bounds.outWidth, bounds.outHeight) / sample > 3200) sample *= 2
        val bitmap = BitmapFactory.decodeByteArray(data, 0, data.size, BitmapFactory.Options().apply { inSampleSize = sample })
            ?: return null
        val orientation = try {
            ExifInterface(ByteArrayInputStream(data)).getAttributeInt(ExifInterface.TAG_ORIENTATION, 1)
        } catch (e: Exception) { 1 }
        val turn = Matrix()
        when (orientation) {
            2 -> turn.postScale(-1f, 1f)
            3 -> turn.postRotate(180f)
            4 -> turn.postScale(1f, -1f)
            5 -> { turn.postRotate(90f); turn.postScale(-1f, 1f) }
            6 -> turn.postRotate(90f)
            7 -> { turn.postRotate(270f); turn.postScale(-1f, 1f) }
            8 -> turn.postRotate(270f)
            else -> return bitmap
        }
        return Bitmap.createBitmap(bitmap, 0, 0, bitmap.width, bitmap.height, turn, true)
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        outState.putInt("at", current)
    }

    override fun onPause() {
        player?.pause()
        super.onPause()
    }

    override fun onDestroy() {
        alive = false
        worker.shutdownNow()
        player?.release()
        player = null
        super.onDestroy()
    }
}
