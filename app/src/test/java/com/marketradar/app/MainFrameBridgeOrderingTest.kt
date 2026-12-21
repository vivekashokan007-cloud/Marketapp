package com.marketradar.app

import android.webkit.JavascriptInterface
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

class MainFrameBridgeOrderingTest {
    class Target {
        var mutations=0
        @JavascriptInterface fun read(): String = "state"
        @JavascriptInterface fun write() { mutations++ }
        fun secret(): String = "not exposed"
    }
    private val origin=MainFrameBridgeGate.ORIGIN
    private val page="$origin/MarketVivi/"
    private val old="a".repeat(64)
    private val next="b".repeat(64)
    private fun reply(g: MainFrameBridgeGate, key: String, method: String="read") =
        JSONObject(g.invoke(key,method,"[]"))

    private class Call(g: MainFrameBridgeGate, key: String) {
        private val started=CountDownLatch(1)
        private val result=AtomicReference<String>()
        private val failure=AtomicReference<Throwable>()
        val interrupted=AtomicReference(false)
        val thread=Thread {
            started.countDown()
            try { result.set(g.invoke(key,"write","[]")) }
            catch(t: Throwable) { failure.set(t) }
            finally { interrupted.set(Thread.currentThread().isInterrupted) }
        }.apply { isDaemon=true }
        fun startWaiting() {
            thread.start();assertTrue(started.await(2,TimeUnit.SECONDS))
            val deadline=System.nanoTime()+TimeUnit.SECONDS.toNanos(2)
            while(thread.isAlive && thread.state!=Thread.State.TIMED_WAITING && System.nanoTime()<deadline)
                Thread.sleep(1)
            assertEquals("call must wait for its own grant",Thread.State.TIMED_WAITING,thread.state)
        }
        fun finish(): JSONObject {
            thread.join(2500)
            assertFalse("bridge call did not finish",thread.isAlive)
            failure.get()?.let { throw AssertionError(it) }
            return JSONObject(requireNotNull(result.get()))
        }
        fun stop() { if(thread.isAlive) thread.interrupt();thread.join(2500) }
    }

    @Test fun coldStartWorksWithPageCallbackBeforeOrAfterGrant() {
        for(grantFirst in listOf(false,true)) {
            val g=MainFrameBridgeGate(Target())
            try {
                if(grantFirst) assertTrue(g.grant(next,origin,true,page))
                g.pageStarted(page)
                if(!grantFirst) assertTrue(g.grant(next,origin,true,page))
                repeat(2) { assertEquals("state",reply(g,next).getString("value")) }
            } finally { g.close() }
        }
    }

    @Test fun reloadReplacesOldKeyInEitherCallbackOrderAndOldCallsAreRefused() {
        for(grantFirst in listOf(false,true)) {
            val target=Target();val g=MainFrameBridgeGate(target)
            try {
                assertTrue(g.grant(old,origin,true,page))
                if(grantFirst) assertTrue(g.grant(next,origin,true,page))
                g.pageStarted(page)
                if(!grantFirst) assertTrue(g.grant(next,origin,true,page))
                assertTrue(reply(g,next,"write").getBoolean("ok"))
                assertFalse(reply(g,old,"write").getBoolean("ok"))
                assertEquals(1,target.mutations)
            } finally { g.close() }
        }
    }

    @Test fun coldStartCallCanWaitAcrossTrustedPageCallbackUntilItsGrantArrives() {
        val target=Target();val g=MainFrameBridgeGate(target);val call=Call(g,next)
        try {
            call.startWaiting();g.pageStarted(page)
            assertTrue(g.grant(next,origin,true,page))
            assertTrue(call.finish().getBoolean("ok"));assertEquals(1,target.mutations)
        } finally { call.stop();g.close() }
    }

