package com.marketradar.app

import android.webkit.JavascriptInterface
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class MainFrameBridgeGateTest {
    class Target {
        var mutations=0
        @JavascriptInterface fun read(): String = "private state"
        @JavascriptInterface fun write(value: Boolean): Boolean { if(value) mutations++;return value }
        @JavascriptInterface fun echo(text: String?, number: Int, amount: Double): String = "$text|$number|$amount"
        @JavascriptInterface fun noResult() { mutations++ }
        fun unannotatedSecret(): String = "must not be dispatched"
    }
    private val origin=MainFrameBridgeGate.ORIGIN
    private val page="$origin/MarketVivi/"
    private val key="a".repeat(64)

    @Test fun onlyTrustedMainFrameCanAuthorizeDocumentAndOnlyAnnotatedMethodsCanRun() {
        val target=Target();val gate=MainFrameBridgeGate(target)
        assertFalse(gate.grant(key,origin,false,page))
        for(bad in listOf("https://evil.example","http://vivekashokan007-cloud.github.io",origin+".evil.example",origin+"/MarketVivi/"))
            assertFalse(gate.grant(key,bad,true,page))
        assertFalse(gate.grant(key,origin,true,"$origin/another-repository/"))
        assertTrue(gate.grant(key,origin,true,page))
        assertFalse(JSONObject(gate.invoke("b".repeat(64),"write","[true]")).getBoolean("ok"))
        assertFalse(JSONObject(gate.invoke(key,"unannotatedSecret","[]")).getBoolean("ok"))
        assertFalse(JSONObject(gate.invoke(key,"getClass","[]")).getBoolean("ok"))
        assertEquals(0,target.mutations)
        assertEquals("private state",JSONObject(gate.invoke(key,"read","[]")).getString("value"))
        assertTrue(JSONObject(gate.invoke(key,"write","[true]")).getBoolean("value"))
        assertEquals(1,target.mutations)
    }

    @Test fun navigationRevocationAndOwnerRecoveryInvalidateOldCapability() {
        val target=Target();val gate=MainFrameBridgeGate(target)
        assertTrue(gate.grant(key,origin,true,page))
        gate.invalidate()
        val next="b".repeat(64)
        assertTrue(gate.grant(next,origin,true,page))
        assertFalse(JSONObject(gate.invoke(key,"write","[true]")).getBoolean("ok"))
        assertTrue(JSONObject(gate.invoke(next,"write","[true]")).getBoolean("ok"))
        gate.close()
        assertFalse(gate.grant(key,origin,true,page))
        assertFalse(JSONObject(gate.invoke(next,"read","[]")).getBoolean("ok"))
        assertEquals(1,target.mutations)
    }

    @Test fun typedRoundTripsAndBadArgumentsPreserveLegacySemanticsWithoutInvokingTarget() {
        val target=Target();val gate=MainFrameBridgeGate(target)
        gate.grant(key,origin,true,page)
        assertEquals("null|3|2.5",JSONObject(gate.invoke(key,"echo","[null,3,2.5]")).getString("value"))
        assertTrue(JSONObject(gate.invoke(key,"noResult","[]")).getBoolean("void"))
        for(args in listOf("[\"true\"]","[1]","[null]","[]","[true,false]"))
            assertFalse(JSONObject(gate.invoke(key,"write",args)).getBoolean("ok"))
        assertFalse(JSONObject(gate.invoke(key,"echo","[\"text\",3.1,2]")).getBoolean("ok"))
        assertEquals(1,target.mutations)
    }

    @Test fun everyExistingNativeMethodHasAnUnambiguousSupportedSignature() {
        val methods=NativeBridge::class.java.methods.filter { it.isAnnotationPresent(JavascriptInterface::class.java) }
        assertTrue(methods.size>=160)
        assertTrue(methods.groupBy { it.name }.all { it.value.size==1 })
        val types=setOf(String::class.java,java.lang.Boolean.TYPE,java.lang.Integer.TYPE,java.lang.Long.TYPE,java.lang.Double.TYPE)
        methods.forEach { m ->
            assertTrue(m.name,m.parameterTypes.all { it in types })
            assertTrue(m.name,m.returnType in types || m.returnType==java.lang.Void.TYPE)
        }
        assertEquals(listOf("call"),MainFrameRpc::class.java.methods.filter {
            it.isAnnotationPresent(JavascriptInterface::class.java)
        }.map { it.name })
    }
}
