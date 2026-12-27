package com.hubpc.client

import okhttp3.HttpUrl
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.MediaType
import okhttp3.MediaType.Companion.toMediaType
import org.json.JSONObject
import java.io.InputStream
import java.io.OutputStream
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.security.MessageDigest
import java.security.cert.X509Certificate
import javax.net.ssl.KeyManager
import javax.net.ssl.SSLContext
import javax.net.ssl.TrustManager
import javax.net.ssl.X509TrustManager

/** Protocollo HTTPS della cartella privata. Non dipende dalle API Android. */
class PrivateFolderClient(
    hosts: List<String>,
    private val port: Int,
    fingerprint: String,
    keyManagers: Array<KeyManager>? = null,
) {
    data class Entry(val name: String, val directory: Boolean, val size: Long, val modified: Long)

    private val hosts = hosts.toList()
    private val fp = fingerprint.lowercase()
    private val http: OkHttpClient
    @Volatile private var selectedHost: String? = null

    init {
        require(hosts.isNotEmpty() && port in 1..65535 && fp.matches(Regex("[0-9a-f]{64}")))
        val trust = object : X509TrustManager {
            override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
            override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?) = Unit
            override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) {
                val cert = chain?.firstOrNull() ?: throw java.security.cert.CertificateException("Certificato server mancante")
                val digest = MessageDigest.getInstance("SHA-256").digest(cert.encoded).joinToString("") { "%02x".format(it) }
                if (digest != fp) throw java.security.cert.CertificateException("Impronta del certificato PC non valida")
            }
        }
        val context = SSLContext.getInstance("TLS").apply { init(keyManagers, arrayOf<TrustManager>(trust), null) }
        http = OkHttpClient.Builder()
            .sslSocketFactory(context.socketFactory, trust)
            .hostnameVerifier { _, _ -> true }
            .followRedirects(false).followSslRedirects(false)
            .connectTimeout(3, java.util.concurrent.TimeUnit.SECONDS)
            .readTimeout(60, java.util.concurrent.TimeUnit.SECONDS)
            .writeTimeout(60, java.util.concurrent.TimeUnit.SECONDS)
            .build()
    }

    /** Certificato DER codificato in Base64 dal chiamante. */
    fun pair(secret: String, name: String, certificateBase64: String): String =
        pairJson(JSONObject().put("secret", secret).put("name", name).put("cert", certificateBase64))

    private fun pairJson(json: JSONObject): String = requestJson("POST", "pair", null, json.toString().toByteArray()).optString("pc", "PC")

    fun list(path: String): List<Entry> {
        val array = requestJson("GET", "list", path).getJSONArray("entries")
        return (0 until array.length()).map { i ->
            val item = array.getJSONObject(i)
            Entry(item.getString("name"), item.getBoolean("dir"), item.optLong("size"), item.optLong("mtime"))
        }
    }

    fun download(path: String, output: OutputStream) {
        val response = execute("GET", "file", path)
        val staged = File.createTempFile("connexus-private-", ".download")
        try {
            response.use {
                checkResponse(it)
                val body = it.body ?: throw java.io.IOException("Risposta del file vuota")
                val expected = body.contentLength()
                var total = 0L
                FileOutputStream(staged).use { stagedOutput ->
                    body.byteStream().use { input ->
                        val buffer = ByteArray(64 * 1024)
                        while (true) {
                            val count = input.read(buffer)
                            if (count < 0) break
                            stagedOutput.write(buffer, 0, count)
                            total += count
                        }
                    }
                }
                if (expected >= 0 && total != expected) throw java.io.IOException("Download incompleto")
            }
            FileInputStream(staged).use { it.copyTo(output) }
        } finally { staged.delete() }
    }

    /** Miniatura JPEG, o null se il PC non ha un'anteprima di quel file. */
    fun thumbnail(path: String, size: Int = 256): ByteArray? {
        val host = selectedHost ?: reachableHost("GET", "thumb", path)   // niente sonda per ogni miniatura
        val url = HttpUrl.Builder().scheme("https").host(host).port(port).addPathSegment("thumb")
            .addQueryParameter("path", path).addQueryParameter("size", size.toString()).build()
        http.newCall(Request.Builder().url(url).build()).execute().use { response ->
            if (response.code == 404) return null
            checkResponse(response)
            val body = response.body ?: return null
            if (body.contentLength() > 2 * 1024 * 1024) return null
            return body.bytes()
        }
    }

    /** Lo stesso client (certificato e impronta) per il lettore video. */
    val httpClient: OkHttpClient get() = http

    fun url(path: String): String {
        val host = selectedHost ?: reachableHost("GET", "file", path)
        return HttpUrl.Builder().scheme("https").host(host).port(port).addPathSegment("file")
            .addQueryParameter("path", path).build().toString()
    }

    /** Un file intero in memoria, senza passare dal disco. */
    fun bytes(path: String, max: Long = 40L * 1024 * 1024): ByteArray {
        http.newCall(Request.Builder().url(url(path)).build()).execute().use { response ->
            checkResponse(response)
            val body = response.body ?: throw java.io.IOException("Risposta del file vuota")
            val expected = body.contentLength()
            if (expected < 0 || expected > max) throw java.io.IOException("File troppo grande da mostrare")
            return body.bytes()          // OkHttp segnala da se' un file arrivato a meta'
        }
    }

    fun upload(path: String, input: InputStream, length: Long): String {
        require(length >= 0)
        val host = reachableHost("PUT", "file", path)
        val body = object : RequestBody() {
            override fun contentType(): MediaType? = null
            override fun contentLength(): Long = length
            override fun writeTo(sink: okio.BufferedSink) {
                input.use {
                    val buffer = ByteArray(64 * 1024)
                    var remaining = length
                    while (remaining > 0) {
                        val read = it.read(buffer, 0, minOf(buffer.size.toLong(), remaining).toInt())
                        if (read < 0) throw java.io.IOException("File sorgente incompleto")
                        sink.write(buffer, 0, read)
                        remaining -= read
                    }
                    if (it.read() != -1) throw java.io.IOException("Dimensione del file non valida")
                }
            }
        }
        val response = http.newCall(request(host, "PUT", "file", path, body)).execute()
        response.use { checkResponse(it); return JSONObject(it.body?.string().orEmpty()).optString("name", "") }
    }

    private fun requestJson(method: String, endpoint: String, path: String?, bytes: ByteArray? = null): JSONObject {
        val body = bytes?.let { object : RequestBody() {
            override fun contentType(): MediaType = "application/json; charset=utf-8".toMediaType()
            override fun contentLength() = it.size.toLong()
            override fun writeTo(sink: okio.BufferedSink) { sink.write(it) }
        } }
        val response = execute(method, endpoint, path, body)
        response.use { checkResponse(it); return JSONObject(it.body?.string().orEmpty()) }
    }

    private fun execute(method: String, endpoint: String, path: String?, body: RequestBody? = null): okhttp3.Response {
        val host = reachableHost(method, endpoint, path)
        return http.newCall(request(host, method, endpoint, path, body)).execute()
    }

    private fun reachableHost(@Suppress("UNUSED_PARAMETER") method: String, @Suppress("UNUSED_PARAMETER") endpoint: String, @Suppress("UNUSED_PARAMETER") path: String?): String {
        val order = listOfNotNull(selectedHost) + hosts.filter { it != selectedHost }
        var last: Exception? = null
        for (host in order) {
            try {
                http.newCall(request(host, "GET", "", null)).execute().use { selectedHost = host }
                // La sonda e' una richiesta HTTPS sulla stessa origine; il corpo d'upload non e' stato consumato.
                return host
            } catch (e: Exception) { last = e }
        }
        throw java.io.IOException("PC non raggiungibile: deve essere acceso; fuori casa attiva Tailscale", last)
    }

    private fun request(host: String, method: String, endpoint: String, path: String?, body: RequestBody? = null): Request {
        val urlBuilder = HttpUrl.Builder().scheme("https").host(host).port(port).addPathSegment(endpoint)
        if (path != null) urlBuilder.addQueryParameter("path", path)
        return Request.Builder().url(urlBuilder.build()).method(method, body).build()
    }

    private fun checkResponse(response: okhttp3.Response) {
        if (response.isSuccessful) return
        val message = try { JSONObject(response.body?.string().orEmpty()).optString("error") } catch (_: Exception) { "Errore HTTP ${response.code}" }
        throw java.io.IOException(message.ifBlank { "Errore HTTP ${response.code}" })
    }

    companion object {
        data class Pairing(val hosts: List<String>, val port: Int, val fingerprint: String, val secret: String)
        fun parseQr(text: String?): Pairing? {
            if (text.isNullOrBlank()) return null
            return try {
                val uri = java.net.URI(text)
                if (uri.scheme != "connexus" || uri.rawAuthority != "private" || uri.rawFragment != null) return null
                val params = linkedMapOf<String, MutableList<String>>()
                for (part in (uri.rawQuery ?: return null).split('&')) {
                    val p = part.split('=', limit = 2)
                    if (p.size != 2 || p[0] !in setOf("h", "p", "fp", "s")) return null
                    val value = java.net.URLDecoder.decode(p[1], "UTF-8")
                    params.getOrPut(p[0]) { mutableListOf() }.add(value)
                }
                val hosts = params["h"] ?: return null
                if (hosts.isEmpty() || params.any { (key, values) -> values.size != if (key == "h") hosts.size else 1 }) return null
                if (params.keys != setOf("h", "p", "fp", "s")) return null
                if (hosts.any { !it.matches(Regex("^[A-Za-z0-9.-]{3,100}$")) }) return null
                val port = params["p"]!!.single().toIntOrNull()?.takeIf { it in 1..65535 } ?: return null
                val fp = params["fp"]!!.single().lowercase().takeIf { it.matches(Regex("^[0-9a-f]{64}$")) } ?: return null
                val secret = params["s"]!!.single().takeIf { it.matches(Regex("^[A-Za-z0-9_-]{20,128}$")) } ?: return null
                Pairing(hosts, port, fp, secret)
            } catch (_: Exception) { null }
        }
    }
}
