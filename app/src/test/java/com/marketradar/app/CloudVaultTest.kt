package com.marketradar.app

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import java.nio.file.Files
import java.io.ByteArrayOutputStream

class CloudVaultTest {
    @Test fun uploadProgressTelemetryCannotInvalidateTheRecoverySnapshot() {
        assertFalse(CloudDataPolicy.portablePreferenceFile("bnf_source_upload_status"))
        assertFalse(CloudDataPolicy.portablePreferenceFile("cloud_vault_v1"))
        assertTrue(CloudDataPolicy.portablePreferenceFile("market_radar"))
        assertTrue(CloudDataPolicy.portablePreferenceFile("cloud_web_cache_v1"))
    }
    @Test fun androidRootAliasesAreAllowedButChildSymlinksAreRejected() {
        val parent = Files.createTempDirectory("android-root-alias").toFile()
        try {
            val real = java.io.File(parent,"real").apply { mkdirs() }
            java.io.File(real,"state.json").writeText("state")
            val alias = Files.createSymbolicLink(java.io.File(parent,"alias").toPath(),real.toPath()).toFile()
            assertTrue(CloudDataPolicy.ownedFile(alias,java.io.File(alias,"state.json")))
            val other = java.io.File(parent,"outside").apply { writeText("must not upload") }
            val child = Files.createSymbolicLink(java.io.File(real,"child.json").toPath(),other.toPath()).toFile()
            assertFalse(CloudDataPolicy.ownedFile(real,child))
        } finally { parent.deleteRecursively() }
    }
    @Test fun networkDelayAndWallClockChangesCannotExtendADeviceLease() {
        val reply = JSONObject().put("server_now","2026-11-26T03:00:00Z").put("lease_until","2026-11-26T03:02:00Z")
        assertEquals(116_000L,CloudLeaseClock.deadline(reply,1000,2000))
        // Even a response delayed beyond its server lease gives no usable time.
        assertEquals(130_000L,CloudLeaseClock.deadline(reply,0,130_000))
    }
    class Memory: CloudVault.Remote {
        val objects = java.util.concurrent.ConcurrentHashMap<String, ByteArray>()
        var refuse = false
        override fun put(hash: String, bytes: ByteArray) { check(!refuse) { "OFFLINE" }; objects.putIfAbsent(hash, bytes.copyOf()) }
        override fun get(hash: String) = objects[hash]?.copyOf() ?: error("MISSING_OBJECT")
    }
    @Test fun shardedCandidatePreservesCompleteEntriesAndLegacyRoot() {
        val remote = Memory(); val vault = CloudVault(remote)
        val entry = vault.store("paper and archive content".byteInputStream())
        val entries = JSONObject()
        repeat(1100) { entries.put("files/session/file_$it.json", entry) }
        entries.put("files/cloud_history_outbox_v1/session.bin", entry)
        val legacy = vault.publishManifest(entries, 543)
        val candidate = vault.publishShardedManifest(entries, 543)
        assertEquals("identical source should reproduce its content-addressed root", candidate,
            vault.publishShardedManifest(entries, 543))
        val root = JSONObject(String(remote.objects.getValue(candidate), Charsets.UTF_8))
        assertEquals(2, root.getInt("format"))
        assertTrue(root.getJSONArray("shards").length() > 1)
        val hydrated = vault.manifest(candidate, 543).getJSONObject("entries")
        assertEquals(entries.length(), hydrated.length())
        val out = ByteArrayOutputStream()
        vault.restore(hydrated.getJSONObject("files/cloud_history_outbox_v1/session.bin"), out)
        assertEquals("paper and archive content", out.toString("UTF-8"))
        // Candidate creation never modifies or replaces the previous immutable checkpoint.
        assertEquals(entries.length(), vault.manifest(legacy, 543).getJSONObject("entries").length())
    }

