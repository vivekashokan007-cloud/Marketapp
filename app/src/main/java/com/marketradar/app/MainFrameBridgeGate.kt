package com.marketradar.app

import android.webkit.JavascriptInterface
import org.json.JSONArray
import org.json.JSONObject
import java.net.URI
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/** The origin/frame-attested channel grants one document capability. The small
 * compatibility RPC preserves synchronous callers without exposing NativeBridge
 * itself in every frame. Trusted top-level same-origin JS remains privileged. */
internal class MainFrameBridgeGate(private val target: Any) {
    companion object {
        const val ORIGIN="https://vivekashokan007-cloud.github.io"
        private const val MAX_TEXT=16*1024*1024
        private val noncePattern=Regex("[0-9a-f]{64}")
        fun trustedOrigin(origin: String): Boolean = runCatching {
            val u=URI(origin)
            u.scheme=="https" && u.host=="vivekashokan007-cloud.github.io" &&
                u.port in setOf(-1,443) && u.rawUserInfo==null &&
                u.rawPath in setOf("","/") && u.rawQuery==null && u.rawFragment==null
        }.getOrDefault(false)
    }
    private val methods=target.javaClass.methods.filter {
        it.isAnnotationPresent(JavascriptInterface::class.java)
    }.associateBy { it.name }
    @Volatile private var nonce: String?=null
    @Volatile private var closed=false
    @Volatile private var ready=CountDownLatch(1)
    init {
        require(methods.isNotEmpty())
        require(target.javaClass.methods.filter { it.isAnnotationPresent(JavascriptInterface::class.java) }
            .groupBy { it.name }.all { it.value.size==1 }) { "AMBIGUOUS_BRIDGE_METHOD" }
    }
    fun names(): List<String> = methods.keys.sorted()
    @Synchronized fun invalidate() {
        nonce=null;ready.countDown();ready=CountDownLatch(1)
    }
    @Synchronized fun close() { closed=true;nonce=null;ready.countDown() }
    @Synchronized fun grant(key: String, origin: String, isMainFrame: Boolean, document: String): Boolean {
        if(closed || !isMainFrame || !trustedOrigin(origin) || !TrustedPwaRoute.permits(document) ||
            !noncePattern.matches(key)) return false
        if(nonce!=null && nonce!=key) return false
        nonce=key;ready.countDown();return true
    }
    private fun argument(type: Class<*>, value: Any?): Any? = when(type) {
        String::class.java -> if(value==JSONObject.NULL || value==null) null else {
            require(value is String);value
        }
        java.lang.Boolean.TYPE -> { require(value is Boolean);value }
        java.lang.Integer.TYPE -> {
            require(value is Number && value.toDouble().isFinite() && value.toDouble()==value.toLong().toDouble() &&
                value.toLong() in Int.MIN_VALUE.toLong()..Int.MAX_VALUE.toLong());value.toInt()
        }
        java.lang.Long.TYPE -> {
            require(value is Number && value.toDouble().isFinite() && value.toDouble()==value.toLong().toDouble());value.toLong()
        }
        java.lang.Double.TYPE -> { require(value is Number && value.toDouble().isFinite());value.toDouble() }
        else -> error("UNSUPPORTED_BRIDGE_PARAMETER")
    }
    fun invoke(key: String, name: String, arguments: String): String {
        fun refused(reason: String)=JSONObject().put("ok",false).put("error",reason).toString()
        if(closed || !noncePattern.matches(key) || arguments.length>MAX_TEXT) return refused("BRIDGE_REFUSED")
        // Listener callbacks run on UI; legacy synchronous calls run on the
        // bridge thread. Waiting here does not block the UI handshake callback.
        if(nonce==null) try { ready.await(1000,TimeUnit.MILLISECONDS) }
            catch(e: InterruptedException) {
                Thread.currentThread().interrupt();return refused("BRIDGE_CALL_INTERRUPTED")
            }
        if(closed || nonce!=key) return refused("BRIDGE_DOCUMENT_NOT_AUTHORIZED")
        val method=methods[name] ?: return refused("BRIDGE_METHOD_UNAVAILABLE")
        return try {
            val args=JSONArray(arguments)
            require(args.length()==method.parameterCount && args.length()<=16)
            val values=method.parameterTypes.mapIndexed { i,t -> argument(t,args.opt(i)) }.toTypedArray()
            if(closed || nonce!=key) return refused("BRIDGE_DOCUMENT_REVOKED")
            val result=method.invoke(target,*values)
            val reply=JSONObject().put("ok",true).put("void",method.returnType==java.lang.Void.TYPE)
                .put("value",result ?: JSONObject.NULL).toString()
            if(reply.length()>MAX_TEXT) refused("BRIDGE_RESPONSE_TOO_LARGE") else reply
        } catch(e: Exception) { refused("BRIDGE_CALL_FAILED") }
    }
}

/** This is the only JavascriptInterface installed; it has no unguarded getters,
 * setters, reflection entry points or account operations. */
internal class MainFrameRpc(private val gate: MainFrameBridgeGate) {
    @JavascriptInterface fun call(capability: String, method: String, args: String): String =
        gate.invoke(capability,method,args)
}
