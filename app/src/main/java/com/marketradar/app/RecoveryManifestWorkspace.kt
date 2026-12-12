package com.marketradar.app

import android.database.Cursor
import android.database.sqlite.SQLiteConstraintException
import android.database.sqlite.SQLiteDatabase
import java.io.Closeable
import java.io.File
import org.json.JSONObject

/** Disposable disk index. Recovery serializes access and keeps the verified and draft tables
 * separate until the remote head readback confirms publication. */
internal class RecoveryManifestWorkspace private constructor(private val file: File, private val db: SQLiteDatabase) : Closeable {
    private val tables = listOf("checkpoint_a", "checkpoint_b")

    init {
        for (table in tables) {
            db.execSQL("""CREATE TABLE $table (
                path TEXT PRIMARY KEY, sha TEXT NOT NULL, bytes INTEGER NOT NULL, archived INTEGER NOT NULL,
                bucket INTEGER NOT NULL, payload BLOB NOT NULL
            ) WITHOUT ROWID""")
            db.execSQL("CREATE INDEX ${table}_bucket ON $table(bucket, path)")
            db.execSQL("CREATE INDEX ${table}_archived ON $table(archived, path)")
        }
    }

    companion object {
        private const val PAYLOAD_SLICE = 256 * 1024

        fun open(directory: File): RecoveryManifestWorkspace {
            require(directory.isDirectory || directory.mkdirs()) { "CLOUD_INDEX_DIRECTORY_FAILED" }
            val file = File.createTempFile("checkpoint-", ".db", directory)
            try {
                val db = SQLiteDatabase.openOrCreateDatabase(file, null)
                try {
                    return RecoveryManifestWorkspace(file, db)
                } catch (failure: Throwable) {
                    db.close()
                    throw failure
                }
            } catch (failure: Throwable) {
                SQLiteDatabase.deleteDatabase(file)
                throw failure
            }
        }

        fun removeAbandoned(directory: File) {
            directory.listFiles { file -> file.isFile && file.name.startsWith("checkpoint-") }?.forEach { it.delete() }
        }
    }

    inner class Entries internal constructor(private val table: String) : CheckpointEntries {
        internal fun edit(): Editor = Editor(this, table)
        internal fun spare() = Entries(tables.first { it != table })

        override fun entry(path: String): JSONObject? {
            db.rawQuery("${payloadQuery()} WHERE path=?", arrayOf(path)).use { cursor ->
                return if (cursor.moveToFirst()) payload(cursor) else null
            }
        }

        override fun contains(path: String): Boolean =
            db.rawQuery("SELECT 1 FROM $table WHERE path=?", arrayOf(path)).use { it.moveToFirst() }

        override fun checksum(path: String): String? =
            db.rawQuery("SELECT sha FROM $table WHERE path=?", arrayOf(path)).use { if (it.moveToFirst()) it.getString(0) else null }

        override fun live(): CheckpointEntries {
            val filtered = super.live()
            return object : CheckpointEntries by filtered {
                override fun visit(action: (String, JSONObject) -> Unit) = visitWhere("WHERE archived=0", null, action)
            }
        }

        override fun visit(action: (String, JSONObject) -> Unit) = visitWhere("", null, action)

        override fun bucket(bucket: Int, action: (String, JSONObject) -> Unit) =
            visitWhere("WHERE bucket=?", arrayOf(bucket.toString()), action)

        override fun metadata(liveOnly: Boolean, archivesOnly: Boolean, action: (String, String, Long) -> Unit) {
            val where = when {
                liveOnly && archivesOnly -> return
                liveOnly -> "WHERE archived=0"
                archivesOnly -> "WHERE archived=1"
                else -> ""
            }
            db.rawQuery("SELECT path,sha,bytes FROM $table $where ORDER BY path", null).use { cursor ->
                while (cursor.moveToNext()) action(cursor.getString(0), cursor.getString(1), cursor.getLong(2))
            }
        }

        fun totals(): Totals = db.rawQuery(
            "SELECT count(*),coalesce(sum(bytes),0),coalesce(sum(archived),0),coalesce(sum(bytes * archived),0) FROM $table", null
        ).use {
            check(it.moveToFirst())
            Totals(it.getInt(0), it.getLong(1), it.getInt(2), it.getLong(3))
        }

        fun sameHashes(other: Entries): Boolean = db.rawQuery("""
            SELECT 1 FROM $table a LEFT JOIN ${other.table} b ON a.path=b.path
            WHERE b.path IS NULL OR a.sha<>b.sha
            UNION ALL
            SELECT 1 FROM ${other.table} b LEFT JOIN $table a ON a.path=b.path WHERE a.path IS NULL
            LIMIT 1
        """, null).use { !it.moveToFirst() }

        internal fun tableName() = table

        private fun visitWhere(where: String, args: Array<String>?, action: (String, JSONObject) -> Unit) {
            db.rawQuery("${payloadQuery()} $where ORDER BY path", args).use { cursor ->
                while (cursor.moveToNext()) action(cursor.getString(0), payload(cursor))
            }
        }

        // CursorWindow cannot carry an arbitrarily large single row. Normal entries are
        // read directly and an unusually large entry is assembled one slice at a time.
        private fun payloadQuery() = "SELECT path,length(payload),CASE WHEN length(payload)<=$PAYLOAD_SLICE THEN payload END FROM $table"

        private fun payload(cursor: Cursor): JSONObject {
            val bytes = if (!cursor.isNull(2)) cursor.getBlob(2) else {
                val path = cursor.getString(0)
                ByteArray(cursor.getInt(1)).also { out ->
                    var offset = 0
                    while (offset < out.size) {
                        db.rawQuery("SELECT substr(payload,?,$PAYLOAD_SLICE) FROM $table WHERE path=?",
                            arrayOf((offset + 1).toString(), path)).use { part ->
                            check(part.moveToFirst())
                            val slice = part.getBlob(0)
                            check(slice.isNotEmpty() && slice.size <= out.size - offset)
                            slice.copyInto(out, offset)
                            offset += slice.size
                        }
                    }
                }
            }
            return JSONObject(String(bytes, Charsets.UTF_8))
        }
    }