    @Test fun missingOrCorruptManifestShardFailsClosed() {
        val remote = Memory(); val vault = CloudVault(remote)
        val entry = vault.store("position".byteInputStream())
        val candidate = vault.publishShardedManifest(JSONObject().put("files/position.json", entry), 543)
        val root = JSONObject(String(remote.objects.getValue(candidate), Charsets.UTF_8))
        val shard = root.getJSONArray("shards").getString(0)
        val original = remote.objects.remove(shard)!!
        assertThrows(IllegalStateException::class.java) { vault.manifest(candidate, 543) }
        remote.objects[shard] = original.copyOf().also { it[0] = (it[0].toInt() xor 1).toByte() }
        assertThrows(IllegalArgumentException::class.java) { vault.manifest(candidate, 543) }
    }
    @Test fun failedShardReadbackCannotProduceACommitCandidate() {
        val objects = java.util.concurrent.ConcurrentHashMap<String, ByteArray>()
        var corruptReadback = false
        val remote = object : CloudVault.Remote {
            override fun put(hash: String, bytes: ByteArray) { objects.putIfAbsent(hash, bytes.copyOf()) }
            override fun get(hash: String): ByteArray {
                val bytes = objects.getValue(hash).copyOf()
                return if (corruptReadback) bytes.also { it[0] = (it[0].toInt() xor 1).toByte() } else bytes
            }
        }
        val vault = CloudVault(remote)
        val entry = vault.store("safe".byteInputStream())
        val entries = JSONObject().put("files/position.json", entry)
        val previous = vault.publishManifest(entries, 543)
        corruptReadback = true
        assertThrows(IllegalArgumentException::class.java) { vault.publishShardedManifest(entries, 543) }
        corruptReadback = false
        assertEquals(1, vault.manifest(previous, 543).getJSONObject("entries").length())
    }
    @Test fun uploadCannotUseLocalCacheAsRemoteReadback() {
        var cached = byteArrayOf()
        var freshReads = 0
        val remote = object : CloudVault.Remote {
            override fun put(hash: String, bytes: ByteArray) { cached = bytes.copyOf() /* remote lost the write */ }
            override fun get(hash: String): ByteArray = cached.copyOf()
            override fun getFresh(hash: String): ByteArray { freshReads++; error("REMOTE_OBJECT_MISSING") }
        }
        assertThrows(IllegalStateException::class.java) { CloudVault(remote).publishManifest(JSONObject(), 543) }
        assertEquals(1, freshReads)
    }
    @Test fun oversizedShardedRootFailsBeforeFetchingItsShards() {
        val remote = Memory(); val vault = CloudVault(remote)
        val bogus = JSONObject().put("format", CloudVault.SHARDED_FORMAT).put("version_code", 543)
            .put("entry_count", CloudVault.MAX_SHARDED_ENTRIES + 1).put("shards", JSONArray())
            .toString().toByteArray(Charsets.UTF_8)
        val root = CloudVault.hash(bogus)
        remote.objects[root] = bogus
        assertThrows(IllegalArgumentException::class.java) { vault.manifest(root, 543) }
    }
    @Test fun phoneScaleManifestRemainsReadableAndRestorable() {
        if (System.getProperty("batch1.phoneHeap") == "true") {
            assertTrue("the bounded-heap run must actually use its configured heap",
                Runtime.getRuntime().maxMemory() <= 256L * 1024 * 1024)
        }
        val remote = Memory(); val vault = CloudVault(remote)
        val saved = vault.store("representative position".byteInputStream())
        val entries = JSONObject()
        repeat(22_415) { entries.put("files/session/evidence_$it.json", saved) }
        val rootHash = vault.publishRecoveryManifest(entries, 543, CloudVault.SHARDED_FORMAT)
        val rootBytes = remote.objects.getValue(rootHash)
        assertTrue("the root remains small at phone-scale", rootBytes.size < 65_536)
        val hydrated = vault.manifest(rootHash, 543).getJSONObject("entries")
        assertEquals(22_415, hydrated.length())
        val out = ByteArrayOutputStream()
        vault.restore(hydrated.getJSONObject("files/session/evidence_22414.json"), out)
        assertEquals("representative position", out.toString("UTF-8"))
    }
    @Test fun insertingOnePathReusesPreviouslyVerifiedImmutableShards() {
        val objects = java.util.concurrent.ConcurrentHashMap<String, ByteArray>()
        var puts = 0
        val remote = object : CloudVault.Remote {
            override fun put(hash: String, bytes: ByteArray) { puts++; objects.putIfAbsent(hash, bytes.copyOf()) }
            override fun get(hash: String): ByteArray = objects.getValue(hash).copyOf()
        }
        val firstWriter = CloudVault(remote)
        val entry = firstWriter.store("paper".byteInputStream())
        val entries = JSONObject()
        repeat(3000) { entries.put("files/session/evidence_$it.json", entry) }
        val previous = firstWriter.publishShardedManifest(entries, 543)
        val nextWriter = CloudVault(remote)
        nextWriter.manifest(previous, 543) // verify the previous head and each immutable shard
        entries.put("files/session/new_evidence.json", entry)
        puts = 0
        val current = nextWriter.publishShardedManifest(entries, 543)
        assertTrue("a small insertion should not reupload the entire index: puts=$puts", puts in 2..5)
        val after = nextWriter.manifest(current, 543).getJSONObject("entries")
        assertEquals(3001, after.length())
        assertTrue(after.has("files/session/new_evidence.json"))
    }
    @Test fun missingPreviouslyVerifiedShardIsRestoredBeforeRootIsPublished() {
        val objects = java.util.concurrent.ConcurrentHashMap<String, ByteArray>()
        val remote = object : CloudVault.Remote {
            override fun put(hash: String, bytes: ByteArray) { objects.putIfAbsent(hash, bytes.copyOf()) }
            override fun get(hash: String): ByteArray = objects.getValue(hash).copyOf()
            override fun hasVerifiedObject(hash: String, size: Int): Boolean = objects[hash]?.size == size
        }
        val writer = CloudVault(remote)
        val entry = writer.store("paper".byteInputStream())
        val entries = JSONObject()
        repeat(800) { entries.put("files/session/evidence_$it.json", entry) }
        val previous = writer.publishShardedManifest(entries, 543)
        val verified = CloudVault(remote)
        verified.manifest(previous, 543)
        val root = JSONObject(String(objects.getValue(previous), Charsets.UTF_8))
        val missing = root.getJSONArray("shards").getString(0)
        objects.remove(missing)
        val next = verified.publishShardedManifest(entries, 543)
        assertTrue("previously verified but missing index must be restored", objects.containsKey(missing))
        assertEquals(800, verified.manifest(next, 543).getJSONObject("entries").length())
    }
    @Test fun authenticatedShardHeadNeverTreatsErrorsOrWrongLengthsAsPresence() {
        assertTrue(CloudVault.verifiedShardHeadPresent(200, "42", 42))
        assertFalse(CloudVault.verifiedShardHeadPresent(404, null, 42))
        assertThrows(IllegalArgumentException::class.java) { CloudVault.verifiedShardHeadPresent(401, null, 42) }
        assertFalse(CloudVault.verifiedShardHeadPresent(400, null, 42))
        assertThrows(IllegalArgumentException::class.java) { CloudVault.verifiedShardHeadPresent(200, null, 42) }
        assertThrows(IllegalArgumentException::class.java) { CloudVault.verifiedShardHeadPresent(200, "41", 42) }
    }
    @Test fun migrationPreservesAllEntriesAndRollbackCandidateIncludesNewChanges() {
        val remote = Memory(); val vault = CloudVault(remote)
        val before = JSONObject().put("files/position.json", vault.store("before".byteInputStream()))
        val legacy = vault.publishRecoveryManifest(before, 543, null)
        assertEquals(CloudVault.FORMAT, vault.manifest(legacy, 543).getInt("format"))
        val migrated = vault.publishShardedManifest(before, 543)
        val after = JSONObject().put("files/position.json", vault.store("newer".byteInputStream()))
            .put("files/cloud_history_outbox_v1/evidence.bin", vault.store("archive".byteInputStream()))
        val current = vault.publishRecoveryManifest(after, 543, vault.manifest(migrated, 543).getInt("format"))
        assertEquals(CloudVault.SHARDED_FORMAT, vault.manifest(current, 543).getInt("format"))
        val rollbackCandidate = vault.publishLegacyRollbackCandidate(current, 543, 542)
        val rollbackEntries = vault.manifest(rollbackCandidate, 542).getJSONObject("entries")
        assertEquals(2, rollbackEntries.length())
        val restored = ByteArrayOutputStream()
        vault.restore(rollbackEntries.getJSONObject("files/position.json"), restored)
        assertEquals("newer", restored.toString("UTF-8"))
        assertTrue(rollbackEntries.has("files/cloud_history_outbox_v1/evidence.bin"))
        assertEquals(1, vault.manifest(legacy, 543).getJSONObject("entries").length())
    }

