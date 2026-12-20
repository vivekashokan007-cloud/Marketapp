package com.marketradar.app

import java.io.File
import java.io.ByteArrayInputStream
import java.util.zip.ZipFile
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class EvaluationRecoveryExportTest {
    @Test fun nativeArchiveReadbackAndConfirmedCleanupRetainAllPendingEvidence() {
        val parent=kotlin.io.path.createTempDirectory("native-eval-recovery").toFile()
        try {
            val root=File(parent,"no_backup").apply { mkdirs() }
            val pending=File(root,EvaluationRecoveryExport.QUEUE).apply { mkdirs() }
            File(pending,"foreign.json").writeText("foreign original bytes")
            val quarantine=File(root,EvaluationRecoveryExport.QUARANTINE).apply { mkdirs() }
            File(quarantine,"stray/nested").mkdirs()
            File(quarantine,"stray/nested/orphan.tmp").writeText("partial original")
            File(quarantine,"empty").mkdirs()
            val saved=EvaluationRecoveryExport.create(root,File(parent,"cache"))
            ZipFile(saved.archive).use { zip ->
                val manifest=zip.getInputStream(zip.getEntry("manifest.json")).use { JSONObject(it.readBytes().toString(Charsets.UTF_8)) }
                assertEquals("DEVICE_FORENSICS_NOT_ACCOUNT_OWNERSHIP",manifest.getString("authority"))
                assertEquals(5,manifest.getJSONArray("files").length())
            }
            saved.archive.inputStream().use { assertTrue(EvaluationRecoveryExport.verify(saved,it)) }
            assertFalse(EvaluationRecoveryExport.verify(saved,ByteArrayInputStream(ByteArray(saved.archiveBytes.toInt()))))
            assertThrows(IllegalArgumentException::class.java) {
                EvaluationRecoveryExport.clearQuarantine(root,saved,"0".repeat(64))
            }
            assertEquals(4,EvaluationRecoveryExport.clearQuarantine(root,saved,saved.archiveHash))
            assertEquals("foreign original bytes",File(pending,"foreign.json").readText())
            assertEquals(0,quarantine.listFiles()!!.size)
            val logs=File(root,"evaluation_recovery_cleanup_v1.jsonl").readLines()
            assertEquals(8,logs.size)
            logs.forEach { assertEquals(saved.archiveHash,JSONObject(it).getString("archive_sha256")) }
            assertEquals(4,logs.count { JSONObject(it).getString("action")=="QUARANTINE_REMOVAL_COMPLETED" })
            EvaluationRecoveryExport.releaseArchive(saved)
        } finally { parent.deleteRecursively() }
    }

    @Test fun changedOrNewQuarantineEvidenceRefusesCleanupBeforeDeletingAnyOriginal() {
        val parent=kotlin.io.path.createTempDirectory("native-eval-race").toFile()
        try {
            val root=File(parent,"no_backup").apply { mkdirs() }
            val q=File(root,EvaluationRecoveryExport.QUARANTINE).apply { mkdirs() }
            File(q,"first").writeText("first")
            val saved=EvaluationRecoveryExport.create(root,File(parent,"cache"))
            File(q,"new").writeText("new evidence")
            assertThrows(IllegalArgumentException::class.java) {
                EvaluationRecoveryExport.clearQuarantine(root,saved,saved.archiveHash)
            }
            assertEquals("first",File(q,"first").readText())
            assertEquals("new evidence",File(q,"new").readText())
            EvaluationRecoveryExport.releaseArchive(saved)
        } finally { parent.deleteRecursively() }
    }

    @Test fun linksAndYieldAbortCannotExportOrRemoveSourceBytes() {
        val parent=kotlin.io.path.createTempDirectory("native-eval-yield").toFile()
        try {
            val root=File(parent,"no_backup").apply { mkdirs() }
            val q=File(root,EvaluationRecoveryExport.QUARANTINE).apply { mkdirs() }
            File(q,"original").writeText("original")
            assertThrows(IllegalStateException::class.java) {
                EvaluationRecoveryExport.create(root,File(parent,"cache")) { error("market priority") }
            }
            val foreign=File(parent,"outside").apply { writeText("outside") }
            java.nio.file.Files.createSymbolicLink(File(q,"link").toPath(),foreign.toPath())
            assertThrows(IllegalArgumentException::class.java) {
                EvaluationRecoveryExport.create(root,File(parent,"cache"))
            }
            assertEquals("original",File(q,"original").readText())
            assertEquals("outside",foreign.readText())
            java.nio.file.Files.delete(File(q,"link").toPath())
            val saved=EvaluationRecoveryExport.create(root,File(parent,"cache"))
            assertThrows(IllegalStateException::class.java) {
                EvaluationRecoveryExport.clearQuarantine(root,saved,saved.archiveHash) { error("market priority") }
            }
            assertEquals("original",File(q,"original").readText())
            EvaluationRecoveryExport.releaseArchive(saved)
        } finally { parent.deleteRecursively() }
    }

    @Test fun orphanSweepPreservesActiveLeaseDuringCopyAndNeverTouchesEvidence() {
        val parent=kotlin.io.path.createTempDirectory("native-eval-orphan").toFile()
        try {
            val root=File(parent,"no_backup").apply { mkdirs() }
            val q=File(root,EvaluationRecoveryExport.QUARANTINE).apply { mkdirs() }
            val pending=File(root,EvaluationRecoveryExport.QUEUE).apply { mkdirs() }
            val original=File(q,"original").apply { writeText("original") }
            File(pending,"foreign.json").writeText("pending")
            val cache=File(parent,"cache").apply { mkdirs() }
            val orphan=File(cache,"evaluation-recovery-123.zip").apply { writeText("old") }
            val unrelated=File(cache,"other.zip").apply { writeText("unrelated") }
            val dir=File(cache,"evaluation-recovery-456.zip").apply { mkdirs() }
            val link=File(cache,"evaluation-recovery-789.zip")
            java.nio.file.Files.createSymbolicLink(link.toPath(), original.toPath())
            val first=EvaluationRecoveryExport.create(root,cache)
            try {
                assertFalse(orphan.exists())
                val copy=first.archive.readBytes()
                val second=EvaluationRecoveryExport.create(root,cache)
                try {
                    val stale=File(cache,"evaluation-recovery-987.zip").apply { writeText("orphan") }
                    assertThrows(IllegalStateException::class.java) {
                        EvaluationRecoveryExport.sweepOrphans(cache) { error("market priority") }
                    }
                    assertTrue(stale.exists())
                    assertEquals(1,EvaluationRecoveryExport.sweepOrphans(cache))
                    assertFalse(stale.exists())
                    assertTrue(first.archive.exists())
                    assertTrue(second.archive.exists())
                    assertTrue(unrelated.exists())
                    assertTrue(dir.isDirectory)
                    assertTrue(java.nio.file.Files.isSymbolicLink(link.toPath()))
                    val alias=File(parent,"cache-alias")
                    java.nio.file.Files.createSymbolicLink(alias.toPath(),cache.toPath())
                    assertEquals(0,EvaluationRecoveryExport.sweepOrphans(alias))
                    EvaluationRecoveryExport.releaseArchive(first)
                    assertFalse(first.archive.exists())
                    assertTrue(EvaluationRecoveryExport.verify(first,ByteArrayInputStream(copy)))
                    assertEquals("original",original.readText())
                    assertEquals("pending",File(pending,"foreign.json").readText())
                } finally { EvaluationRecoveryExport.releaseArchive(second) }
                assertFalse(cache.listFiles()!!.any { it.isFile && it.name.startsWith("evaluation-recovery-") && !java.nio.file.Files.isSymbolicLink(it.toPath()) })
            } finally { EvaluationRecoveryExport.releaseArchive(first) }
        } finally { parent.deleteRecursively() }
    }
}
