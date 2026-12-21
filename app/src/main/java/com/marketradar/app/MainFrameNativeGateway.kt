package com.marketradar.app

import android.webkit.WebView
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import org.json.JSONArray
import org.json.JSONObject

internal class MainFrameNativeGateway(private val view: WebView, target: NativeBridge) {
    private val gate=MainFrameBridgeGate(target)
    private var script: androidx.webkit.ScriptHandler?=null
    fun install(): Boolean {
        view.removeJavascriptInterface("AndroidBridge")
        if(!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER) ||
            !WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) return false
        WebViewCompat.addWebMessageListener(view,"__MrNativeGrant",setOf(MainFrameBridgeGate.ORIGIN)) {
            current,message,origin,isMainFrame,reply ->
            runCatching {
                val text=message.data ?: return@runCatching
                if(text.length>4096) return@runCatching
                val doc=JSONObject(text)
                if(doc.optInt("version")!=1 || !TrustedPwaRoute.permits(current.url)) return@runCatching
                val ok=gate.grant(doc.optString("capability"),origin.toString(),isMainFrame,doc.optString("document"))
                reply.postMessage(JSONObject().put("ok",ok).toString())
            }
        }
        view.addJavascriptInterface(MainFrameRpc(gate),"__MrNativeRpc")
        val source=view.context.assets.open("mainframe_native_bridge.js").bufferedReader().use { it.readText() }
        script=WebViewCompat.addDocumentStartJavaScript(view,
            source.replace("__MR_METHOD_NAMES__",JSONArray(gate.names()).toString()),setOf(MainFrameBridgeGate.ORIGIN))
        return true
    }
    fun pageStarted(url: String?) = gate.pageStarted(url)
    fun close() {
        gate.close()
        runCatching { script?.remove() }
        runCatching { WebViewCompat.removeWebMessageListener(view,"__MrNativeGrant") }
        runCatching { view.removeJavascriptInterface("__MrNativeRpc") }
    }
}
