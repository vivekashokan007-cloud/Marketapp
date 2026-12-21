package com.marketradar.app

import org.junit.Assert.*
import org.junit.Test

class TrustedPwaRouteTest {
    @Test fun onlyExactHttpsApplicationDocumentsAreTrusted() {
        val base = "https://vivekashokan007-cloud.github.io"
        for (url in listOf("$base/MarketVivi/", "$base/MarketVivi/index.html?x=1#trade"))
            assertTrue(url, TrustedPwaRoute.permits(url))
        for (url in listOf(null, "http://vivekashokan007-cloud.github.io/MarketVivi/",
            "$base/MarketVivi/../Other/", "$base/MarketVivi/%2e%2e/Other/", "$base/Other/",
            "$base/MarketVivi/evil.html", "https://vivekashokan007-cloud.github.io.evil.test/MarketVivi/",
            "https://evil.test@vivekashokan007-cloud.github.io/MarketVivi/",
            "https://vivekashokan007-cloud.github.io:8443/MarketVivi/", "file:///MarketVivi/index.html",
            "data:text/html,untrusted", "javascript:alert(1)"))
            assertFalse(url, TrustedPwaRoute.permits(url))
    }
}
