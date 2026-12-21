package com.marketradar.app

import android.app.Application
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.ByteArrayInputStream
import java.nio.file.Files
import java.time.LocalDate

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28,35], application = Application::class)
class BnfAuditRuntimeTest {
    private val day="2026-12-18"
    @Test fun evidenceFailureDoesNotConsumeAnUnexecutedAttemptOrStopNextSlot() {
        val root=Files.createTempDirectory("bnf-ledger-isolation").toFile()
        try {
            val ledger=File(root,BnfSlotLedger.DIRECTORY).apply{mkdirs()}
            File(ledger,"$day.json").writeText("{corrupt json")
            File(root,BnfRawCapture.DIRECTORY).writeText("staging unavailable")
            val a=BnfPollSchedule.windowForKey("$day|1")
            assertTrue(BnfSlotLedger.record(root,a.key,"started",a.startMs+1000))
            assertEquals(1,BnfSlotLedger.progress(root,a.key)!!.attempts)
            val b=BnfPollSchedule.windowForKey("$day|2")
            assertTrue(BnfPollSchedule.permit(b,b.startMs+1000,BnfSlotLedger.progress(root,b.key)!!,false).ready)
            assertTrue(BnfSlotLedger.record(root,b.key,"started",b.startMs+1000))
            assertEquals("EVIDENCE_DEGRADED",BnfSlotLedger.report(root,day,2).getJSONArray("rows").getJSONObject(0).getString("coverage_status"))
            assertFalse(BnfSlotLedger.progress(root,a.key)!!.terminal)
            assertEquals("{corrupt json",File(ledger,"$day.json").readText())
        } finally { root.deleteRecursively() }
    }
    @Test fun actualReservationFailureIsFailClosedAndNoDuplicateStart() {
        val root=Files.createTempDirectory("bnf-reservation").toFile()
        try {
            File(root,BnfSlotReservation.DIRECTORY).writeText("cannot create directory")
            val a=BnfPollSchedule.windowForKey("$day|1")
            assertNull(BnfSlotLedger.progress(root,a.key))
            assertFalse(BnfSlotLedger.record(root,a.key,"started",a.startMs+1000))
        } finally {root.deleteRecursively()}
    }
    @Test fun oversizedReservationIsPreservedAndNeverPermitsASecondStart() {
        val root=Files.createTempDirectory("bnf-oversized-reservation").toFile()
        try {
            val dir=File(root,BnfSlotReservation.DIRECTORY).apply { mkdirs() }
            val reservation=File(dir,"$day.json")
            val original=ByteArray(32*1024+1) { 'x'.code.toByte() }
            reservation.writeBytes(original)
            val slot=BnfPollSchedule.windowForKey("$day|1")
            assertNull(BnfSlotReservation.progress(root,slot.key))
            assertFalse(BnfSlotReservation.record(root,slot.key,"started",slot.startMs+1000,JSONObject()))
            assertArrayEquals(original,reservation.readBytes())
        } finally {root.deleteRecursively()}
    }
    @Test fun oversizedLedgerDegradesEvidenceWithoutStoppingAReservedPollOrInventingASeal() {
        val root=Files.createTempDirectory("bnf-oversized-ledger").toFile()
        try {
            val dir=File(root,BnfSlotLedger.DIRECTORY).apply { mkdirs() }
            val ledger=File(dir,"$day.json")
            val original=ByteArray(256*1024+1) { 'x'.code.toByte() }
            ledger.writeBytes(original)
            val slot=BnfPollSchedule.windowForKey("$day|1")
            assertTrue(BnfSlotLedger.record(root,slot.key,"started",slot.startMs+1000))
            val report=BnfSlotLedger.report(root,day,2)
            assertTrue(report.getBoolean("evidence_degraded"))
            assertEquals("EVIDENCE_DEGRADED",report.getJSONArray("rows").getJSONObject(1).getString("coverage_status"))
            assertEquals("EVIDENCE_DEGRADED",report.getJSONArray("rows").getJSONObject(1).getString("forecast_status"))
            val close=BnfPollSchedule.windowForKey("$day|${SessionClock.fullDaySlots(day)}")
            assertFalse(BnfSlotLedger.finalizeSession(root,day,close.endMs+1000))
            assertFalse(File(dir,"$day.complete").exists())
            assertArrayEquals(original,ledger.readBytes())
        } finally {root.deleteRecursively()}
    }
    @Test fun unreadableReservationDoesNotMisreportDueSlotsAsUnattempted() {
        val root=Files.createTempDirectory("bnf-unreadable-authority").toFile()
        try {
            val dir=File(root,BnfSlotReservation.DIRECTORY).apply { mkdirs() }
            File(dir,"$day.json").writeText("{broken")
            val row=BnfSlotLedger.report(root,day,1).getJSONArray("rows").getJSONObject(0)
            assertEquals("EVIDENCE_DEGRADED",row.getString("coverage_status"))
            assertEquals("EVIDENCE_DEGRADED",row.getString("forecast_status"))
        } finally {root.deleteRecursively()}
    }
    @Test fun unknownCalendarKeepsCaptureSeparateFromVerifiedCoverage() {
        val root=Files.createTempDirectory("bnf-calendar").toFile()
        try {
            val unknown=LocalDate.parse("2027-01-04")
            assertNull(NseHolidayAuthority.isSession(unknown))
            assertTrue(NseHolidayAuthority.mayCapture(unknown))
            assertFalse(NseHolidayAuthority.verifiedSession(unknown))
            assertFalse(NseHolidayAuthority.mayCapture(LocalDate.parse("2026-12-25")))
            val w=BnfPollSchedule.windowForKey("$unknown|1")
            assertTrue(BnfSlotLedger.record(root,w.key,"started",w.startMs+1000))
            val r=BnfSlotLedger.report(root,unknown.toString(),2)
            assertFalse(r.getBoolean("coverage_eligible"))
            assertEquals("CALENDAR_UNVERIFIED",r.getJSONArray("rows").getJSONObject(1).getString("coverage_status"))
        } finally {root.deleteRecursively()}
    }
    @Test fun boundedDeclaredAndChunkedResponsesNeverReturnTruncatedSuccess() {
        val bytes=byteArrayOf(1,2,3,4,5)
        assertArrayEquals(bytes,BnfBoundedBody.read(ByteArrayInputStream(bytes),-1,5))
        for (len in listOf(-1L,5L)) {
            try {BnfBoundedBody.read(ByteArrayInputStream(bytes),len,4); fail("must refuse oversize")}
            catch (_: BnfBoundedBody.TooLarge) {}
        }
    }
    @Test fun boundedUnknownLengthStreamStopsAfterOneByteBeyondLimit() {
        val limit=32*1024
        var consumed=0
        val input=object : java.io.InputStream() {
            override fun read(): Int { consumed++; return 65 }
            override fun read(b: ByteArray, off: Int, len: Int): Int {
                java.util.Arrays.fill(b,off,off+len,65.toByte())
                consumed+=len
                return len
            }
        }
        try { BnfBoundedBody.read(input,-1,limit); fail("oversized stream must be refused") }
        catch (_: BnfBoundedBody.TooLarge) { assertEquals(limit+1,consumed) }
    }
    @Test fun actualDispatcherForecastPrecedesLegacyIOMustRemainTrue() {
        val svc=File("src/main/java/com/marketradar/app/MarketWatchService.kt").readText()
            .substringAfter("private suspend fun performPoll(").substringBefore("private fun ")
        assertTrue(svc.indexOf("coordinator.preparePoll {") in 1 until svc.indexOf("scheduleBnfUniverseCapture("))
        assertTrue(svc.contains("earlyCapture ?: scheduleBnfUniverseCapture("))
        assertTrue(svc.contains("prepDone.complete(Unit)"))
        assertTrue(svc.indexOf("scheduleBnfUniverseCapture(") in 1 until svc.indexOf("refreshActiveExpiries("))
        assertTrue(svc.indexOf("bnf.onPreparedPoll(") in 1 until svc.indexOf("StageTelemetry.POLL_FETCH"))
        assertTrue(svc.indexOf("noteSlot(slotKey, \"forecast\"") in 1 until svc.indexOf("StageTelemetry.POLL_FETCH"))
        val capture=File("src/main/java/com/marketradar/app/MarketWatchService.kt").readText()
            .substringAfter("private fun scheduleBnfUniverseCapture(").substringBefore("private fun ")
        assertTrue(capture.indexOf("finishDecisionCapture(sealedDecision)") in 1 until capture.indexOf("supplementalAfter?.await()"))
        assertTrue(capture.indexOf("supplementalAfter?.await()") in 1 until capture.indexOf("bnfUniverseInProgress.compareAndSet"))
    }
}
