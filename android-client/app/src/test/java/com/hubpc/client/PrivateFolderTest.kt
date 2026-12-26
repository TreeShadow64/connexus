package com.hubpc.client

import org.junit.Assert.*
import org.junit.Test

class PrivateFolderTest {
    @Test fun parserQrRigoroso() {
        val fp = "a".repeat(64)
        val secret = "s".repeat(20)
        val parsed = PrivateFolderClient.parseQr("connexus://private?h=casa.example&h=100.64.0.2&p=8775&fp=$fp&s=$secret")
        assertNotNull(parsed)
        assertEquals(listOf("casa.example", "100.64.0.2"), parsed!!.hosts)
        assertNull(PrivateFolderClient.parseQr("connexus://private?h=pc.local&p=8775&fp=abc&s=$secret"))
        assertNull(PrivateFolderClient.parseQr("http://private?h=pc.local&p=8775&fp=$fp&s=$secret"))
        assertNull(PrivateFolderClient.parseQr("connexus://private?h=pc.local&p=65536&fp=$fp&s=$secret"))
    }
}
