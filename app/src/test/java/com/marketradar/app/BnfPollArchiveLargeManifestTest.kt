package com.marketradar.app

import android.app.Application
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config
import java.io.File
import java.nio.file.Files

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class BnfPollArchiveLargeManifestTest {
    @Test fun foundSessionSurvivesManifestLargerThanBothHydrationLimits() = withFixture { fixture ->
        if (System.getProperty("batch1.phoneHeap") == "true") {
            assertTrue(Runtime.getRuntime().maxMemory() <= 256L * 1024 * 1024)
        }
        val refs = JSONArray().put(fixture.shard(JSONObject().put(fixture.archivePath, fixture.archiveEntry)))
        val otherEntry = JSONObject(fixture.archiveEntry.toString()).put("fixture_padding", "x".repeat(180))
        val shardCount = 200
        repeat(shardCount) { shard ->
            val part = JSONObject()
            repeat(CloudVault.MAX_SHARD_ENTRIES) { row ->
                part.put("files/session/$shard/row_$row.json", otherEntry)
            }
            refs.put(fixture.shard(part))
        }
        val count = 1 + shardCount * CloudVault.MAX_SHARD_ENTRIES
        assertTrue(count > CloudVault.MAX_SHARDED_ENTRIES)
        assertTrue(fixture.shardBytes > CloudVault.MAX_SHARDED_BYTES)
        val result = fixture.read(fixture.root(refs, count))
        assertEquals(1, result.length())
        assertEquals(fixture.session, JSONObject(result.getString(0)).getString("session"))
    }

    @Test fun duplicateUnrelatedPathAndMissingLaterShardRefuseToReturnEarlierMatch() = withFixture { fixture ->
        val duplicate = "files/session/unrelated.json"
        val first = JSONObject().put(fixture.archivePath, fixture.archiveEntry).put(duplicate, fixture.archiveEntry)
        val firstHash = fixture.shard(first)
        val duplicateHash = fixture.shard(JSONObject().put(duplicate, fixture.archiveEntry))
        val root = fixture.root(JSONArray().put(firstHash).put(duplicateHash), 3)
        assertThrows(IllegalArgumentException::class.java) { fixture.read(root) }
        assertEquals(0, fixture.payloadReads)

        val missingRoot = fixture.root(JSONArray().put(firstHash).put("f".repeat(64)), 3)
        assertThrows(java.io.FileNotFoundException::class.java) { fixture.read(missingRoot) }
        assertEquals(0, fixture.payloadReads)
    }

    @Test fun legacyCheckpointStillSupportsSessionExport() = withFixture { fixture ->
        val root = fixture.vault.publishManifest(JSONObject().put(fixture.archivePath, fixture.archiveEntry), 559)
        assertEquals(fixture.session, JSONObject(fixture.read(root).getString(0)).getString("session"))
    }

    @Test fun routedCheckpointValidatesAllRoutesBeforeReturningEvidence() = withFixture { fixture ->
        val otherBucket = if (fixture.prefix.startsWith("0")) '1' else '0'
        val entries = JSONObject().put(fixture.archivePath, fixture.archiveEntry)
            .put("files/${CloudArchive.DIRECTORY}/${otherBucket}abcd_file.bin", fixture.archiveEntry)
        repeat(800) { entries.put("files/session/evidence_$it.json", fixture.archiveEntry) }
        val root = fixture.vault.publishShardedManifest(entries, 560)
        assertEquals(entries.length(), fixture.vault.manifest(root, 560).getJSONObject("entries").length())
        assertEquals(fixture.session, JSONObject(fixture.read(root).getString(0)).getString("session"))
        assertEquals("fresh root plus hash-verified cached shard reads", 1, fixture.freshReads)
    }

    @Test fun malformedRoutingCannotHideSession() = withFixture { fixture ->
        val shard = fixture.shard(JSONObject().put(fixture.archivePath, fixture.archiveEntry))
        val bytes = JSONObject().put("format",2).put("version_code",560).put("entry_count",1)
            .put("shards",JSONArray().put(shard)).put("archive_buckets",JSONArray().put(JSONArray().put(-1).put(1)))
            .toString().toByteArray()
        val root = fixture.save(bytes)
        assertThrows(IllegalArgumentException::class.java) { fixture.read(root) }
        assertEquals(0, fixture.payloadReads)
    }

    private fun withFixture(test: (Fixture) -> Unit) {
        val dir = Files.createTempDirectory("mr-large-archive-test").toFile()
        try {
            val fixture = Fixture(dir)
            test(fixture)
            assertTrue("the temporary uniqueness index must be removed", fixture.cache.list().orEmpty().isEmpty())
        } finally {
            dir.deleteRecursively()
        }
    }

    private class Fixture(dir: File) {
        val session = "2026-12-10"
        val cache = dir.resolve("cache").apply { mkdir() }
        private val objects = dir.resolve("objects").apply { mkdir() }
        var shardBytes = 0L
        var payloadReads = 0
        var freshReads = 0
        val vault: CloudVault = CloudVault(object : CloudVault.Remote {
            override fun put(hash: String, bytes: ByteArray) { objects.resolve(hash).writeBytes(bytes) }
            override fun get(hash: String): ByteArray = objects.resolve(hash).readBytes()
                .also { if (hash == payloadHash) payloadReads++ }
            override fun getFresh(hash: String): ByteArray = objects.resolve(hash).readBytes().also { freshReads++ }
        })
        private val data = """{"schema":"bnf_poll_evidence_v1","session":"$session","records":[]}""".toByteArray()
        val archiveEntry: JSONObject = vault.store(data.inputStream())
        private val payloadHash: String = archiveEntry.getJSONArray("chunks").getJSONObject(0).getString("hash")
        val prefix = CloudVault.hash("bnf_poll_evidence_v1/$session.json".toByteArray()).take(16)
        val archivePath = "files/${CloudArchive.DIRECTORY}/${prefix}_${CloudVault.hash(data)}.bin"

        fun shard(entries: JSONObject): String {
            val bytes = JSONObject().put("entries", entries).toString().toByteArray()
            shardBytes += bytes.size
            return save(bytes)
        }

        fun root(refs: JSONArray, count: Int): String = save(JSONObject().put("format", CloudVault.SHARDED_FORMAT)
            .put("version_code", 560).put("shards", refs).put("entry_count", count).toString().toByteArray())

        fun save(bytes: ByteArray): String = CloudVault.hash(bytes).also { objects.resolve(it).writeBytes(bytes) }

        fun read(root: String): JSONArray {
            freshReads = 0
            return BnfPollArchive.readFromManifest(vault, root, 560, session, cache)
        }
    }
}