    data class Totals(val files: Int, val bytes: Long, val archiveFiles: Int, val archiveBytes: Long)

    inner class Editor internal constructor(val entries: Entries, private val table: String) : Closeable {
        private val insert = db.compileStatement("INSERT INTO $table VALUES(?,?,?,?,?,?)")
        private var open = true

        init {
            db.beginTransaction()
            try {
                db.execSQL("DELETE FROM $table")
            } catch (failure: Throwable) {
                close()
                throw failure
            }
        }

        fun put(path: String, entry: JSONObject) {
            require(CloudVault.validPath(path)) { "UNSAFE_RESTORE_PATH" }
            val hash = entry.getString("sha256")
            val size = entry.getLong("size")
            require(CloudVault.validHash(hash) && size >= 0) { "INVALID_CHECKPOINT_ENTRY" }
            val bytes = entry.toString().toByteArray(Charsets.UTF_8)
            require(bytes.size <= CloudVault.MAX_MANIFEST) { "MANIFEST_SHARD_LIMIT" }
            insert.bindString(1, path)
            insert.bindString(2, hash)
            insert.bindLong(3, size)
            insert.bindLong(4, if (CloudVault.isArchivePath(path)) 1 else 0)
            insert.bindLong(5, CloudVault.shardGroup(path).toLong())
            insert.bindBlob(6, bytes)
            try {
                insert.executeInsert()
            } catch (_: SQLiteConstraintException) {
                throw IllegalArgumentException("UNSAFE_OR_DUPLICATE_RESTORE_PATH")
            }
        }

        fun remove(path: String) { db.delete(table, "path=?", arrayOf(path)) }

        fun retainArchives(previous: Entries) {
            db.execSQL("INSERT OR IGNORE INTO $table SELECT * FROM ${previous.tableName()} WHERE archived=1")
        }

        fun finish() {
            db.setTransactionSuccessful()
            close()
        }

        override fun close() {
            if (!open) return
            open = false
            try {
                insert.close()
            } finally {
                db.endTransaction()
            }
        }
    }

    fun first(): Entries = Entries(tables.first())

    override fun close() {
        db.close()
        SQLiteDatabase.deleteDatabase(file)
    }
}