    @Test fun earlyReloadCallWaitsForItsGrantWhileOldKeyExistsInBothOrders() {
        for(grantFirst in listOf(false,true)) {
            val target=Target();val g=MainFrameBridgeGate(target);val call=Call(g,next)
            try {
                assertTrue(g.grant(old,origin,true,page));call.startWaiting()
                if(grantFirst) assertTrue(g.grant(next,origin,true,page))
                g.pageStarted(page)
                if(!grantFirst) assertTrue(g.grant(next,origin,true,page))
                assertTrue(call.finish().getBoolean("ok"));assertEquals(1,target.mutations)
            } finally { call.stop();g.close() }
        }
    }

    @Test fun invalidGrantsCannotReplaceAnAuthorizedDocumentOrExposeMethods() {
        val target=Target();val g=MainFrameBridgeGate(target)
        try {
            assertTrue(g.grant(old,origin,true,page))
            assertFalse(g.grant(next,origin,false,page))
            for(bad in listOf("https://evil.example","http://vivekashokan007-cloud.github.io",origin+".evil.example",origin+"/MarketVivi/"))
                assertFalse(g.grant(next,bad,true,page))
            assertFalse(g.grant(next,origin,true,"$origin/other-repository/"))
            assertFalse(g.grant("bad key",origin,true,page))
            assertFalse(reply(g,old,"secret").getBoolean("ok"))
            assertFalse(reply(g,old,"getClass").getBoolean("ok"))
            assertTrue(reply(g,old).getBoolean("ok"));assertEquals(0,target.mutations)
        } finally { g.close() }
    }

    @Test fun untrustedNavigationReleasesWaitingCallAndLaterGrantCannotReviveIt() {
        for(bad in listOf<String?>(null,"about:blank","https://evil.example/",origin+"/other-repository/")) {
            val target=Target();val g=MainFrameBridgeGate(target);val call=Call(g,next)
            try {
                assertTrue(g.grant(old,origin,true,page));call.startWaiting()
                g.pageStarted(bad)
                // Even immediate re-entry into a trusted document cannot grant
                // the request that was already revoked on the old navigation.
                g.pageStarted(page);assertTrue(g.grant(next,origin,true,page))
                assertFalse(call.finish().getBoolean("ok"));assertEquals(0,target.mutations)
                assertTrue(reply(g,next).getBoolean("ok"))
            } finally { call.stop();g.close() }
        }
    }

    @Test fun closeRevokesCurrentKeyAndWakesWaitingCallWithoutMutation() {
        val target=Target();val g=MainFrameBridgeGate(target);val call=Call(g,next)
        try {
            assertTrue(g.grant(old,origin,true,page));call.startWaiting();g.close()
            assertFalse(call.finish().getBoolean("ok"))
            assertFalse(g.grant(next,origin,true,page))
            assertFalse(reply(g,old,"write").getBoolean("ok"));assertEquals(0,target.mutations)
        } finally { call.stop();g.close() }
    }

    @Test fun interruptedWaitReturnsExplicitFailureAndPreservesInterruptStatus() {
        val target=Target();val g=MainFrameBridgeGate(target);val call=Call(g,next)
        try {
            call.startWaiting();call.thread.interrupt()
            assertEquals("BRIDGE_CALL_INTERRUPTED",call.finish().getString("error"))
            assertTrue(call.interrupted.get());assertEquals(0,target.mutations)
        } finally { call.stop();g.close() }
    }

    @Test fun wellFormedKeyWithoutAGrantTimesOutAndCannotMutate() {
        val target=Target();val g=MainFrameBridgeGate(target)
        try {
            assertTrue(g.grant(old,origin,true,page))
            val start=System.nanoTime()
            assertEquals("BRIDGE_DOCUMENT_NOT_AUTHORIZED",reply(g,next,"write").getString("error"))
            val elapsed=TimeUnit.NANOSECONDS.toMillis(System.nanoTime()-start)
            assertTrue("unexpected wait duration: $elapsed",elapsed in 750L..4000L)
            assertEquals(0,target.mutations)
        } finally { g.close() }
    }
}
