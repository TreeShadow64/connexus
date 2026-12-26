package com.hubpc.client

import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import java.math.BigInteger
import java.security.KeyStore
import java.security.KeyPairGenerator
import java.security.cert.X509Certificate
import java.util.Calendar
import javax.net.ssl.X509KeyManager
import javax.security.auth.x500.X500Principal

/** Chiave client non esportabile conservata nell'AndroidKeyStore. */
object PrivateFolderKeys {
    const val ALIAS = "connexus_private_folder"

    fun ensureKey() {
        val store = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        if (store.containsAlias(ALIAS)) return
        val start = Calendar.getInstance()
        val end = Calendar.getInstance().apply { add(Calendar.YEAR, 20) }
        val spec = KeyGenParameterSpec.Builder(ALIAS, KeyProperties.PURPOSE_SIGN)
            .setAlgorithmParameterSpec(java.security.spec.ECGenParameterSpec("secp256r1"))
            .setDigests(KeyProperties.DIGEST_NONE, KeyProperties.DIGEST_SHA256, KeyProperties.DIGEST_SHA384, KeyProperties.DIGEST_SHA512)
            .setCertificateSubject(X500Principal("CN=Connexus Telefono"))
            .setCertificateSerialNumber(BigInteger.ONE)
            .setCertificateNotBefore(start.time).setCertificateNotAfter(end.time)
            .build()
        KeyPairGenerator.getInstance(KeyProperties.KEY_ALGORITHM_EC, "AndroidKeyStore").apply { initialize(spec); generateKeyPair() }
    }

    fun certificate(): X509Certificate {
        ensureKey()
        val store = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        return store.getCertificate(ALIAS) as X509Certificate
    }

    fun keyManager(): X509KeyManager {
        ensureKey()
        val store = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        return object : X509KeyManager {
            override fun getClientAliases(keyType: String?, issuers: Array<out java.security.Principal>?): Array<String> = arrayOf(ALIAS)
            override fun chooseClientAlias(keyType: Array<out String>?, issuers: Array<out java.security.Principal>?, socket: java.net.Socket?): String = ALIAS
            override fun getCertificateChain(alias: String?): Array<X509Certificate>? = if (alias == ALIAS) arrayOf(store.getCertificate(ALIAS) as X509Certificate) else null
            override fun getPrivateKey(alias: String?): java.security.PrivateKey? = if (alias == ALIAS) store.getKey(ALIAS, null) as java.security.PrivateKey else null
            override fun getServerAliases(keyType: String?, issuers: Array<out java.security.Principal>?): Array<String>? = null
            override fun chooseServerAlias(keyType: String?, issuers: Array<out java.security.Principal>?, socket: java.net.Socket?): String? = null
        }
    }

    fun delete() {
        val store = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        if (store.containsAlias(ALIAS)) store.deleteEntry(ALIAS)
    }
}
