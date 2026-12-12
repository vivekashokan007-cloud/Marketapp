package com.marketradar.app

import org.junit.Assert.*
import org.junit.Test
import java.io.File

/** 27 Nov R2: the scheduling bound itself (pure JVM). End-to-end frequency/bytes: CloudRecoveryLargeInventoryTest. */
class RecoveryBudgetTest {
    private val h = RecoveryBudget.History(lastFullEndWallMs = 1_000_000L, lastFullDurationMs = 250_000L)
    private fun input(now: Long, reason: String? = null, history: RecoveryBudget.History? = h, bg: Boolean = false, trigger: String = "scheduled") =
        RecoveryBudget.Input(reason, history, now, bg, trigger)

    @Test fun gapIsTheDutyCycleClampedToFiveToFifteenMinutes() {
        assertEquals(RecoveryBudget.MIN_GAP_MS, RecoveryBudget.gapMs(0))
        assertEquals(RecoveryBudget.MIN_GAP_MS, RecoveryBudget.gapMs(20_000))        // 20 s pass -> 3 min -> 5 min floor
        assertEquals(810_000L, RecoveryBudget.gapMs(90_000))                          // 90 s pass -> 13.5 min (10 % duty)
        assertEquals(RecoveryBudget.MAX_GAP_MS, RecoveryBudget.gapMs(250_000))        // phone's ~250 s pass -> 15 min cap
        assertEquals(RecoveryBudget.MAX_GAP_MS, RecoveryBudget.gapMs(Long.MAX_VALUE / 100))
    }

    @Test fun immediateSafetyRunsDuringCooldownButExpensiveRetriesBackOff() {
        val sha = "a".repeat(64)
        fun hist(token: String) = RecoveryBudget.History(1_000_000L, 250_000L, lastPrereq = token)
        fun dec(reason: String?, prereq: String, hist: RecoveryBudget.History, bg: Boolean = true, now: Long = 1_000_001L) =
            RecoveryBudget.decide(RecoveryBudget.Input(reason, hist, now, bg, "scheduled", prereq))
        assertEquals(RecoveryBudget.RUN, dec("REVISION_CHANGED", "REVISION_CHANGED|4|$sha", hist("OK")))
        assertEquals(RecoveryBudget.RUN, dec("MANIFEST_CHANGED", "MANIFEST_CHANGED|3|" + "b".repeat(64), hist("OK")))
        for (r in listOf("RESTORE_PENDING", "NOT_INITIALIZED", "NOT_READY", "NOT_MONITOR_READY", "WEB_CAPTURE_FAILED"))
            assertTrue(r, dec(r, "$r|3|$sha", hist("$r|3|$sha")).startsWith("DEFER_COOLDOWN_"))
        val failed = hist("WEB_CAPTURE_FAILED|3|$sha")
        // The same unresolved prerequisite does not hash every tick, but a change re-evaluates immediately.
        assertEquals(RecoveryBudget.RUN, dec("WEB_CAPTURE_FAILED", "WEB_CAPTURE_FAILED|3|" + "b".repeat(64), failed))
        assertEquals(RecoveryBudget.RUN, dec(null, "OK", failed))
        // An upgrade with no recorded token stays on the existing cooldown.
        val upgraded = RecoveryBudget.History(1_000_000L, 250_000L, lastPrereq = "")
        assertTrue(dec("WEB_CAPTURE_FAILED", "WEB_CAPTURE_FAILED|3|$sha", upgraded).startsWith("DEFER_COOLDOWN_"))
    }

    @Test fun correctnessReasonClassification() {
        val ok = "a".repeat(64)
        fun reason(ready: Boolean = true, mon: Boolean = true, restore: Boolean = false, web: Boolean = false, init: Boolean = true,
                   rev: Long = 3, local: Long = 3, head: String = ok, localSha: String = ok) =
            RecoveryBudget.correctnessReason(ready, mon, restore, web, init, rev, local, head, localSha)
        assertNull(reason())
        assertEquals("RESTORE_PENDING", reason(restore = true)); assertEquals("NOT_INITIALIZED", reason(init = false))
        assertEquals("NOT_READY", reason(ready = false)); assertEquals("NOT_MONITOR_READY", reason(mon = false))
        assertEquals("WEB_CAPTURE_FAILED", reason(web = true)); assertEquals("REVISION_CHANGED", reason(rev = 4))
        assertEquals("MANIFEST_CHANGED", reason(head = "b".repeat(64))); assertEquals("MANIFEST_CHANGED", reason(head = "", localSha = ""))
        assertTrue(RecoveryBudget.isImmediateSafety("REVISION_CHANGED"))
        assertTrue(RecoveryBudget.isImmediateSafety("MANIFEST_CHANGED"))
        assertFalse(RecoveryBudget.isImmediateSafety("WEB_CAPTURE_FAILED"))
        assertFalse(RecoveryBudget.isImmediateSafety(null))
    }

    @Test fun cooldownThenBackgroundRuleWithPersistedHistory() {
        assertEquals(RecoveryBudget.RUN, RecoveryBudget.decide(input(5_000_000L, history = null)))             // first ever
        assertEquals(RecoveryBudget.RUN, RecoveryBudget.decide(input(999_999L)))                               // clock went back
        assertEquals("DEFER_COOLDOWN_900s", RecoveryBudget.decide(input(1_000_000L)))
        assertEquals("DEFER_COOLDOWN_1s", RecoveryBudget.decide(input(1_899_999L)))
        assertEquals(RecoveryBudget.RUN, RecoveryBudget.decide(input(1_900_000L)))
        assertEquals("DEFER_BACKGROUND_UNTIL_WORKER", RecoveryBudget.decide(input(1_900_000L, bg = true)))
        assertEquals(RecoveryBudget.RUN, RecoveryBudget.decide(input(1_900_000L, bg = true, trigger = "worker")))
        assertTrue(RecoveryBudget.decide(input(1_000_000L, bg = true, trigger = "worker")).startsWith("DEFER_COOLDOWN_")) // worker obeys cooldown
    }

