package com.marketradar.app

import android.app.Application
import org.robolectric.RuntimeEnvironment
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import java.util.Base64

// Isolate filesystem/preferences from production Application startup workers.
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28, 35], application = Application::class)
class BrokerTokenStateTest {
    @Test fun rejectedCredentialCannotBeResurrectedByOldWebStorage() {
        val prefs = RuntimeEnvironment.getApplication().getSharedPreferences("token-test",0)
        prefs.edit().clear().commit()
        assertTrue(BrokerTokenState.set(prefs,"fake-first",1000))
        assertNull(BrokerTokenState.verifiedAt(prefs,1000))
        BrokerTokenState.verified(prefs,"fake-first",1100)
        assertEquals(1100L,BrokerTokenState.verifiedAt(prefs,1200))
        assertTrue(BrokerTokenState.reject(prefs,"fake-first"))
        assertEquals("",BrokerTokenState.usable(prefs,1400))
        assertFalse(BrokerTokenState.set(prefs,"fake-first",1500))
        assertTrue(BrokerTokenState.set(prefs,"fake-new",1600))
        assertFalse(BrokerTokenState.reject(prefs,"fake-first"))
        assertEquals("fake-new",BrokerTokenState.usable(prefs,1700))
        assertNull(BrokerTokenState.verifiedAt(prefs,1700))
    }

    @Test fun explicitPastExpiryNeverBecomesReady() {
        val prefs = RuntimeEnvironment.getApplication().getSharedPreferences("token-expiry",0)
        prefs.edit().clear().commit()
        val payload = Base64.getUrlEncoder().withoutPadding().encodeToString("""{"exp":2}""".toByteArray())
        val token = "e30.$payload.fake"
        assertTrue(BrokerTokenState.set(prefs,token,1000))
        assertEquals("",BrokerTokenState.usable(prefs,2000))
        assertFalse(BrokerTokenState.set(prefs,token,2000))
    }
    @Test fun unchangedAcceptedTokenDoesNotWakeALiveMonitor() {
        assertFalse(BrokerTokenState.shouldWake("same", " same ", true))
        assertTrue(BrokerTokenState.shouldWake("same", "new", true))
        assertTrue(BrokerTokenState.shouldWake("same", "same", false))
    }
}
