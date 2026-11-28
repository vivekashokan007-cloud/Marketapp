package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File

/** SYNTHETIC: lossless gzip of closed day_evaluation JSON arrays and crash-safe migration. */
class EvaluationJsonGzipTest {
    @get:Rule val tmp = TemporaryFolder()

    private fun writeArray(file: File, rows: List<JSONObject>) {
        file.writeText(JSONArray().also { arr -> rows.forEach { arr.put(it) } }.toString())
    }

    private fun rows(n: Int, date: String) = (0 until n).map { i ->
        JSONObject().put("id", "row-$i").put("session_date", date).put("payload", "x".repeat(80 + i))
    }

    @Test fun resolvePrefersGzipAndUncompressedHashMatchesPlain() {
        val dir = tmp.newFolder("day_evaluation")
        val plain = File(dir, "snapshots_2026-11-26.json")
        val rows = rows(25, "2026-11-26")
        writeArray(plain, rows)
        val gz = EvaluationJsonFile.gzipSibling(plain)
        EvaluationJsonFile.compressPlainTo(plain, gz)
        assertTrue(gz.isFile)
        assertEquals(plain, EvaluationJsonFile.plainSibling(gz))
        assertEquals(gz, EvaluationJsonFile.resolve(plain))
        assertEquals(EvaluationJsonFile.sha256Uncompressed(plain), EvaluationJsonFile.sha256Uncompressed(gz))
        EvaluationJsonFile.openReader(plain)!!.use { reader ->
            val body = reader.readText()
            val parsed = JSONArray(body)
            assertEquals(25, parsed.length())
            assertEquals("row-0", parsed.getJSONObject(0).getString("id"))
        }
    }

    @Test fun readerFallsBackToPlainWhenGzipIsAbsent() {
        val plain = File(tmp.newFolder("day_evaluation"), "outcomes_2026-11-26.json")
        writeArray(plain, rows(3, "2026-11-26"))
        assertEquals(plain, EvaluationJsonFile.resolve(plain))
        EvaluationJsonFile.openReader(plain)!!.use { assertTrue(it.readText().startsWith("[")) }
        assertNull(EvaluationJsonFile.openReader(File(plain.parentFile, "missing.json")))
    }

    @Test fun migratorCompressesClosedFileAndSkipsTodayAndActiveSession() {
        val dir = tmp.newFolder("day_evaluation")
        val journal = tmp.newFolder("journal")
        val today = File(dir, "snapshots_2026-11-28.json").also { writeArray(it, rows(8, "2026-11-28")) }
        val active = File(dir, "outcomes_2026-11-27.json").also { writeArray(it, rows(8, "2026-11-27")) }
        val closed = File(dir, "snapshots_2026-11-26.json").also { writeArray(it, rows(40, "2026-11-26")) }
        val expected = EvaluationJsonFile.sha256Uncompressed(closed)
        val before = closed.length()
        val report = EvaluationStorageMigrator.maybeMigrateDir(
            dir, journal, todayIst = "2026-11-28",
            isActive = { it == "2026-11-27" },
            nowMs = { 1_000L }, timeBudgetMs = 8_000L, maxFiles = 1
        )
        assertEquals("MIGRATED", report.outcome)
        assertEquals(1, report.migrated)
        assertEquals(2, report.skippedActive)
        assertFalse(closed.exists())
        assertTrue(today.exists())
        assertTrue(active.exists())
        val gz = EvaluationJsonFile.gzipSibling(closed)
        assertTrue(gz.isFile)
        assertEquals(expected, EvaluationJsonFile.sha256Uncompressed(gz))
        assertTrue("compressed $before -> ${gz.length()}", gz.length() < before)
        assertEquals(0, journal.listFiles()?.size ?: 0)
    }

    @Test fun migratorDoesNotTouchAFileWithASiblingTempWriter() {
        val dir = tmp.newFolder("day_evaluation")
        val journal = tmp.newFolder("journal")
        val closed = File(dir, "teacher_research_2026-11-26.json").also { writeArray(it, rows(5, "2026-11-26")) }
        File(dir, "teacher_research_2026-11-26.json.tmp").writeText("in-flight")
        val report = EvaluationStorageMigrator.maybeMigrateDir(
            dir, journal, todayIst = "2026-11-28", isActive = { false },
            nowMs = { 1_000L }, timeBudgetMs = 8_000L, maxFiles = 1
        )
        assertEquals("NONE", report.outcome)
        assertEquals(0, report.migrated)
        assertTrue(closed.exists())
    }

    @Test fun journalRepairDeletesPlainSourceWhenGzipAlreadyVerifies() {
        val dir = tmp.newFolder("day_evaluation")
        val journal = tmp.newFolder("journal")
        val src = File(dir, "chain_filtered_v3_2026-11-25.json").also { writeArray(it, rows(12, "2026-11-25")) }
        val dest = EvaluationJsonFile.gzipSibling(src)
        EvaluationJsonFile.compressPlainTo(src, dest)
        val sha = EvaluationJsonFile.sha256Uncompressed(src)
        File(journal, "${src.name}.journal").writeText(
            org.json.JSONObject().put("src", src.name).put("dest", dest.name)
                .put("uncompressed_sha256", sha).put("started_at", 1).toString()
        )
        val report = EvaluationStorageMigrator.maybeMigrateDir(
            dir, journal, todayIst = "2026-11-28", isActive = { false },
            nowMs = { 1_000L }, timeBudgetMs = 8_000L, maxFiles = 1
        )
        assertFalse(src.exists())
        assertTrue(dest.isFile)
        assertEquals(sha, EvaluationJsonFile.sha256Uncompressed(dest))
        assertTrue(report.repairedJournal >= 1)
    }

    @Test fun migratorOneFileBudgetDoesNotStartASecondFile() {
        val dir = tmp.newFolder("day_evaluation")
        val journal = tmp.newFolder("journal")
        val a = File(dir, "snapshots_2026-11-24.json").also { writeArray(it, rows(6, "2026-11-24")) }
        val b = File(dir, "outcomes_2026-11-24.json").also { writeArray(it, rows(6, "2026-11-24")) }
        val report = EvaluationStorageMigrator.maybeMigrateDir(
            dir, journal, todayIst = "2026-11-28", isActive = { false },
            nowMs = { 1_000L }, timeBudgetMs = 8_000L, maxFiles = 1
        )
        assertEquals(1, report.migrated)
        val left = listOf(a, b).count { it.exists() }
        val gz = listOf(a, b).count { EvaluationJsonFile.gzipSibling(it).exists() }
        assertEquals(1, left)
        assertEquals(1, gz)
    }
}
