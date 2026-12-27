package com.hubpc.client

import android.content.Intent
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Typeface
import android.net.Uri
import android.os.Bundle
import android.provider.OpenableColumns
import android.util.LruCache
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.FileProvider
import androidx.core.content.res.ResourcesCompat
import androidx.recyclerview.widget.GridLayoutManager
import androidx.recyclerview.widget.RecyclerView
import com.hubpc.client.databinding.ActivityPrivateFolderBinding
import java.io.File
import java.io.FileOutputStream
import java.util.concurrent.Executors
import javax.net.ssl.KeyManager

class PrivateFolderActivity : AppCompatActivity() {
    private lateinit var binding: ActivityPrivateFolderBinding
    private val worker = Executors.newSingleThreadExecutor()
    @Volatile private var alive = false
    private var busy = false
    private var afterWork: (() -> Unit)? = null
    private var folderPath = ""
    private var pendingDownload: String? = null
    private var pendingOpen = false
    private var config: PrivateFolderClient.Companion.Pairing? = null

    // Miniature: in coda a parte (non bloccano apri/salva/carica) e solo in memoria, mai sul telefono.
    private val previews = Executors.newFixedThreadPool(3)
    private val bitmaps = object : LruCache<String, Bitmap>(24 * 1024 * 1024) {
        override fun sizeOf(key: String, value: Bitmap) = value.byteCount
    }
    private var items: List<PrivateFolderClient.Entry> = emptyList()
    private val tiles = Tiles()
    private var shownPath: String? = null
    private val scrollPositions = HashMap<String, android.os.Parcelable>()

