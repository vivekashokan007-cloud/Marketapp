package com.marketradar.app

import android.content.SharedPreferences

/**
 * A SharedPreferences test double that models the Android semantics Codex pointed at (R3-lite, persistence test):
 *  - `commit()` applies the edit to the IN-MEMORY map first and only then writes the disk image;
 *  - when the disk write fails, `commit()` returns false but the memory keeps the new values (nothing reverts them by itself);
 *  - a LATER successful commit of any key writes the whole map, so an earlier failed edit that was never reverted becomes durable;
 *  - [restart] is a new process: memory is rebuilt from the disk image only.
 * [failDiskWrites] is the number of upcoming disk writes that fail (Int.MAX_VALUE = every one until reset).
 */
class ModeledPrefs(initialDisk: Map<String, Any> = emptyMap()) : SharedPreferences {
    private val lockObj = Any()
    private var disk: Map<String, Any> = initialDisk.toMap()
    private val memory = LinkedHashMap<String, Any>(initialDisk)
    @Volatile var failDiskWrites = 0
    @Volatile var diskWrites = 0
    @Volatile var failedDiskWrites = 0

    fun restart(): ModeledPrefs = ModeledPrefs(synchronized(lockObj) { disk })
    fun diskString(key: String): String? = synchronized(lockObj) { disk[key] as? String }
    fun memoryString(key: String): String? = synchronized(lockObj) { memory[key] as? String }

    override fun getAll(): MutableMap<String, *> = synchronized(lockObj) { LinkedHashMap(memory) }
    override fun getString(key: String?, defValue: String?): String? = synchronized(lockObj) { (memory[key] as? String) ?: defValue }
    override fun getStringSet(key: String?, defValues: MutableSet<String>?): MutableSet<String>? = defValues
    override fun getInt(key: String?, defValue: Int): Int = synchronized(lockObj) { (memory[key] as? Int) ?: defValue }
    override fun getLong(key: String?, defValue: Long): Long = synchronized(lockObj) { (memory[key] as? Long) ?: defValue }
    override fun getFloat(key: String?, defValue: Float): Float = synchronized(lockObj) { (memory[key] as? Float) ?: defValue }
    override fun getBoolean(key: String?, defValue: Boolean): Boolean = synchronized(lockObj) { (memory[key] as? Boolean) ?: defValue }
    override fun contains(key: String?): Boolean = synchronized(lockObj) { memory.containsKey(key) }
    override fun registerOnSharedPreferenceChangeListener(l: SharedPreferences.OnSharedPreferenceChangeListener?) {}
    override fun unregisterOnSharedPreferenceChangeListener(l: SharedPreferences.OnSharedPreferenceChangeListener?) {}

    override fun edit(): SharedPreferences.Editor = object : SharedPreferences.Editor {
        private val ops = ArrayList<Pair<String, Any?>>()
        private var clear = false
        override fun putString(key: String?, value: String?) = also { ops.add(key!! to value) }
        override fun putStringSet(key: String?, values: MutableSet<String>?) = this
        override fun putInt(key: String?, value: Int) = also { ops.add(key!! to value) }
        override fun putLong(key: String?, value: Long) = also { ops.add(key!! to value) }
        override fun putFloat(key: String?, value: Float) = also { ops.add(key!! to value) }
        override fun putBoolean(key: String?, value: Boolean) = also { ops.add(key!! to value) }
        override fun remove(key: String?) = also { ops.add(key!! to null) }
        override fun clear() = also { clear = true }
        override fun apply() { commit() }
        override fun commit(): Boolean = synchronized(lockObj) {
            if (clear) memory.clear()
            for ((k, v) in ops) if (v == null) memory.remove(k) else memory[k] = v   // memory FIRST, as Android does
            if (failDiskWrites > 0) {
                if (failDiskWrites != Int.MAX_VALUE) failDiskWrites--
                failedDiskWrites++
                return false                                                          // the disk image is unchanged, memory is not
            }
            disk = LinkedHashMap(memory); diskWrites++
            true
        }
    }
}
