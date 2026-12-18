package com.marketradar.app

import org.json.JSONObject
import java.io.File
import java.util.concurrent.locks.ReentrantReadWriteLock

/** Exclusive only for the short filesystem owner transaction. Parallel
 * monitor/decision reads remain possible; no network is performed inside. */
internal object BnfOwnerWorkGate {
    private val rw = ReentrantReadWriteLock()
    private fun transitioning(root: File) = File(root, "bnf_owner_switch_v1.json").exists()
    fun <T> run(root: File, bind: Boolean, action: () -> T): T {
        val lock: java.util.concurrent.locks.Lock = if (bind) rw.writeLock() else rw.readLock()
        check(lock.tryLock()) { "OWNER_SWITCH_OR_WORK_BUSY" }
        try {
            check(bind || !transitioning(root)) { "OWNER_SWITCH_PENDING" }
            return action()
        } finally { lock.unlock() }
    }

    /** Same-owner verification must not wait behind a long valuation.
     * Recheck under the read lock; only a real transition uses exclusivity. */
    fun <T> bind(root: File, owner: String, action: () -> T): T {
        val read = rw.readLock()
        check(read.tryLock()) { "OWNER_SWITCH_BUSY" }
        try {
            val same = !transitioning(root) && runCatching {
                JSONObject(File(root, "bnf_owner_binding.json").readText()).optString("owner_id") == owner
            }.getOrDefault(false)
            if (same) return action()
        } finally { read.unlock() }
        return run(root, true, action)
    }

    fun card(root: File, cachedOwner: String?, name: String): String = runCatching {
        run(root, false) {
            val binding = File(root, "bnf_owner_binding.json")
            if (!binding.exists() || cachedOwner.isNullOrBlank()) return@run "null"
            val persisted = JSONObject(binding.readText()).optString("owner_id")
            if (persisted != cachedOwner) return@run "null"
            val f = File(root, name)
            if (f.isFile) f.readText() else "null"
        }
    }.getOrDefault("null")
}
