package com.marketradar.app

import java.nio.file.Files
import java.time.LocalDate
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class BnfPollArchiveTest {
    @Test fun archivedSessionCanBeRetrievedThroughShardedCandidate() {
        val objects = mutableMapOf<String, ByteArray>()
        val remote = object : CloudVault.Remote {
            override fun put(hash: String, bytes: ByteArray) { objects.putIfAbsent(hash, bytes.copyOf()) }
            override fun get(hash: String): ByteArray = objects.getValue(hash).copyOf()
        }
        val vault = CloudVault(remote)
        val data = """{"schema":"bnf_poll_evidence_v1","session":"2026-12-10","records":[],"omitted":0}""".toByteArray()
        val entry = vault.store(data.inputStream())
        val hash = CloudVault.hash(data)
        val prefix = CloudVault.hash("bnf_poll_evidence_v1/2026-12-10.json".toByteArray()).take(16)
        val path = "files/${CloudArchive.DIRECTORY}/${prefix}_${hash}.bin"
        val entries = JSONObject().put(path, entry)
        repeat(600) { entries.put("files/session/snapshot_$it.json", entry) }
        val candidate = vault.publishShardedManifest(entries, 543)
        val recovered = vault.manifest(candidate, 543).getJSONObject("entries")
        assertEquals("2026-12-10", JSONObject(BnfPollArchive.readSnapshots(vault, recovered, "2026-12-10")
            .getString(0)).getString("session"))
    }

    @Test fun uploadedArchiveCanBeVerifiedAndRead() {
        val objects = mutableMapOf<String, ByteArray>()
        val remote = object : CloudVault.Remote {
            override fun put(hash: String, bytes: ByteArray) { objects[hash] = bytes }
            override fun get(hash: String): ByteArray = objects.getValue(hash)
        }
        val vault = CloudVault(remote)
        val data = """{"schema":"bnf_poll_evidence_v1","session":"2026-12-10","records":[{"as_of_ms":8,"price":64000.0}],"omitted":0}""".toByteArray()
        val entry = vault.store(data.inputStream())
        val hash = CloudVault.hash(data)
        val prefix = CloudVault.hash("bnf_poll_evidence_v1/2026-12-10.json".toByteArray()).take(16)
        val path = "files/${CloudArchive.DIRECTORY}/${prefix}_${hash}.bin"
        val entries = JSONObject().put(path, entry)
        val retrieved = BnfPollArchive.readSnapshots(vault, entries, "2026-12-10")
        assertEquals(data.toString(Charsets.UTF_8), org.json.JSONArray(retrieved.toString()).getString(0))
        val chunk = entry.getJSONArray("chunks").getJSONObject(0).getString("hash")
        objects[chunk] = "corrupt".toByteArray()
        try {
            BnfPollArchive.readSnapshots(vault, entries, "2026-12-10")
            throw AssertionError("corrupt archive accepted")
        } catch (_: IllegalArgumentException) { }
    }

    @Test fun rolledSessionNeedsCloudOnlyWhenLocalSegmentIsMissingOrInvalid() {
        val root = Files.createTempDirectory("bnf-archive-pruned").toFile()
        try {
            val session = "2026-12-15"
            val source = "bnf_poll_evidence_v1/$session.json"
            val active = root.resolve(source)
            active.parentFile!!.mkdirs()
            val segment = """{"schema":"bnf_poll_evidence_v1","session":"2026-12-15","records":[],"omitted":0}"""
            val hash = CloudVault.hash(segment.toByteArray())
            val prefix = CloudVault.hash(source.toByteArray()).take(16)
            val staged = root.resolve("${CloudArchive.DIRECTORY}/${prefix}_$hash.bin")
            staged.parentFile!!.mkdirs()
            active.writeText(JSONObject().put("segments", org.json.JSONArray().put(hash)).toString())
            assertTrue(BnfPollArchive.needsCloudSegments(root, session))
            staged.writeText(segment)
            assertFalse(BnfPollArchive.needsCloudSegments(root, session))
            staged.writeText("corrupt")
            assertTrue(BnfPollArchive.needsCloudSegments(root, session))
        } finally {
            root.deleteRecursively()
        }
    }

    @Test fun stagesBeforeReleaseAndRequiresCurrentOwnerManifest() {
        val root = Files.createTempDirectory("bnf-archive").toFile()
        try {
            val dir = root.resolve("bnf_poll_evidence_v1").apply { mkdirs() }
            val file = dir.resolve("2026-12-10.json").apply { writeText("evidence") }
            val today = LocalDate.parse("2026-12-11")
            var staged = 0
            var released = 0
            fun run(entries: JSONObject, owner: () -> Boolean) {
                BnfPollArchive.maintain(root, today, entries, owner,
                    release = { _, _, _ -> released++; "RELEASED" }, stage = { staged++; true })
            }
            run(JSONObject()) { true }
            assertEquals(1, staged)
            assertEquals(0, released)
            val hash = EvaluationStore.sha256Plain(file)
            val name = CloudVault.hash("bnf_poll_evidence_v1/${file.name}".toByteArray()).take(16) + "_" + hash + ".bin"
            val entries = JSONObject().put("files/${CloudArchive.DIRECTORY}/$name", JSONObject().put("sha256", hash))
            run(entries) { false }
            assertEquals(0, released)
            var checks = 0
            run(entries) { ++checks == 1 }
            assertEquals(0, released)
            run(entries) { true }
            assertEquals(1, released)
            file.writeText("changed")
            run(entries) { true }
            assertEquals(1, released)
            assertEquals(2, staged)
        } finally {
            root.deleteRecursively()
        }
    }
}
