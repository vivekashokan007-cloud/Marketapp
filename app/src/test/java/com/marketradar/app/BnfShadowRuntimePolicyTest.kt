package com.marketradar.app

import org.junit.Assert.*
import org.junit.Test

class BnfShadowRuntimePolicyTest {
    @Test fun primaryWorkAndUpcomingPollAlwaysWin() {
        val p=BnfShadowRuntimePolicy
        val sealed=100_000L
        val now=120_000L
        assertFalse(p.canStart(sealed,now,true,200_000L))
        assertFalse(p.canStart(sealed,now,false,44_999L))
        assertTrue(p.canStart(sealed,now,false,45_000L))
        assertFalse(p.canStart(sealed,sealed+75_001L,false,200_000L))
        assertFalse(p.canStart(sealed,sealed-1L,false,200_000L))
        assertFalse(p.canContinue(now,now+100L,true,100_000L))
        assertFalse(p.canContinue(now,now+100L,false,14_999L))
        assertTrue(p.canContinue(now,now+29_999L,false,15_000L))
        assertFalse(p.canContinue(now,now+30_000L,false,90_000L))
    }

    @Test fun permitObservesRevocationPriorityAndDeadlineEvenAfterNativeWait() {
        var elapsed=1000L
        var allowed=true
        val permit=BnfShadowWorkPermit(4500L,{elapsed},{allowed})
        assertTrue(permit.shouldContinue())
        allowed=false
        assertFalse(permit.shouldContinue())
        allowed=true
        elapsed=4499L
        assertTrue(permit.shouldContinue())
        elapsed=4500L
        assertFalse(permit.shouldContinue())
        elapsed=10_000L
        assertFalse(permit.shouldContinue())
    }
}