    @Test fun actualB559ReaderRejectsV2ButReadsLosslessLegacyCandidate() {
        val remote = Memory(); val vault = CloudVault(remote)
        val entries = JSONObject().put("files/position.json", vault.store("latest paper".byteInputStream()))
        val current = vault.publishShardedManifest(entries, 560)
        val oldRemote = object : CloudVaultB559.Remote {
            override fun put(hash: String, bytes: ByteArray) = remote.put(hash, bytes)
            override fun get(hash: String): ByteArray = remote.get(hash)
        }
        val old = CloudVaultB559(oldRemote)
        assertThrows(IllegalArgumentException::class.java) { old.manifest(current, 559) }
        val candidate = vault.publishLegacyRollbackCandidate(current, 560, 559)
        val restored = ByteArrayOutputStream()
        old.restore(old.manifest(candidate, 559).getJSONObject("entries").getJSONObject("files/position.json"), restored)
        assertEquals("latest paper", restored.toString("UTF-8"))
    }

    @Test fun oversizedCurrentCheckpointCannotProduceLossyLegacyRollback() {
        val remote = Memory(); val vault = CloudVault(remote)
        val entries = JSONObject()
        val entry = JSONObject().put("sha256", "a".repeat(64)).put("size", 1)
            .put("chunks", JSONArray()).put("padding", "x".repeat(8000))
        repeat(1100) { entries.put("files/archive/file_$it", entry) }
        val current = vault.publishRecoveryManifest(entries, 543, CloudVault.FORMAT)
        assertEquals(CloudVault.SHARDED_FORMAT, vault.manifest(current, 543).getInt("format"))
        assertThrows(IllegalArgumentException::class.java) { vault.publishLegacyRollbackCandidate(current, 543, 542) }
        assertEquals(1100, vault.manifest(current, 543).getJSONObject("entries").length())
    }
    @Test fun shardedCandidateRestoresPaperAndSettingsWithoutChangingLegacyCheckpoint() {
        val temp = Files.createTempDirectory("sharded-restore").toFile()
        try {
            val remote = Memory(); val vault = CloudVault(remote)
            val entries = JSONObject()
                .put("files/single_leg_v1/positions.json", vault.store("OPEN".byteInputStream()))
                .put("prefs/market_radar.json", vault.store("{\"capital\":250000}".byteInputStream()))
            val legacy = vault.publishManifest(entries, 543)
            val candidate = vault.publishShardedManifest(entries, 543)
            val hydrated = vault.manifest(candidate, 543)
            val stage = java.io.File(temp, "stage")
            vault.stage(hydrated, stage)
            val files = java.io.File(temp, "files").apply { mkdirs() }
            val privateRoot = java.io.File(temp, "private").apply { mkdirs() }
            val restoredPrefs = mutableMapOf<String, String>()
            CloudRestoreTransaction(files, privateRoot).activate(stage, hydrated.getJSONObject("entries"), emptyList(),
                preferences = { name, source -> restoredPrefs[name] = source.readText() })
            assertEquals("OPEN", java.io.File(files, "single_leg_v1/positions.json").readText())
            assertEquals("{\"capital\":250000}", restoredPrefs["market_radar"])
            assertEquals(2, vault.manifest(legacy, 543).getJSONObject("entries").length())
        } finally { temp.deleteRecursively() }
    }
    @Test fun activationStagesLiveStateAndKeepsArchivedEvidenceAvailable() {
        val temp = Files.createTempDirectory("sharded-live-only").toFile()
        try {
            val remote = Memory(); val vault = CloudVault(remote)
            val live = vault.store("OPEN".byteInputStream())
            val archived = vault.store("older evidence".byteInputStream())
            val archivePath = "files/${CloudArchive.DIRECTORY}/older.bin"
            val entries = JSONObject().put("files/single_leg_v1/positions.json", live).put(archivePath, archived)
            val candidate = vault.publishShardedManifest(entries, 543)
            val full = vault.manifest(candidate, 543)
            val legacy = vault.manifest(vault.publishManifest(entries, 543), 543)
            assertTrue("legacy restores retain their original archive behavior",
                vault.activationManifest(legacy).getJSONObject("entries").has(archivePath))
            val activation = vault.activationManifest(full)
            assertTrue(full.getJSONObject("entries").has(archivePath))
            assertFalse(activation.getJSONObject("entries").has(archivePath))
            val stage = java.io.File(temp, "stage")
            vault.stage(activation, stage)
            assertEquals("OPEN", java.io.File(stage, "files/single_leg_v1/positions.json").readText())
            assertFalse(java.io.File(stage, archivePath).exists())
            val restoredArchive = ByteArrayOutputStream()
            vault.restore(full.getJSONObject("entries").getJSONObject(archivePath), restoredArchive)
            assertEquals("older evidence", restoredArchive.toString("UTF-8"))
        } finally { temp.deleteRecursively() }
    }
    @Test fun freshDeviceRecoversPositionsHistorySettingsAndLargeResearchExactly() {
        val remote = Memory(); val vault = CloudVault(remote)
        val history = JSONArray().also { rows -> repeat(351) { rows.put(JSONObject().put("id", it).put("status", "CLOSED")) } }.toString().toByteArray()
        val research = ByteArray(CloudVault.CHUNK * 2 + 77) { (it * 71).toByte() }
        val originals = mapOf("files/single_leg_v1/positions.json" to "{\"OPEN\":1}".toByteArray(),
            "prefs/market_radar.json" to history, "files/research_m0/session.jsonl" to research,
            "prefs/cloud_web_cache_v1.json" to "{\"storage\":{\"theme\":\"dark\"}}".toByteArray())
        val entries = JSONObject()
        originals.forEach { (path, bytes) -> entries.put(path, vault.store(bytes.inputStream())) }
        val root = vault.publishManifest(entries, 543)
        val downloaded = CloudVault(remote).manifest(root, 543)
        val parent = Files.createTempDirectory("fresh-phone").toFile(); val stage = java.io.File(parent, "stage")
        try {
            CloudVault(remote).stage(downloaded, stage)
            originals.forEach { (path, bytes) -> assertArrayEquals(bytes, java.io.File(stage, path).readBytes()) }
            assertEquals(351, JSONArray(java.io.File(stage, "prefs/market_radar.json").readText()).length())
        } finally { parent.deleteRecursively() }
    }
    @Test fun interruptedUploadCannotProduceManifestAndRetryUsesImmutableBytes() {
        val remote = Memory(); val vault = CloudVault(remote)
        val first = vault.store("retained first checkpoint".byteInputStream())
        val root = vault.publishManifest(JSONObject().put("files/position.json", first), 543)
        remote.refuse = true
        assertThrows(IllegalStateException::class.java) { vault.store("new work".byteInputStream()) }
        val out = ByteArrayOutputStream()
        vault.restore(vault.manifest(root, 543).getJSONObject("entries").getJSONObject("files/position.json"), out)
        assertEquals("retained first checkpoint", out.toString("UTF-8"))
        remote.refuse = false
        val count = remote.objects.size
        vault.store("retained first checkpoint".byteInputStream())
        assertEquals(count, remote.objects.size)
    }
    @Test fun missingOrCorruptChunksNeverActivateARecovery() {
        val remote = Memory(); val vault = CloudVault(remote)
        val entry = vault.store(ByteArray(CloudVault.CHUNK + 15) { it.toByte() }.inputStream())
        val hash = entry.getJSONArray("chunks").getJSONObject(1).getString("hash")
        val original = remote.objects.remove(hash)!!
        assertThrows(IllegalStateException::class.java) { vault.restore(entry, ByteArrayOutputStream()) }
        remote.objects[hash] = original.copyOf().also { it[0] = 0 }
        assertThrows(IllegalArgumentException::class.java) { vault.restore(entry, ByteArrayOutputStream()) }
    }
    @Test fun downgradeAndTraversalAndExpansionBombsFailClosed() {
        val remote = Memory(); val vault = CloudVault(remote)
        val root = vault.publishManifest(JSONObject(), 544)
        assertThrows(IllegalArgumentException::class.java) { vault.manifest(root, 543) }
        val invalidEntries = JSONObject().put("files/../outside", JSONObject())
        assertThrows(IllegalArgumentException::class.java) { vault.publishManifest(invalidEntries, 543) }
        val fixture = JSONObject().put("format", 1).put("version_code", 543).put("entries", invalidEntries)
            .toString().toByteArray(Charsets.UTF_8)
        val unsafe = CloudVault.hash(fixture)
        remote.put(unsafe, fixture)
        assertThrows(IllegalArgumentException::class.java) { vault.manifest(unsafe, 543) }
        assertFalse(CloudVault.validPath("/absolute")); assertFalse(CloudVault.validPath("a\\b"))
        val entry = vault.store("123456".byteInputStream()); entry.getJSONArray("chunks").getJSONObject(0).put("size", 1)
        assertThrows(IllegalArgumentException::class.java) { vault.restore(entry, ByteArrayOutputStream()) }
    }
    @Test fun secretsAndDeviceLeasesNeverBecomePortableState() {
        val original = JSONObject().put("mr2_token", "broker secret").put("sb-auth-token", "auth secret")
            .put("mr2_context", "{\"auth_token\":\"nested secret\",\"spot\":63300}").put("mr2_theme", "dark")
        val clean = CloudDataPolicy.cleanStorage(original)
        assertFalse(clean.has("mr2_token")); assertFalse(clean.has("sb-auth-token"))
        assertFalse(clean.toString().contains("secret")); assertTrue(clean.toString().contains("63300"))
        assertFalse(CloudDataPolicy.portablePreference("pc2_ingest_device_key"))
        assertFalse(CloudDataPolicy.portablePreference("pc2_ingest_registered_confirmed"))
        assertFalse(CloudDataPolicy.clean(JSONObject().put("p_device_key", "private")).toString().contains("private"))
        assertFalse(CloudDataPolicy.portablePreference("lease_owner_pid"))
        assertFalse(CloudDataPolicy.portablePreference("g1_supabase_user_access_token"))
        assertFalse(CloudDataPolicy.portablePath("forensics/logbuffer.jsonl"))
        assertFalse("Market sources have one authoritative table upload route", CloudDataPolicy.portablePath("bnf_raw_capture_v1/123.json"))
        assertTrue(CloudDataPolicy.portablePath("single_leg_v1/positions.json"))
        assertTrue(CloudDataPolicy.portablePath("research_m0/session_20261126.jsonl"))
        assertTrue("History queues are recovery data, never credentials", CloudDataPolicy.portablePath("cloud_history_outbox_v1/payload.bin"))
        assertFalse(CloudDataPolicy.portablePath("cloud_session_v1/credentials.json"))
    }
    @Test fun trimKeepsAnUploadQueueUntilTheExactArchiveBytesAreInAVerifiedCheckpoint() {
        val root = Files.createTempDirectory("before-trim").toFile()
        try {
            CloudArchive.install(root)
            val file = java.io.File(root, "evaluation_local_cache/session.jsonl")
            file.parentFile.mkdirs(); file.writeText("old observations\n")
            assertTrue(CloudArchive.preserveBeforeDiscard(file))
            file.writeText("trimmed cache\n")
            val queue = java.io.File(root, CloudArchive.DIRECTORY)
            val archive = queue.listFiles()!!.first { it.name.endsWith(".bin") }
            assertEquals("old observations\n",archive.readText())
            CloudArchive.pruneAcknowledged(root, JSONObject())
            assertTrue(archive.exists())
            val entry = JSONObject().put("sha256",CloudVault.hash(archive.readBytes()))
            CloudArchive.pruneAcknowledged(root,JSONObject().put("files/${CloudArchive.DIRECTORY}/${archive.name}",entry))
            assertFalse(archive.exists())
            assertEquals("trimmed cache\n",file.readText())
        } finally { CloudArchive.install(null);root.deleteRecursively() }
    }
    @Test fun interruptedActivationRemainsGatedAndReappliesWithoutAnEntryOrExitSideEffect() {
        val root = Files.createTempDirectory("restore-transaction").toFile()
        try {
            val files = java.io.File(root,"files").apply { mkdirs() }
            val privateRoot = java.io.File(root,"private").apply { mkdirs() }
            val obsolete = java.io.File(files,"old-cache.json").apply { writeText("previous cache") }
            val remote = Memory(); val vault = CloudVault(remote)
            val entries = JSONObject().put("files/single_leg_v1/positions.json",vault.store("OPEN exact-contract position".byteInputStream()))
                .put("prefs/market_radar.json",vault.store("{\"capital\":1000000}".byteInputStream()))
            val manifest = vault.manifest(vault.publishManifest(entries,543),543)
            val stage = java.io.File(root,"stage");vault.stage(manifest,stage)
            val prefs = mutableMapOf<String,String>()
            val tx = CloudRestoreTransaction(files,privateRoot)
            assertThrows(IllegalStateException::class.java) {
                tx.activate(stage,entries,listOf(obsolete),{name,file->prefs[name]=file.readText()},
                    installed={error("SIMULATED_PROCESS_DEATH")})
            }
            assertTrue(java.io.File(privateRoot,"cloud_restore_pending").exists())
            tx.activate(stage,entries,listOf(obsolete),{name,file->prefs[name]=file.readText()})
            assertFalse(java.io.File(privateRoot,"cloud_restore_pending").exists())
            assertEquals("OPEN exact-contract position",java.io.File(files,"single_leg_v1/positions.json").readText())
            assertEquals("{\"capital\":1000000}",prefs["market_radar"])
            assertFalse(obsolete.exists())
            assertEquals("previous cache",java.io.File(privateRoot,"cloud_restore_replaced/old-cache.json").readText())
        } finally { root.deleteRecursively() }
    }

