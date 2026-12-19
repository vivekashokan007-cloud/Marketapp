package com.marketradar.app

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import java.io.File
import java.time.Instant

class EvaluationRunEvidenceTest {
    private val owner = "10000000-0000-4000-8000-000000000001"
    private val other = "10000000-0000-4000-8000-000000000002"
    private val now = Instant.parse("2026-12-21T11:00:00Z").toEpochMilli()
    @Test fun stagesSurviveRestartAndAreNeverReattributed() {
        val root = kotlin.io.path.createTempDirectory("eval-evidence").toFile()
        try {
            val queue = File(root, "pending")
            val first = EvaluationRunLedger.newRun("2026-12-18").put("evidence_owner_id", owner)
            EvaluationRunLedger.refreshCompletionFlags(first)
            val initial = first.toString()
            EvaluationRunEvidence.stage(queue, owner, first, null, now)
            EvaluationRunEvidence.stage(queue, owner, first, null, now)
            assertEquals(1, queue.listFiles()!!.size)
            EvaluationRunLedger.setStage(first,"input_coverage","verified")
            EvaluationRunEvidence.stage(queue, owner, first, initial, now+1)
            assertEquals(2, queue.listFiles()!!.size)
            val docs=queue.listFiles()!!.map { JSONObject(it.readText()) }.sortedBy { it.getLong("observed_ms") }
            assertTrue(docs[0].isNull("previous_run_sha256"))
            assertEquals(docs[0].getString("run_sha256"),docs[1].getString("previous_run_sha256"))
            assertEquals(0,EvaluationRunEvidence.enqueueRaw(queue,root,other))
            assertEquals(2,EvaluationRunEvidence.enqueueRaw(queue,root,owner))
            assertEquals(0,queue.listFiles()!!.size)
            val captures=File(root,BnfRawCapture.DIRECTORY).listFiles()!!.filter { it.extension=="json" }
            assertEquals(2,captures.size)
            captures.forEach {
                val row=BnfSourceUploader.captureRow(it,it.nameWithoutExtension,owner)
                assertEquals("/evaluation-run",row.getString("endpoint"))
                assertEquals("2026-12-18",row.getString("session_date"))
                assertEquals(owner,row.getString("owner_id"))
                assertThrows(IllegalArgumentException::class.java) {
                    BnfSourceUploader.captureRow(it,it.nameWithoutExtension,other)
                }
            }
        } finally { root.deleteRecursively() }
    }

    @Test fun corruptCheckpointAndUnavailableStorageDoNotAcknowledge() {
        val root=kotlin.io.path.createTempDirectory("eval-evidence-fail").toFile()
        try {
            val queue=File(root,"pending")
            val run=EvaluationRunLedger.newRun("2026-12-18").put("evidence_owner_id",owner)
            EvaluationRunLedger.refreshCompletionFlags(run)
            EvaluationRunEvidence.stage(queue,owner,run,null,now)
            val staged=queue.listFiles()!!.single()
            staged.writeText(JSONObject(staged.readText()).put("run_sha256","0".repeat(64)).toString())
            assertEquals(0,EvaluationRunEvidence.enqueueRaw(queue,root,owner))
            assertFalse(staged.exists())
            assertTrue(File(root,"pending_quarantine_v1").listFiles()!!.single().isFile)
            assertFalse(BnfRawCapture.record(root,EvaluationRunEvidence.URL,now,now,200,"{}".toByteArray()))
            val blocked=File(root,"blocked").apply { writeText("not directory") }
            assertThrows(IllegalArgumentException::class.java) {
                EvaluationRunEvidence.stage(blocked,owner,run,null,now)
            }
        } finally { root.deleteRecursively() }
    }

    @Test fun oversizedExistingCheckpointIsPreservedAndNeverAcknowledged() {
        val root=kotlin.io.path.createTempDirectory("eval-evidence-oversized").toFile()
        try {
            val queue=File(root,"pending")
            val run=EvaluationRunLedger.newRun("2026-12-18").put("evidence_owner_id",owner)
            EvaluationRunLedger.refreshCompletionFlags(run)
            EvaluationRunEvidence.stage(queue,owner,run,null,now)
            val checkpoint=queue.listFiles()!!.single()
            val original=ByteArray(6*1024*1024+1) { 'x'.code.toByte() }
            checkpoint.writeBytes(original)
            assertThrows(BnfBoundedBody.TooLarge::class.java) {
                EvaluationRunEvidence.stage(queue,owner,run,null,now+1)
            }
            assertEquals(0,EvaluationRunEvidence.enqueueRaw(queue,root,owner))
            assertArrayEquals(original,File(root,"pending_quarantine_v1").listFiles()!!.single().readBytes())
        } finally { root.deleteRecursively() }
    }

