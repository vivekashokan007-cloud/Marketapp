package com.marketradar.app

import java.net.URI

/** Only the exact application document can carry the synchronous native bridge. */
internal object TrustedPwaRoute {
    private const val HOST = "vivekashokan007-cloud.github.io"
    fun permits(url: String?): Boolean = try {
        val u = URI(url ?: "")
        u.scheme == "https" && u.host == HOST && u.rawUserInfo == null &&
            u.port == -1 && u.rawPath in setOf("/MarketVivi/", "/MarketVivi/index.html")
    } catch (_: Exception) { false }
}