    private val scanner = registerForActivityResult(com.journeyapps.barcodescanner.ScanContract()) { result ->
        val pairing = PrivateFolderClient.parseQr(result.contents) ?: run {
            if (result.contents != null) message("Codice QR non valido")
            return@registerForActivityResult
        }
        config = pairing
        PrivateSession.client = null
        pair(pairing)
    }
    private val chooseUpload = registerForActivityResult(ActivityResultContracts.GetContent()) { uri -> if (uri != null) upload(uri) }
    private val chooseSave = registerForActivityResult(ActivityResultContracts.CreateDocument("application/octet-stream")) { uri ->
        val remote = pendingDownload
        if (uri != null && remote != null) downloadToUri(remote, uri)
        pendingDownload = null
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        binding = ActivityPrivateFolderBinding.inflate(layoutInflater)
        setContentView(binding.root)
        binding.gridPrivate.layoutManager = GridLayoutManager(this, 3)
        binding.gridPrivate.adapter = tiles
        alive = true
        onBackPressedDispatcher.addCallback(this, object : androidx.activity.OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (folderPath.isEmpty()) finish()
                else if (!busy) open(folderPath.substringBeforeLast('/', ""))
            }
        })
        File(cacheDir, "private").apply { deleteRecursively(); mkdirs() }
        binding.buttonScanPrivate.setOnClickListener { scanner.launch(PairingQr.scanOptions()) }
        binding.buttonPrivateRefresh.setOnClickListener { refresh() }
        binding.buttonPrivateUpload.setOnClickListener { chooseUpload.launch("*/*") }
        binding.buttonPrivateUnpair.setOnClickListener { confirmUnpair() }
        val prefs = getSharedPreferences(PREFS, MODE_PRIVATE)
        val hosts = prefs.getStringSet("hosts", emptySet()).orEmpty().toList()
        val port = prefs.getInt("port", 0)
        val fp = prefs.getString("fp", null)
        if (hosts.isNotEmpty() && port in 1..65535 && fp != null) {
            config = PrivateFolderClient.Companion.Pairing(hosts, port, fp, "")
            showConnected(prefs.getString("pc", "PC").orEmpty())
            refresh()
        } else renderUnpaired()
    }

    override fun onDestroy() { alive = false; worker.shutdownNow(); previews.shutdownNow(); super.onDestroy() }

    private fun pair(pairing: PrivateFolderClient.Companion.Pairing) {
        runWork("Abbinamento al PC...") {
            val cert = PrivateFolderKeys.certificate()
            val name = PrivateFolderClient(pairing.hosts, pairing.port, pairing.fingerprint)
                .pair(pairing.secret, android.os.Build.MODEL ?: "Telefono", android.util.Base64.encodeToString(cert.encoded, android.util.Base64.NO_WRAP))
            val saved = pairing.copy(secret = "")
            runOnUiThread {
                getSharedPreferences(PREFS, MODE_PRIVATE).edit().putStringSet("hosts", saved.hosts.toSet())
                    .putInt("port", saved.port).putString("fp", saved.fingerprint).putString("pc", name).apply()
                config = saved
                showConnected(name)
                afterWork = { refresh() }
            }
        }
    }

    /** Un solo client per tutta la schermata: collegamenti riusati e niente sonda per ogni miniatura. */
    private fun client(): PrivateFolderClient {
        PrivateSession.client?.let { return it }
        val c = config ?: error("Prima abbina il telefono al PC")
        return PrivateFolderClient(c.hosts, c.port, c.fingerprint, arrayOf(PrivateFolderKeys.keyManager() as KeyManager))
            .also { PrivateSession.client = it }
    }

    private fun open(path: String) {
        binding.gridPrivate.layoutManager?.onSaveInstanceState()?.let { scrollPositions[folderPath] = it }
        folderPath = path
        refresh()
    }

    private fun refresh() {
        if (config == null) return
        val wanted = folderPath
        runWork("Aggiornamento...") {
            val entries = client().list(wanted)
            // cartelle per nome, poi i file dal piu' recente come in una galleria
            val sorted = entries.filter { it.directory }.sortedBy { it.name.lowercase() } +
                entries.filter { !it.directory }.sortedByDescending { it.modified }
            runOnUiThread {
                if (!alive) return@runOnUiThread
                binding.textPrivatePath.text = "/$wanted"
                items = sorted
                tiles.notifyDataSetChanged()
                if (shownPath != wanted) {
                    val saved = scrollPositions[wanted]
                    if (saved != null) binding.gridPrivate.layoutManager?.onRestoreInstanceState(saved)
                    else binding.gridPrivate.scrollToPosition(0)
                    shownPath = wanted
                }
                busy = false
                val photos = sorted.count { !it.directory && PrivateSession.isMedia(it.name) }
                binding.textPrivateStatus.text = if (sorted.isEmpty()) "Cartella vuota." else "${sorted.count { it.directory }} album · $photos foto e video"
            }
        }
    }

    private fun pathOf(entry: PrivateFolderClient.Entry) =
        listOf(folderPath, entry.name).filter { it.isNotEmpty() }.joinToString("/")

    private fun tapped(entry: PrivateFolderClient.Entry) {
        val path = pathOf(entry)
        if (entry.directory) { if (!busy) open(path) }
        else if (PrivateSession.isMedia(entry.name)) {
            val media = items.filter { !it.directory && PrivateSession.isMedia(it.name) }
            PrivateSession.media = media.map { PrivateSession.Media(pathOf(it), it) }
            startActivity(Intent(this, PrivateViewerActivity::class.java).putExtra("at", media.indexOf(entry)))
        } else askFileAction(entry.name, path)
    }

    private class Tile(val frame: FrameLayout, val picture: ImageView, val sign: TextView, val label: TextView) :
        RecyclerView.ViewHolder(frame) {
        var key = ""
    }

    private inner class Tiles : RecyclerView.Adapter<Tile>() {
        override fun getItemCount() = items.size

        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): Tile {
            val side = (if (parent.width > 0) parent.width else resources.displayMetrics.widthPixels) / 3
            val mono = ResourcesCompat.getFont(parent.context, R.font.share_tech_mono) ?: Typeface.MONOSPACE
            val frame = FrameLayout(parent.context).apply {
                layoutParams = RecyclerView.LayoutParams(-1, side)
                setPadding(dp(1), dp(1), dp(1), dp(1))
            }
            val sign = TextView(parent.context).apply {
                gravity = Gravity.CENTER
                textSize = 28f
                setTextColor(getColor(R.color.cyan_glow))
                setBackgroundColor(0x22FFFFFF)
            }
            val picture = ImageView(parent.context).apply { scaleType = ImageView.ScaleType.CENTER_CROP }
            val label = TextView(parent.context).apply {
                typeface = mono
                textSize = 10f
                maxLines = 2
                ellipsize = android.text.TextUtils.TruncateAt.END
                setTextColor(getColor(R.color.hud_white))
                setBackgroundColor(0x99000000.toInt())
                setPadding(dp(6), dp(3), dp(6), dp(3))
            }
            frame.addView(sign, FrameLayout.LayoutParams(-1, -1))
            frame.addView(picture, FrameLayout.LayoutParams(-1, -1))
            frame.addView(label, FrameLayout.LayoutParams(-1, -2, Gravity.BOTTOM))
            return Tile(frame, picture, sign, label)
        }

        override fun onBindViewHolder(holder: Tile, position: Int) {
            val entry = items[position]
            val path = pathOf(entry)
            val media = !entry.directory && PrivateSession.isMedia(entry.name)
            val video = media && PrivateSession.isVideo(entry.name)
            val key = "$path|${entry.size}|${entry.modified}"
            holder.key = key
            holder.sign.text = if (entry.directory) "▤" else if (video) "▶" else "▢"
            holder.label.text = if (entry.directory) entry.name else if (video) "▶ ${formatSize(entry.size)}" else entry.name
            holder.label.visibility = if (media && !video) View.GONE else View.VISIBLE
            holder.picture.setImageDrawable(null)
            holder.frame.contentDescription = entry.name
            holder.frame.setOnClickListener { tapped(entry) }
            holder.frame.setOnLongClickListener {
                if (entry.directory) false else { askFileAction(entry.name, path); true }
            }
            if (!media && !entry.directory) return
            bitmaps.get(key)?.let { holder.picture.setImageBitmap(it); return }
            val connection = PrivateSession.client ?: return
            previews.execute {
                if (holder.key != key) return@execute          // cella gia' passata ad altro
                val bitmap = try {
                    connection.thumbnail(path)?.let { BitmapFactory.decodeByteArray(it, 0, it.size) }
                } catch (e: Exception) { null } ?: return@execute
                runOnUiThread {
                    bitmaps.put(key, bitmap)
                    if (alive && holder.key == key) holder.picture.setImageBitmap(bitmap)
                }
            }
        }
    }

    private fun askFileAction(name: String, path: String) {
        AlertDialog.Builder(this).setTitle(name).setItems(arrayOf("APRI", "SALVA SUL TELEFONO")) { _, which ->
            if (which == 0) { pendingOpen = true; download(path) }
            else { pendingDownload = path; chooseSave.launch(name) }
        }.show()
    }

    private fun dp(value: Int) = (value * resources.displayMetrics.density).toInt()

    private fun download(path: String) {
        runWork("Download in corso...") {
            val dir = File(cacheDir, "private").apply { mkdirs() }
            val safe = path.substringAfterLast('/').replace(Regex("[^A-Za-z0-9._-]"), "_")
            val temp = File(dir, "$safe.part")
            val target = File(dir, safe)
            try {
                FileOutputStream(temp).use { client().download(path, it) }
                if (!temp.renameTo(target)) throw java.io.IOException("Impossibile salvare il file in cache")
                if (pendingOpen) {
                    pendingOpen = false
                    val uri = FileProvider.getUriForFile(this, "$packageName.fileprovider", target)
                    val intent = Intent(Intent.ACTION_VIEW).setDataAndType(uri, contentResolver.getType(uri) ?: "*/*")
                        .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                    runOnUiThread {
                        if (alive) try { startActivity(intent) } catch (e: android.content.ActivityNotFoundException) {
                            message("Nessuna app per aprire questo file: usa Salva sul telefono")
                        }
                    }
                }
                setStatus("Download completato.")
            } catch (e: Exception) { temp.delete(); throw e }
        }
    }

    private fun downloadToUri(path: String, uri: Uri) {
        runWork("Salvataggio sul telefono...") {
            val output = contentResolver.openOutputStream(uri) ?: error("Impossibile scrivere il file selezionato")
            output.use { client().download(path, it) }
            setStatus("File salvato sul telefono.")
        }
    }

    private fun upload(uri: Uri) {
        runWork("Preparazione upload...") {
            val name = queryName(uri).replace(Regex("[/\\\\]"), "_").ifBlank { "file" }
            val temp = File(cacheDir, "private/upload-${System.nanoTime()}")
            try {
                contentResolver.openInputStream(uri)?.use { input -> temp.outputStream().use { input.copyTo(it) } }
                    ?: error("Impossibile leggere il file selezionato")
                val remote = listOf(folderPath, name).filter { it.isNotEmpty() }.joinToString("/")
                temp.inputStream().use { client().upload(remote, it, temp.length()) }
                runOnUiThread { afterWork = { refresh() } }
            } finally { temp.delete() }
        }
    }

    private fun queryName(uri: Uri): String {
        contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { cursor ->
            if (cursor.moveToFirst()) cursor.getString(0)?.takeIf { it.isNotBlank() }?.let { return it }
        }
        return "file-${System.currentTimeMillis()}"
    }

    private fun runWork(label: String, action: () -> Unit) {
        if (busy) return
        busy = true
        binding.textPrivateStatus.text = label
        worker.execute {
            try { action() } catch (e: Exception) {
                runOnUiThread { if (alive) binding.textPrivateStatus.text = e.message ?: "Operazione non riuscita" }
            } finally { runOnUiThread { if (alive) { busy = false; afterWork?.also { afterWork = null }?.invoke() } } }
        }
    }

    private fun showConnected(name: String) {
        binding.textPrivateStatus.text = "Cartella privata di $name"
        binding.buttonScanPrivate.visibility = View.GONE
        binding.privateConnectedPanel.visibility = View.VISIBLE
    }

    private fun renderUnpaired() {
        binding.textPrivateStatus.text = "Sul PC apri File & Rete → Cartella privata → Abbina telefono."
        binding.buttonScanPrivate.visibility = View.VISIBLE
        binding.privateConnectedPanel.visibility = View.GONE
    }

    private fun confirmUnpair() {
        AlertDialog.Builder(this).setTitle("Scollega telefono").setMessage("Rimuovere l'abbinamento con questo PC?")
            .setPositiveButton("Scollega") { _, _ ->
                PrivateFolderKeys.delete()
                getSharedPreferences(PREFS, MODE_PRIVATE).edit().clear().apply()
                config = null; folderPath = ""; shownPath = null; scrollPositions.clear()
                items = emptyList(); tiles.notifyDataSetChanged(); bitmaps.evictAll()
                PrivateSession.client = null; PrivateSession.media = emptyList(); renderUnpaired()
            }.setNegativeButton("Annulla", null).show()
    }

    private fun message(text: String) = Toast.makeText(this, text, Toast.LENGTH_LONG).show()
    private fun setStatus(text: String) { runOnUiThread { if (alive) binding.textPrivateStatus.text = text } }
    private fun formatSize(bytes: Long): String = when { bytes < 1024 -> "$bytes B"; bytes < 1024 * 1024 -> "${bytes / 1024} KB"; else -> "${bytes / (1024 * 1024)} MB" }

    companion object { private const val PREFS = "private_folder" }
}
