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
        } finally { parent.deleteRecursively() }
    }
}
