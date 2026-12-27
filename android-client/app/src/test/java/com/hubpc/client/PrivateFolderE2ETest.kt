package com.hubpc.client

import org.json.JSONObject
import org.junit.Assume
import org.junit.Assert.*
import org.junit.Test
import java.io.ByteArrayOutputStream
import java.io.File
import java.security.KeyStore
import java.security.MessageDigest
import javax.net.ssl.KeyManager
import javax.net.ssl.X509KeyManager

class PrivateFolderE2ETest {
    @Test fun trasferimentoConMutualTls() {
        val configFile = File("build/pf-e2e.json")
        Assume.assumeTrue(configFile.isFile)
        val config = JSONObject(configFile.readText())
        val store = KeyStore.getInstance("PKCS12")
        File(config.getString("p12")).inputStream().use { store.load(it, "test".toCharArray()) }
        val aliases = mutableListOf<String>()
        val enumeration = store.aliases()
        while (enumeration.hasMoreElements()) aliases += enumeration.nextElement()
        val alias = aliases.first { store.isKeyEntry(it) }
        val cert = store.getCertificate(alias) as java.security.cert.X509Certificate
        val km = object : X509KeyManager {
            override fun getClientAliases(keyType: String?, issuers: Array<out java.security.Principal>?) = arrayOf(alias)
            override fun chooseClientAlias(keyType: Array<out String>?, issuers: Array<out java.security.Principal>?, socket: java.net.Socket?) = alias
            override fun getCertificateChain(a: String?) = if (a == alias) arrayOf(cert) else null
            override fun getPrivateKey(a: String?) = if (a == alias) store.getKey(alias, "test".toCharArray()) as java.security.PrivateKey else null
            override fun getServerAliases(keyType: String?, issuers: Array<out java.security.Principal>?) = null
            override fun chooseServerAlias(keyType: String?, issuers: Array<out java.security.Principal>?, socket: java.net.Socket?) = null
        }
        val client = PrivateFolderClient(listOf(config.getString("host")), config.getInt("port"), config.getString("fp"), arrayOf(km as KeyManager))
        val unpaired = PrivateFolderClient(listOf(config.getString("host")), config.getInt("port"), config.getString("fp"))
        unpaired.pair(config.getString("secret"), "Test telefono", java.util.Base64.getEncoder().encodeToString(cert.encoded))
        val entries = client.list("")
        assertTrue(entries.any { it.name == "ciao.txt" && !it.directory })
        assertTrue(entries.any { it.name == "foto" && it.directory })
        val preview = client.thumbnail("foto.png")!!
        assertEquals(0xFF.toByte(), preview[0]); assertEquals(0xD8.toByte(), preview[1])
        assertNull(client.thumbnail("ciao.txt"))
        // galleria: foto in memoria, copertina dell'album e pezzi di file come li chiede il lettore video
        assertArrayEquals("ciao dal PC".toByteArray(), client.bytes("ciao.txt"))
        assertNotNull(client.thumbnail("foto"))
        client.httpClient.newCall(okhttp3.Request.Builder().url(client.url("ciao.txt")).header("Range", "bytes=5-7").build())
            .execute().use { assertEquals(206, it.code); assertEquals("dal", it.body!!.string()) }
        val downloaded = ByteArrayOutputStream()
        client.download("ciao.txt", downloaded)
        assertEquals("ciao dal PC", downloaded.toString("UTF-8"))
        client.upload("dal-telefono.txt", "ciao dal telefono".byteInputStream(), "ciao dal telefono".toByteArray().size.toLong())
        val wrongFp = MessageDigest.getInstance("SHA-256").digest("wrong".toByteArray()).joinToString("") { "%02x".format(it) }
        try { PrivateFolderClient(listOf(config.getString("host")), config.getInt("port"), wrongFp, arrayOf(km as KeyManager)).list(""); fail("Impronta errata accettata") }
        catch (_: Exception) { }
        try { unpaired.list(""); fail("Client senza certificato accettato") }
        catch (_: Exception) { }
    }
}
