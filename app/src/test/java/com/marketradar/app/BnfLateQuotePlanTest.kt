package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import java.time.LocalDateTime
import java.time.ZoneId

class BnfLateQuotePlanTest {
    private fun ms(day:String,minute:Int):Long =
        LocalDateTime.parse("${day}T15:${"%02d".format(minute)}:31").atZone(ZoneId.of("Asia/Kolkata")).toInstant().toEpochMilli()
    private val day="2026-12-18"
    private val expiry="2026-12-29"
    private val f="NSE_FO|9000"
    private fun inputs():Triple<JSONArray,JSONObject,JSONObject> {
        val rows=JSONArray()
        for(k in 0..39) for((i,s) in listOf("CE","PE").withIndex()) rows.put(JSONObject()
            .put("instrument_key","NSE_FO|${1000+2*k+i}").put("expiry",expiry)
            .put("instrument_type",s).put("strike_price",62500+k*100))
        val reference=JSONObject().put("day",day).put("futures",JSONArray().put(JSONObject()
            .put("instrument_key",f).put("instrument_type","FUT").put("expiry",expiry)))
        val context=JSONObject().put("status","success").put("data",JSONObject().put("f",JSONObject()
            .put("instrument_token",f).put("depth",JSONObject("""{"buy":[{"price":64499}],"sell":[{"price":64501}]}"""))))
        return Triple(rows,reference,context)
    }
    @Test fun threeSlotsBoundedPairPlanAndClose() {
        val (c,r,q)=inputs()
        for(m in listOf(30,35,40)) {
            val p=BnfLateQuotePlan.plan(ms(day,m),c,r,q).single()
            assertEquals(expiry,p.expiry);assertEquals(63,p.keys.size);assertEquals(f,p.keys.first())
            assertEquals(p.keys.size,p.keys.distinct().size)
        }
        for(m in listOf(25,45)) assertTrue(BnfLateQuotePlan.plan(ms(day,m),c,r,q).isEmpty())
        assertTrue(BnfLateQuotePlan.plan(ms("2027-01-04",35),c,r,q).isEmpty())
        assertTrue(BnfLateQuotePlan.plan(ms("2026-12-19",35),c,r,q).isEmpty())
    }
    @Test fun noAdjacentFutureOrAmbiguousIdentityOrStaleReference() {
        val (c,r,q)=inputs()
        val fut=r.getJSONArray("futures").getJSONObject(0)
        fut.put("expiry","2027-01-25");assertTrue(BnfLateQuotePlan.plan(ms(day,35),c,r,q).isEmpty())
        fut.put("expiry",expiry);r.put("day","2026-12-17")
        assertTrue(BnfLateQuotePlan.plan(ms(day,35),c,r,q).isEmpty())
        r.put("day",day);r.getJSONArray("futures").put(JSONObject(fut.toString()))
        assertTrue(BnfLateQuotePlan.plan(ms(day,35),c,r,q).isEmpty())
    }
    @Test fun lateReceiptDoesNotPollutePrimaryBook() {
        val book=BnfDecisionBook(101)
        listOf("listing","options","context").forEach(book::published)
        book.bindLateReference("master");book.publishedLate(expiry,"late")
        val receipt=book.seal(setOf("NSE_FO|1"),true,false)
        assertEquals(BnfDecisionCaptureStatus.SPOT_QUOTE_UNAVAILABLE,receipt.status)
        assertEquals(listOf("listing","options","context"),receipt.ids)
        assertEquals("late",JSONObject(receipt.json()).getJSONObject("late_batch_ids").getString(expiry))
        assertEquals("master",JSONObject(receipt.json()).getString("late_reference_id"))
    }
    @Test fun separateResearchCountAndRetryOnMissingEvidence() {
        val w=BnfPollSchedule.window(ms(day,35),true)!!
        val origin=w.startMs+31000;val done=origin+1000
        val research=JSONObject().put("schema","mr.bnf.late_slot_research.v1")
            .put("authority","RESEARCH_ONLY_NOT_ADMISSION").put("model","UNCHANGED_FORWARD_TOTAL_IMPLIED_VARIANCE_CONTROL")
            .put("fit_status","UNQUALIFIED").put("status","BASELINE_GENERATED").put("origin_ms",origin)
            .put("completed_ms",done).put("research_sha256","a".repeat(64)).put("projected",62)
            .put("by_expiry_horizon",JSONObject().put(expiry,JSONObject().put("sessions_1",62)))
        val ev=JSONObject().put("origin_ms",origin).put("completed_ms",done).put("projected",0)
            .put("by_expiry_horizon",JSONObject()).put("status","REFUSED").put("reason","ENTRY_AFTER_CASH_CLOSE_VARIANCE_CLOCK_UNSUPPORTED")
        val raw=JSONObject().put("forecast_evidence",ev).put("evidence_status","RECORDED")
        var fields=BnfSlotLedger.forecastFields(w,raw,null,done+10)
        assertFalse(fields.getBoolean("terminal"))
        ev.put("late_research",research)
        fields=BnfSlotLedger.forecastFields(w,raw,null,done+10)
        assertEquals(0,fields.getInt("projected"));assertEquals("FINAL_MODEL_REFUSAL",fields.getString("status"))
        assertEquals("RECORDED_BASELINE_ONLY",fields.getString("late_research_status"))
        assertTrue(fields.getBoolean("terminal"))
        raw.put("evidence_status","FAILED");assertFalse(BnfSlotLedger.forecastFields(w,raw,null,done+10).getBoolean("terminal"))
        raw.put("evidence_status","RECORDED");research.put("projected",64)
        assertFalse(BnfSlotLedger.forecastFields(w,raw,null,done+10).getBoolean("terminal"))
    }
}
