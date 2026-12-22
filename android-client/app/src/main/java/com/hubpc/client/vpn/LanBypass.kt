package com.hubpc.client.vpn

/** La VPN deve proteggere il traffico verso internet, non isolare il telefono da casa: senza questa
 * eccezione anche i pacchetti per il PC (192.168.x.x) finiscono nel tunnel e Connexus risulta offline.
 * WireGuard non ha "escludi": si elencano tutte le reti TRANNE 192.168.0.0/16 (10.0.0.0/8 resta nel
 * tunnel perche' ci sta il DNS di Proton). */
object LanBypass {
    val ALL_BUT_HOME = listOf(
        "0.0.0.0/1", "128.0.0.0/2", "192.0.0.0/9", "192.128.0.0/11", "192.160.0.0/13",
        "192.169.0.0/16", "192.170.0.0/15", "192.172.0.0/14", "192.176.0.0/12", "192.192.0.0/10",
        "193.0.0.0/8", "194.0.0.0/7", "196.0.0.0/6", "200.0.0.0/5", "208.0.0.0/4", "224.0.0.0/3",
    )

    private val line = Regex("(?im)^([ \\t]*AllowedIPs[ \\t]*=[ \\t]*)(.*?)[ \\t\\r]*$")

    fun apply(config: String): String = line.replace(config) { match ->
        val routes = match.groupValues[2].split(",").map { it.trim() }
        if ("0.0.0.0/0" !in routes) return@replace match.value     // config gia' mirata: non si tocca
        val rest = routes.filter { it != "0.0.0.0/0" }
        match.groupValues[1] + (ALL_BUT_HOME + rest).joinToString(", ")
    }
}