    private fun fill(queue: File, who: String, n: Int) {
        repeat(n) {
            val run=EvaluationRunLedger.newRun("2026-12-18",revision=it+100).put("evidence_owner_id",who)
            EvaluationRunEvidence.stage(queue,who,run,null,now)
        }
    }

    @Test fun fullOwnQueueRetainsValidEvidenceAndResumesAfterTransfer() {
        val root=kotlin.io.path.createTempDirectory("eval-capacity").toFile()
        try {
            val queue=File(root,"pending")
            fill(queue,owner,EvaluationRunEvidence.MAX_QUEUE_FILES-1)
            val run=EvaluationRunLedger.newRun("2026-12-18").put("evidence_owner_id",owner)
            EvaluationRunEvidence.stage(queue,owner,run,null,now)
            val first=run.toString()
            val files=queue.listFiles()!!.associate { it.name to it.readBytes() }
            EvaluationRunEvidence.stage(queue,owner,run,null,now+1)
            EvaluationRunLedger.setStage(run,"input_coverage","verified")
            val ex=assertThrows(EvaluationRunEvidence.Backpressure::class.java) {
                EvaluationRunEvidence.stage(queue,owner,run,first,now+2)
            }
            assertEquals("FILE_LIMIT",ex.reason)
            files.forEach { (name,bytes) -> assertArrayEquals(bytes,File(queue,name).readBytes()) }
            assertEquals(0,EvaluationRunEvidence.enqueueRaw(queue,root,other))
            val blocked=File(root,"blocked-capture").apply { mkdirs() }
            File(blocked,BnfRawCapture.DIRECTORY).writeText("storage unavailable")
            assertEquals(0,EvaluationRunEvidence.enqueueRaw(queue,blocked,owner,1))
            assertEquals(1,EvaluationRunEvidence.enqueueRaw(queue,root,owner,1))
            EvaluationRunEvidence.stage(queue,owner,run,first,now+3)
            assertEquals(EvaluationRunEvidence.MAX_QUEUE_FILES,queue.listFiles()!!.size)
        } finally { root.deleteRecursively() }
    }

    @Test fun foreignBacklogDoesNotBlockAnotherOwnerAndRemainsDrainable() {
        val root=kotlin.io.path.createTempDirectory("eval-foreign").toFile()
        try {
            val queue=File(root,"pending")
            fill(queue,other,EvaluationRunEvidence.MAX_QUEUE_FILES)
            val originals=queue.listFiles()!!.associate { it.name to it.readBytes() }
            EvaluationRunEvidence.stage(queue,owner,EvaluationRunLedger.newRun("2026-12-18").put("evidence_owner_id",owner),null,now)
            assertEquals(1,EvaluationRunEvidence.enqueueRaw(queue,root,owner))
            originals.forEach { (name,bytes) -> assertArrayEquals(bytes,File(queue,name).readBytes()) }
            assertEquals(1,EvaluationRunEvidence.enqueueRaw(queue,root,other,1))
        } finally { root.deleteRecursively() }
    }

    @Test fun malformedHeadOrphanTempsAndStrayDirectoryArePreservedAndDoNotStarve() {
        val root=kotlin.io.path.createTempDirectory("eval-quarantine").toFile()
        try {
            val queue=File(root,"pending").apply { mkdirs() }
            repeat(256) { File(queue,"${owner}_erun_${"%032x".format(it)}_${"a".repeat(64)}.json").writeText("malformed_$it") }
            repeat(256) { File(queue,"evaluation_$it.tmp").writeText("partial_$it") }
            File(queue,"stray").mkdirs()
            val run=EvaluationRunLedger.newRun("2026-12-18").put("evidence_owner_id",owner)
            EvaluationRunEvidence.stage(queue,owner,run,null,now)
            assertEquals(1,queue.listFiles()!!.size)
            assertEquals(1,EvaluationRunEvidence.enqueueRaw(queue,root,owner))
            val quarantine=File(root,"pending_quarantine_v1").listFiles()!!
            assertEquals(513,quarantine.size)
            assertEquals(256,quarantine.count { it.isFile && it.readText().startsWith("malformed_") })
            assertEquals(256,quarantine.count { it.isFile && it.readText().startsWith("partial_") })
            assertEquals(1,quarantine.count { it.isDirectory })
        } finally { root.deleteRecursively() }
    }

