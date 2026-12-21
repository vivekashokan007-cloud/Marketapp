package com.marketradar.app

import android.content.Context
import java.io.File
import java.util.concurrent.locks.ReentrantReadWriteLock

/** Coordinates local state writes with checkpoint activation. Staging runs outside the lock. */
internal object RestoreWriteGate {
    private val lock = ReentrantReadWriteLock()
    @Volatile private var marker: File? = null
    @Volatile var activationGeneration = 0L
        private set

    fun invalidateOpenViews() { activationGeneration++ }

    fun install(context: Context) {
        marker = File(context.noBackupFilesDir, "cloud_restore_pending")
    }

    inline fun <T> write(context: Context, deferred: T, action: () -> T): T {
        install(context)
        return write(deferred, action)
    }

    inline fun <T> write(deferred: T, action: () -> T): T {
        if (!beginWrite()) return deferred
        try { return action() } finally { endWrite() }
    }

    fun beginWrite(): Boolean {
        if (!lock.readLock().tryLock()) return false
        if (!lock.isWriteLocked && marker?.exists() != true) return true
        lock.readLock().unlock()
        return false
    }

    fun endWrite() = lock.readLock().unlock()

    fun <T> activate(context: Context, action: () -> T): T {
        install(context)
        require(lock.writeLock().tryLock()) { "LOCAL_AND_CLOUD_CHANGED_RECONCILIATION_REQUIRED" }
        try { return action() } finally { lock.writeLock().unlock() }
    }
}
