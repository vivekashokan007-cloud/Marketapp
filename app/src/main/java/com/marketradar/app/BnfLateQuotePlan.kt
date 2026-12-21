package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId
import kotlin.math.abs

/** Bounded, read-only broker capture plan for post-cash-close research. No
 * futures substitution, guessed session, cash spot prediction or order route.
 * All pairs for the selected expiry and its matching future share one request. */
internal object BnfLateQuotePlan {
    private val ist=ZoneId.of("Asia/Kolkata")
    private val token=Regex("NSE_FO\\|[0-9]{1,12}")
    const val MAX_EXPIRIES=4
    const val MAX_STRIKES=31
    data class Plan(val expiry:String,val keys:List<String>)

    fun lateOpen(nowMs:Long):Boolean {
        val t=Instant.ofEpochMilli(nowMs).atZone(ist)
        val d=t.toLocalDate()
        val minute=t.hour*60+t.minute
        return NseHolidayAuthority.isSession(d)==true && SessionClock.regimeVerified(d) &&
            minute>=15*60+30 && minute<SessionClock.pollCloseMinute(d)
    }

    fun plan(nowMs:Long, contracts:JSONArray?, reference:JSONObject?, context:JSONObject?):List<Plan> {
        if (!lateOpen(nowMs) || contracts==null || reference==null || context==null) return emptyList()
        val day=Instant.ofEpochMilli(nowMs).atZone(ist).toLocalDate()
        if(reference.optString("day")!=day.toString() || context.optString("status")!="success") return emptyList()
        val futures=reference.optJSONArray("futures")?:return emptyList()
        val books=context.optJSONObject("data")?:return emptyList()
        val rows=(0 until contracts.length()).mapNotNull { contracts.optJSONObject(it) }
        val expiries=rows.mapNotNull { BnfReferenceCapture.expiryDate(it.opt("expiry")) }.distinct().sorted()
        return expiries.take(MAX_EXPIRIES).mapNotNull { expiry ->
            val d=runCatching { LocalDate.parse(expiry) }.getOrNull()?:return@mapNotNull null
            if(d<=day || NseHolidayAuthority.isSession(d)!=true) return@mapNotNull null
            val t=Instant.ofEpochMilli(nowMs).atZone(ist)
            if(t.hour*60+t.minute >= (SessionClock.contractCloseMinute(day,d)?:return@mapNotNull null)) return@mapNotNull null
            val fs=(0 until futures.length()).mapNotNull { futures.optJSONObject(it) }.filter {
                BnfReferenceCapture.expiryDate(it.opt("expiry"))==expiry && it.optString("instrument_type")=="FUT"
            }
            if(fs.size!=1) return@mapNotNull null
            val f=fs.single().optString("instrument_key")
            if(!token.matches(f)) return@mapNotNull null
            val qs=books.keys().asSequence().mapNotNull { books.optJSONObject(it) }.filter {
                it.optString("instrument_token")==f
            }.toList()
            if(qs.size!=1) return@mapNotNull null
            val depth=qs.single().optJSONObject("depth")?:return@mapNotNull null
            val bid=depth.optJSONArray("buy")?.optJSONObject(0)?.optDouble("price")?:return@mapNotNull null
            val ask=depth.optJSONArray("sell")?.optJSONObject(0)?.optDouble("price")?:return@mapNotNull null
            if(!bid.isFinite() || !ask.isFinite() || bid<=0 || ask<=bid || (ask-bid)/((ask+bid)/2)>.01) return@mapNotNull null
            val mid=(ask+bid)/2
            val pairs=rows.filter { BnfReferenceCapture.expiryDate(it.opt("expiry"))==expiry }
                .filter { it.optString("instrument_type") in setOf("CE","PE") && it.optDouble("strike_price").isFinite() && it.optDouble("strike_price")>0 }
                .groupBy { it.optDouble("strike_price") }
            val selected=pairs.keys.sortedWith(compareBy<Double>{abs(it-mid)}.thenBy{it}).take(MAX_STRIKES).sorted()
            val keys=mutableListOf(f)
            for(k in selected) {
                val sides=pairs.getValue(k).groupBy{it.optString("instrument_type")}
                if(sides["CE"]?.size!=1 || sides["PE"]?.size!=1) continue
                val ce=sides.getValue("CE").single().optString("instrument_key")
                val pe=sides.getValue("PE").single().optString("instrument_key")
                if(token.matches(ce)&&token.matches(pe)) {keys.add(ce);keys.add(pe)}
            }
            if(keys.size<7 || keys.size>63 || keys.distinct().size!=keys.size) null else Plan(expiry,keys)
        }
    }
}
