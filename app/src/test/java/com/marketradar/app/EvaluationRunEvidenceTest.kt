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
            assertTrue(staged.isFile)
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
            assertArrayEquals(original,checkpoint.readBytes())
        } finally { root.deleteRecursively() }
    }
}
