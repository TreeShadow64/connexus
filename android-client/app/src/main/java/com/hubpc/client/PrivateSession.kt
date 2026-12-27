package com.hubpc.client

/** Quello che la griglia passa al visore: resta in memoria (migliaia di nomi non stanno in un Intent). */
object PrivateSession {
    class Media(val path: String, val entry: PrivateFolderClient.Entry) {
        val video = isVideo(entry.name)
    }

    @Volatile var client: PrivateFolderClient? = null
    var media: List<Media> = emptyList()

    private val VIDEO = setOf("mp4", "mov", "mkv", "webm", "avi", "3gp", "m4v")
    private val IMAGE = setOf("jpg", "jpeg", "png", "gif", "webp", "bmp", "heic")
    private fun extension(name: String) = name.substringAfterLast('.', "").lowercase()
    fun isVideo(name: String) = extension(name) in VIDEO
    fun isMedia(name: String) = extension(name) in VIDEO || extension(name) in IMAGE
}
