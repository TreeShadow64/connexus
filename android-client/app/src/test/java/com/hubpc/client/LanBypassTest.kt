package com.hubpc.client

import com.hubpc.client.vpn.LanBypass
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class LanBypassTest {
    private fun toLong(ip: String) = ip.split(".").fold(0L) { acc, part -> acc * 256 + part.toLong() }

    private fun routed(ip: String) = LanBypass.ALL_BUT_HOME.any {
        val (base, bits) = it.split("/")
        val shift = 32 - bits.toInt()
        (toLong(ip) shr shift) == (toLong(base) shr shift)
    }

    @Test
    fun laReteDiCasaRestaFuoriDalTunnel() {
        listOf("192.168.0.1", "192.168.1.50", "192.168.255.255").forEach { assertFalse(it, routed(it)) }
    }

    @Test
    fun tuttoIlRestoPassaDalTunnel() {
        listOf("1.1.1.1", "8.8.8.8", "10.2.0.1", "172.16.0.1", "192.167.255.255", "192.169.0.0", "223.5.5.5")
            .forEach { assertTrue(it, routed(it)) }
        val covered = LanBypass.ALL_BUT_HOME.sumOf { 1L shl (32 - it.split("/")[1].toInt()) }
        assertEquals((1L shl 32) - (1L shl 16), covered)     // nessun buco e nessuna sovrapposizione
    }

    @Test
    fun riscriveLaRigaDellaConfigurazione() {
        val out = LanBypass.apply("[Peer]\r\nAllowedIPs = 0.0.0.0/0, ::/0\r\nEndpoint = 1.2.3.4:51820\r\n")
        assertFalse(out.contains("0.0.0.0/0"))
        assertTrue(out.contains("::/0"))
        assertTrue(out.contains("Endpoint = 1.2.3.4:51820"))
    }
}