    @Test fun quarantineByteLimitRetainsOriginalAndFailsExplicitly() {
        val root=kotlin.io.path.createTempDirectory("eval-byte-limit").toFile()
        try {
            val queue=File(root,"pending").apply { mkdirs() }
            val large=File(queue,"legacy-oversized.json")
            val size=257L*1024*1024
            java.io.RandomAccessFile(large,"rw").use { it.setLength(size) }
            val run=EvaluationRunLedger.newRun("2026-12-18").put("evidence_owner_id",owner)
            val ex=assertThrows(EvaluationRunEvidence.Backpressure::class.java) {
                EvaluationRunEvidence.stage(queue,owner,run,null,now)
            }
            assertEquals("QUARANTINE_BYTE_LIMIT",ex.reason)
            assertEquals(size,large.length())
        } finally { root.deleteRecursively() }
    }

    @Test fun concurrentIntakeCannotOverrunTheLastCapacitySlot() {
        val root=kotlin.io.path.createTempDirectory("eval-concurrent-capacity").toFile()
        val executor=java.util.concurrent.Executors.newFixedThreadPool(2)
        try {
            val queue=File(root,"pending")
            fill(queue,owner,EvaluationRunEvidence.MAX_QUEUE_FILES-1)
            val start=java.util.concurrent.CountDownLatch(1)
            val jobs=(1..2).map { revision -> executor.submit<Boolean> {
                start.await()
                val run=EvaluationRunLedger.newRun("2026-12-18",revision=revision).put("evidence_owner_id",owner)
                try { EvaluationRunEvidence.stage(queue,owner,run,null,now); true }
                catch (_: EvaluationRunEvidence.Backpressure) { false }
            } }
            start.countDown()
            assertEquals(1,jobs.count { it.get(30,java.util.concurrent.TimeUnit.SECONDS) })
            assertEquals(EvaluationRunEvidence.MAX_QUEUE_FILES,queue.listFiles()!!.size)
        } finally { executor.shutdownNow(); root.deleteRecursively() }
    }

    @Test fun linkedQueueDoesNotReadWriteOrTransferForeignFiles() {
        val root=kotlin.io.path.createTempDirectory("eval-linked-capacity").toFile()
        try {
            val queue=File(root,"pending").apply { mkdirs() }
            val run=EvaluationRunLedger.newRun("2026-12-18").put("evidence_owner_id",owner)
            EvaluationRunEvidence.stage(queue,owner,run,null,now)
            val original=queue.listFiles()!!.single().readBytes()
            val alias=File(root,"alias")
            java.nio.file.Files.createSymbolicLink(alias.toPath(),queue.toPath())
            assertThrows(IllegalArgumentException::class.java) {
                EvaluationRunEvidence.stage(alias,owner,run,null,now+1)
            }
            assertEquals(0,EvaluationRunEvidence.enqueueRaw(alias,root,owner))
            assertArrayEquals(original,queue.listFiles()!!.single().readBytes())
            java.nio.file.Files.delete(alias.toPath())
        } finally { root.deleteRecursively() }
    }
    @Test fun readFailuresRetainValidCheckpointWhileDeterministicCorruptionIsInvalid() {
        val root=kotlin.io.path.createTempDirectory("eval-io-retry").toFile()
        try {
            val queue=File(root,"pending")
            EvaluationRunEvidence.stage(queue,owner,
                EvaluationRunLedger.newRun("2026-12-18").put("evidence_owner_id",owner),null,now)
            val file=queue.listFiles()!!.single()
            val original=file.readBytes()
            for (failure in listOf(java.io.IOException("transient read"),SecurityException("temporary access"))) {
                assertThrows(failure.javaClass) {
                    EvaluationRunEvidence.invalidReceipt(queue,file,owner) { throw failure }
                }
                assertEquals(0,EvaluationRunEvidence.enqueueRaw(queue,root,owner,reader={ throw failure }))
                assertArrayEquals(original,file.readBytes())
                assertFalse(File(root,"pending_quarantine_v1").exists())
            }
            assertFalse(EvaluationRunEvidence.invalidReceipt(queue,file,owner))
            assertTrue(EvaluationRunEvidence.invalidReceipt(queue,file,owner) { "not json" })
            assertTrue(EvaluationRunEvidence.invalidReceipt(queue,file,owner) { throw BnfBoundedBody.TooLarge() })
            assertEquals(1,EvaluationRunEvidence.enqueueRaw(queue,root,owner))
            assertFalse(file.exists())
        } finally { root.deleteRecursively() }
    }
}