    @Test fun restoreRejectsPeakSpaceBeforeCreatingActivationMarker() {
        val root = Files.createTempDirectory("restore-space").toFile()
        try {
            val vault = CloudVault(Memory())
            val entry = vault.store(ByteArray(1024 * 1024).inputStream())
            val entries = JsonCheckpointEntries(JSONObject().put("files/paper.json", entry))
            val stage = java.io.File(root,"stage")
            assertThrows(IllegalArgumentException::class.java) {
                vault.stage(entries, stage, usableSpace = { 33L * 1024 * 1024 })
            }
            assertFalse(java.io.File(stage,"files/paper.json").exists())
            assertFalse(java.io.File(root,"cloud_restore_pending").exists())
        } finally { root.deleteRecursively() }
    }
    @Test fun verifiedStageCanResumeWithoutAnotherDownload() {
        val root = Files.createTempDirectory("restore-resume").toFile()
        try {
            val remote = Memory()
            val vault = CloudVault(remote)
            val entries = JsonCheckpointEntries(JSONObject().put("files/paper.json",vault.store("OPEN".byteInputStream())))
            val stage = java.io.File(root,"stage")
            vault.stage(entries, stage)
            remote.objects.clear()
            vault.stage(entries, stage)
            assertEquals("OPEN", java.io.File(stage,"files/paper.json").readText())
        } finally { root.deleteRecursively() }
    }

    @Test fun newerCorrectiveReaderPreservesFormatTwoPaperState() {
        val remote = Memory()
        val vault = CloudVault(remote)
        val entries = JSONObject().put("files/paper.json",vault.store("CURRENT".byteInputStream()))
        val hash = vault.publishShardedManifest(entries,560)
        val newer = CloudVault(remote).manifest(hash,561)
        val output = ByteArrayOutputStream()
        CloudVault(remote).restore(newer.getJSONObject("entries").getJSONObject("files/paper.json"),output)
        assertEquals("CURRENT",output.toString("UTF-8"))
        assertThrows(IllegalArgumentException::class.java) { CloudVaultB559(object: CloudVaultB559.Remote {
            override fun put(hash:String,bytes:ByteArray) = remote.put(hash,bytes)
            override fun get(hash:String) = remote.get(hash)
        }).manifest(hash,559) }
    }
}