    /** Worst case on the phone's measured numbers (REPLAY of server timings: one inventory hash ~83 s, 3 per old pass). */
    @Test fun worstCaseHashingIoPerHourIsBoundedByTheGap() {
        val inventory = 14_511L * 1024 * 1024
        val pass = 166_000L                     // R2 FULL pass: 2 inventory hashes x ~83 s (upload/commit excluded)
        val gap = RecoveryBudget.gapMs(pass)
        val passesPerHour = 3_600_000.0 / (gap + pass)
        val gibPerHour = passesPerHour * 2 * inventory / (1024.0 * 1024 * 1024)
        assertEquals(RecoveryBudget.MAX_GAP_MS, gap)
        assertTrue("passes/h=$passesPerHour", passesPerHour < 3.4)
        assertTrue("GiB/h=$gibPerHour", gibPerHour < 97.0)
        val duty = pass.toDouble() / (gap + pass)
        assertTrue("duty=$duty exceeds the 10% target because MAX_GAP caps the delay", duty > 0.10 && duty < 0.16)
        println("R2_MEASURE scenario=phone_model gap_ms=$gap passes_per_hour=${"%.2f".format(passesPerHour)} gib_hashed_per_hour=${"%.1f".format(gibPerHour)} " +
            "legacy_gib_per_hour=${"%.1f".format(3_600_000.0 / 250_000 * 3 * inventory / (1024.0 * 1024 * 1024))} cpu_duty=${"%.3f".format(pass.toDouble() / (gap + pass))}")
    }

    private fun src(name: String) = listOf(File("src/main/java/com/marketradar/app/$name"),
        File("app/src/main/java/com/marketradar/app/$name")).first { it.exists() }.readText()

    @Test fun deferPathRunsAfterClaimAndGateAndCannotCommitPruneDeleteOrHash() {
        val body = src("CloudRecovery.kt").substringAfter("private fun runPassMeasured(").substringBefore("private const val UPLOAD_THREADS")
        val gateStage = body.indexOf("stats.stage(\"gate\")")
        val budget = body.indexOf("val budget = RecoveryBudget.decide(")
        val priority = body.indexOf("MaintenancePriority.startAllowed()")
        val walk = body.indexOf("collectStableInventory(c, stats, revision, headManifest)")
        val restoreBudget = body.indexOf("val restoreBudget = RecoveryBudget.decide(")
        assertTrue(restoreBudget in 0 until gateStage)
        assertTrue(body.indexOf("head = transport.rpc(\"mr_cloud_claim\", claim)") in 0 until restoreBudget)
        // 1 Dec 2026: the cooldown and the priority window are decided BEFORE the inventory walk.
        // On the phone a DEFER spent 10-58 s walking before it deferred (gate_ms=58141 budget=DEFER_COOLDOWN_6s).
        assertTrue("budget=$budget walk=$walk", budget in gateStage until walk)
        assertTrue("priority=$priority walk=$walk", priority in budget until walk)
        val defer = body.substringAfter("if (budget != RecoveryBudget.RUN").substringAfter("{").substringBefore("return\n")
        val priorityDefer = body.substringAfter("!MaintenancePriority.startAllowed()) {").substringBefore("return\n")
        for (block in listOf(defer, priorityDefer)) {
            for (forbidden in listOf("publishManifest", "publishRecoveryManifest", "mr_cloud_commit", "pruneAcknowledged", "delete", "fingerprints(", "vault.",
                    "putLong(\"revision\"", "verifiedBaseline =", "VERIFIED_CHECKPOINT", "inventory(", "hashStable(", "writeCurrent", "writePending"))
                assertFalse(forbidden, block.contains(forbidden))
            assertTrue(block.contains("LOCAL_CHANGES_PENDING_UPLOAD"))
        }
        // No whole-inventory SHA-256 remains on the checkpoint path: only changed paths are hashed,
        // and the after-upload check is a re-stat. (The restore path, before the gate, still hashes.)
        val full = body.substring(walk)
        assertEquals(0, Regex("fingerprints\\((sources|inventory\\(c\\))\\)").findAll(full).count())
        assertTrue(full.contains("hashStable(source, sig, stats) {"))
        assertTrue(full.contains("val now = try { sourceSignature(source) }"))
        // The after-upload re-stat precedes manifest publication; the candidate baseline is durable
        // before the commit RPC and promoted only after head readback.
        val restat = full.indexOf("val now = try { sourceSignature(source) }")
        val publish = full.indexOf("vault.publishRecoveryManifest(")
        val pending = full.indexOf("persistPending(c, ")
        val commit = full.indexOf("\"mr_cloud_commit\"")
        val readback = full.indexOf("\"HEAD_READBACK_MISMATCH\"")
        val promote = full.indexOf("persistPromote(c)")
        assertTrue("restat=$restat publish=$publish", restat in 0 until publish)
        assertTrue("publish=$publish pending=$pending commit=$commit", publish in 0 until pending && pending < commit)
        assertTrue("readback=$readback promote=$promote", readback in 0 until promote)
        assertTrue(full.indexOf("stats.commitConfirmed = true") > readback)
        // The storage walk is queued off the monitor; runPass never walks storage itself.
        val runPass = src("CloudRecovery.kt").substringAfter("@Synchronized fun runPass(").substringBefore("private const val BUDGET_END")
        assertFalse(runPass.contains("logStorage(c)")); assertTrue(runPass.contains("requestStorageWalk(c)"))
    }
}
