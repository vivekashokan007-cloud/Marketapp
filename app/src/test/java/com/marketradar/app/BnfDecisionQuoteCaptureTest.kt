package com.marketradar.app

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class BnfDecisionQuoteCaptureTest {
    private val keys = setOf("NSE_FO|1", "NSE_FO|2")

    @Test fun partialOrWrongTokensNeverCountAsACompleteBatch() {
        val data = JSONObject("""{"a":{"instrument_token":"NSE_FO|1"},"b":{"instrument_token":"NSE_FO|3"},"other":null}""")
        assertFalse(data.containsInstruments(keys))
        data.put("b", JSONObject().put("instrument_token", "NSE_FO|1"))
        assertFalse(data.containsInstruments(keys))
        data.put("b", JSONObject().put("instrument_token", "NSE_FO|2"))
        assertTrue(data.containsInstruments(keys))
    }

    @Test fun onlyDurablyPublishedResponsesMakeUpTheFrozenBook() {
        val book = BnfDecisionBook(101)
        book.published("listing")
        book.published("options")
        assertEquals(BnfDecisionCaptureStatus.CAPTURE_FAILED, book.seal(keys, true, true).status)
        book.published("context")
        val snapshot = book.seal(keys, true, true)
        book.published("unrelated")
        assertEquals(BnfDecisionCaptureStatus.READY, snapshot.status)
        assertEquals(listOf("listing", "options", "context"), snapshot.ids)
        assertEquals(101L, JSONObject(snapshot.json()).getLong("started_ms"))
    }

    @Test fun incompleteAndFailedBooksCannotEmitReady() {
        val book = BnfDecisionBook(101)
        listOf("listing", "options", "context").forEach(book::published)
        assertEquals(BnfDecisionCaptureStatus.OPTION_MASTER_UNAVAILABLE, book.seal(emptySet(), true, true).status)
        assertEquals(BnfDecisionCaptureStatus.OPTION_QUOTES_UNAVAILABLE, book.seal(keys, false, true).status)
        assertEquals(BnfDecisionCaptureStatus.SPOT_QUOTE_UNAVAILABLE, book.seal(keys, true, false).status)
        book.published("context")
        assertEquals(BnfDecisionCaptureStatus.CAPTURE_FAILED, book.seal(keys, true, true).status)
        book.timeout()
        assertEquals(BnfDecisionCaptureStatus.CAPTURE_TIMEOUT, book.seal(keys, false, false).status)
    }
    @Test fun boundedRefreshAfterSlowPreparationDoesNotMoveSlotOrUseFutureClocks() {
        val w=BnfPollSchedule.windowForKey("2026-12-18|1")
        val b=BnfDecisionCapture(BnfDecisionCaptureStatus.READY,w.startMs, sealedMs=w.startMs+20_000)
        assertFalse(BnfCaptureFreshness.shouldRefresh(b,w.startMs+30_000,w))
        assertTrue(BnfCaptureFreshness.shouldRefresh(b,w.startMs+95_000,w))
        assertFalse(BnfCaptureFreshness.shouldRefresh(b,w.startMs+200_000,w))
        assertFalse(BnfCaptureFreshness.shouldRefresh(b,w.startMs+10_000,w))
        assertFalse(BnfCaptureFreshness.shouldRefresh(b.copy(status=BnfDecisionCaptureStatus.CAPTURE_FAILED),w.startMs+95_000,w))
        assertFalse(BnfCaptureFreshness.shouldRefresh(b,w.endMs,w))
    }
    @Test fun failedRefreshRetainsOriginalAndSuccessfulRefreshReplacesIt() {
        val first=BnfDecisionCapture(BnfDecisionCaptureStatus.READY,10, listOf("original"),sealedMs=20)
        for (status in BnfDecisionCaptureStatus.values()) {
            val refreshed=BnfDecisionCapture(status,30,listOf("refresh"),sealedMs=40)
            assertEquals(if(status==BnfDecisionCaptureStatus.READY) refreshed else first,
                BnfCaptureFreshness.choose(first,refreshed))
        }
        // This selection grants no price-freshness or admission authority.
        assertEquals(listOf("original"),first.ids)
    }
}
