package com.hubpc.client

import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.provider.OpenableColumns
import android.view.View
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.FileProvider
import com.hubpc.client.databinding.ActivityPrivateFolderBinding
import com.hubpc.client.ui.Hud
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

    private val scanner = registerForActivityResult(com.journeyapps.barcodescanner.ScanContract()) { result ->
        val pairing = PrivateFolderClient.parseQr(result.contents) ?: run {
            if (result.contents != null) message("Codice QR non valido")
            return@registerForActivityResult
        }
        config = pairing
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
        alive = true
        onBackPressedDispatcher.addCallback(this, object : androidx.activity.OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (folderPath.isEmpty()) finish()
                else if (!busy) { folderPath = folderPath.substringBeforeLast('/', ""); refresh() }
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

    override fun onDestroy() { alive = false; worker.shutdownNow(); super.onDestroy() }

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

    private fun client(): PrivateFolderClient {
        val c = config ?: error("Prima abbina il telefono al PC")
        return PrivateFolderClient(c.hosts, c.port, c.fingerprint, arrayOf(PrivateFolderKeys.keyManager() as KeyManager))
    }

    private fun refresh() {
        if (config == null) return
        runWork("Aggiornamento elenco...") {
            val entries = client().list(folderPath)
            runOnUiThread {
                binding.textPrivatePath.text = "/" + folderPath
                binding.layoutPrivateEntries.removeAllViews()
                if (folderPath.isNotEmpty()) binding.layoutPrivateEntries.addView(Hud.entryRow(this, "..", true) { folderPath = folderPath.substringBeforeLast('/', ""); refresh() })
                entries.sortedWith(compareBy({ !it.directory }, { it.name.lowercase() })).forEach { entry ->
                    binding.layoutPrivateEntries.addView(Hud.entryRow(this, entry.name, entry.directory, if (entry.directory) "cartella" else formatSize(entry.size)) {
                        if (entry.directory) { folderPath = listOf(folderPath, entry.name).filter { it.isNotEmpty() }.joinToString("/"); refresh() }
                        else AlertDialog.Builder(this).setTitle(entry.name).setItems(arrayOf("APRI", "SALVA SUL TELEFONO")) { _, which ->
                            val path = listOf(folderPath, entry.name).filter { it.isNotEmpty() }.joinToString("/")
                            if (which == 0) { pendingOpen = true; download(path) }
                            else { pendingDownload = path; chooseSave.launch(entry.name) }
                        }.show()
                    })
                }
                busy = false
                binding.textPrivateStatus.text = "Collegato al PC."
            }
        }
    }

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
                config = null; folderPath = ""; renderUnpaired()
            }.setNegativeButton("Annulla", null).show()
    }

    private fun message(text: String) = Toast.makeText(this, text, Toast.LENGTH_LONG).show()
    private fun setStatus(text: String) { runOnUiThread { if (alive) binding.textPrivateStatus.text = text } }
    private fun formatSize(bytes: Long): String = when { bytes < 1024 -> "$bytes B"; bytes < 1024 * 1024 -> "${bytes / 1024} KB"; else -> "${bytes / (1024 * 1024)} MB" }

    companion object { private const val PREFS = "private_folder" }
}
