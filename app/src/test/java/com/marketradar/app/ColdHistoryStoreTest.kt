package com.marketradar.app

import java.io.File
import java.io.IOException
import java.time.Instant
import java.time.LocalDate
import org.json.JSONObject
import org.junit.After
import org.junit.Assert.*
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class ColdHistoryStoreTest {
    @get:Rule val temp = TemporaryFolder()
    private lateinit var files: File
    private lateinit var privateRoot: File
    private val objects = mutableMapOf<String, ByteArray>()
    private var corrupt = false
    private val remote = object : CloudVault.Remote {
        override fun put(hash: String, bytes: ByteArray) { objects[hash] = bytes.copyOf() }
        override fun get(hash: String): ByteArray = if (corrupt) byteArrayOf(0) else objects[hash]!!.copyOf()
    }
    private val vault = CloudVault(remote)
    private val now = Instant.parse("2026-11-30T00:00:00Z").toEpochMilli()
    private val today = LocalDate.parse("2026-11-30")
    private val path = "files/day_evaluation/snapshots_2026-11-01.json.gz"
    private fun local(p: String = path) = File(files, p.removePrefix("files/"))
    private fun store(owner: String = "owner-a") = ColdHistoryStore(files, privateRoot, owner, ColdHistoryStore.Budgets(0, 0))
    private fun file(p: String = path): File = local(p).also {
        it.parentFile.mkdirs(); it.writeText("same historical bytes for $p"); it.setLastModified(now - 4 * 86400000L)
    }
    private fun confirmed(p: String = path): JSONObject = JSONObject().put(p, vault.store(local(p).inputStream()))
    private fun trim(s: ColdHistoryStore = store(), entries: JSONObject = confirmed(), allowed: () -> Boolean = { true }, active: (String) -> Boolean = { false }, beforeDelete: (File) -> Unit = {}, afterReference: (File) -> Unit = {}) =
        s.trim(entries, vault, today, { now }, allowed, active, beforeDelete, afterReference)
    @Before fun setup() { files = temp.newFolder("files"); privateRoot = temp.newFolder("private"); EvaluationStore.resetForTest() }
    @After fun cleanup() { EvaluationStore.resetForTest() }

    @Test fun evictsOnlyAfterReadbackAndRestoresExactBytesAfterRestart() {
        val f = file(); val bytes = f.readBytes(); val entries = confirmed()
        val r = trim(entries = entries)
        assertEquals(1, r.evictedFiles); assertFalse(f.exists()); assertEquals(bytes.size.toLong(), r.bytesFreed)
        val restarted = store(); assertEquals(entries.toString(), restarted.remoteOnly().toString())
        assertTrue(restarted.hydrate(path, vault)); assertArrayEquals(bytes, f.readBytes())
        assertEquals(0, restarted.remoteOnly().length())
    }
    @Test fun pendingFileIsNeverEvicted() { val f = file(); assertEquals(0, trim(entries=JSONObject()).evictedFiles); assertTrue(f.exists()) }
    @Test fun localMutationAfterCheckpointRetained() { val f=file(); val e=confirmed(); f.appendText("new"); assertEquals(0,trim(entries=e).evictedFiles); assertTrue(f.exists()) }
    @Test fun sameSizeLocalMutationRetained() { val f=file(); val e=confirmed(); f.writeBytes(ByteArray(f.length().toInt()) { 65 }); f.setLastModified(now-4*86400000L); assertEquals(0,trim(entries=e).evictedFiles); assertTrue(f.exists()) }
    @Test fun remoteCorruptionRetainsLocal() { val f=file(); val e=confirmed(); corrupt=true; val r=trim(entries=e); assertEquals(0,r.evictedFiles); assertEquals(1,r.errors); assertTrue(f.exists()) }
    @Test fun recentDateProtected() { val p=path.replace("2026-11-01","2026-11-29"); val f=file(p); assertEquals(0,trim(entries=confirmed(p)).evictedFiles); assertTrue(f.exists()) }
    @Test fun recentlyModifiedOldDateProtected() { val f=file(); f.setLastModified(now); assertEquals(0,trim().evictedFiles); assertTrue(f.exists()) }
    @Test fun activeSessionProtected() { val f=file(); assertEquals(0,trim(active={true}).evictedFiles); assertTrue(f.exists()) }
    @Test fun pinnedReaderProtected() { val f=file(); EvaluationStore.beginRead("2026-11-01"); try { assertEquals(0,trim().evictedFiles); assertTrue(f.exists()) } finally { EvaluationStore.endRead("2026-11-01") } }
    @Test fun closedWindowDoesNoWork() { val f=file(); assertEquals(0,trim(allowed={false}).evictedFiles); assertTrue(f.exists()) }
    @Test fun changedDuringReadbackRetained() { val f=file(); assertEquals(0,trim(beforeDelete={it.writeText("changed")}).evictedFiles); assertEquals("changed",f.readText()) }
    @Test fun crashAfterReferenceBeforeDeleteLeavesSafeLocalCopy() { val f=file(); val r=trim(afterReference={throw IOException("crash")}); assertEquals(0,r.evictedFiles); assertTrue(f.exists()); assertTrue(store().hasReference(path)); assertEquals(0,store().remoteOnly().length()); assertTrue(store().hydrate(path,vault)); assertFalse(store().hasReference(path)) }
    @Test fun unavailableHydrationFailsAndRetainsReference() { file(); trim(); corrupt=true; try {store().hydrate(path,vault); fail()} catch (_:Exception) {} ;assertFalse(local().exists()); assertTrue(store().hasReference(path)); assertFalse(File(local().parentFile,local().name+".cold.tmp").exists()) }
    @Test fun wrongOwnerCannotReadOrEvict() { file(); trim(); try {store("owner-b").remoteOnly(); fail()} catch (_:IllegalArgumentException) {}; assertTrue(store().hasReference(path)) }
    @Test fun plainGenerationSupersedesRemoteGzip() { file(); trim(); val plain=File(local().path.removeSuffix(".gz"));plain.writeText("new plain"); assertEquals(0,store().remoteOnly().length());store().hydrate(path,vault);assertFalse(local().exists());assertEquals("new plain",plain.readText());assertFalse(store().hasReference(path)) }
    @Test fun cacheUsesSameVerifiedPath() { val p="files/evaluation_local_cache/brain_snapshots_2026-11-01.jsonl"; val f=file(p); val bytes=f.readBytes();assertEquals(1,trim(entries=confirmed(p)).evictedFiles);store().hydrate(p,vault);assertArrayEquals(bytes,f.readBytes()) }
    @Test fun paperAndUnknownFilesNeverEligible() { val p="files/paper_trades_export/2026-11-01.json";val f=file(p);assertEquals(0,trim(entries=confirmed(p)).evictedFiles);assertTrue(f.exists()) }
    @Test fun readerArrivingAfterRemoteReadbackIsProtected() { val f=file(); try { val r=trim(beforeDelete={EvaluationStore.beginRead("2026-11-01")});assertEquals(0,r.evictedFiles);assertTrue(f.exists()) } finally { EvaluationStore.endRead("2026-11-01") } }
    @Test fun underBudgetDoesNotFetchOrDelete() {val f=file();val e=confirmed();corrupt=true;val s=ColdHistoryStore(files,privateRoot,"owner-a");assertEquals(0,trim(s,e).errors);assertTrue(f.exists())}
    @Test fun historicalMetricsMirrorsShareTheEvaluationBudgetAndRemainRetrievable() {
        val p="files/evaluation_metrics_ledger/2026-11-01.json";val f=file(p);val bytes=f.readBytes()
        val r=trim(entries=confirmed(p));assertEquals(1,r.evictedFiles);assertFalse(f.exists())
        assertTrue(store().remoteOnly().has(p));store().hydrate(p,vault);assertArrayEquals(bytes,f.readBytes())
    }
    @Test fun corruptedPrivateReferenceCannotBePublishedOrHydrated() {
        file();trim()
        val index=File(privateRoot,ColdHistoryStore.INDEX);val doc=JSONObject(index.readText())
        doc.getJSONObject("entries").getJSONObject(path).put("sha256","b".repeat(64));index.writeText(doc.toString())
        try {store().remoteOnly();fail()} catch(_:IllegalArgumentException){}
        assertFalse(local().exists());assertTrue(index.exists())
    }
    @Test fun originalTeacherReportIsRetainedAndRestoredRatherThanRecomputed() {
        val p="files/day_evaluation/teacher_research_2026-11-01.json";val f=file(p);val bytes=f.readBytes()
        assertEquals(1,trim(entries=confirmed(p)).evictedFiles)
        assertTrue(store().remoteOnly().has(p));store().hydrate(p,vault);assertArrayEquals(bytes,f.readBytes())
    }
}
