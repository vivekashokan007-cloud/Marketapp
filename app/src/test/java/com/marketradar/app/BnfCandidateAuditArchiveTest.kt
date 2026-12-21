package com.marketradar.app

import java.io.File
import java.io.ByteArrayOutputStream
import java.nio.file.Files
import java.util.zip.GZIPOutputStream
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class BnfCandidateAuditArchiveTest {
    private val owner = "11111111-2222-3333-4444-555555555555"
    private val other = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    private fun create(root: File, id: String?, ms: Long, schema: String = "mr.candidate_audit.review.v2"): File {
        val content = JSONObject().put("schema",schema)
            .put("authority","NONE_RESEARCH_ONLY").put("owner_id",id ?: JSONObject.NULL)
            .put("cutoff_ms",ms).toString().toByteArray()
        val out = ByteArrayOutputStream()
        GZIPOutputStream(out).use { it.write(content) }
        val bytes = out.toByteArray()
        val dir = File(root,BnfCandidateAuditArchive.DIRECTORY).apply { mkdirs() }
        return File(dir,"${ms}_${CloudVault.hash(bytes)}.json.gz").apply { writeBytes(bytes) }
    }

    @Test fun onlyOwnerBoundExactManifestProofCanReleaseAndRetrieve() {
        val root = Files.createTempDirectory("bnf-review-audit").toFile()
        try {
            val owned=create(root,owner,123)
            val foreign=create(root,other,124)
            val unbound=create(root,null,125)
            assertFalse(CloudDataPolicy.portablePath("${BnfCandidateAuditArchive.DIRECTORY}/${owned.name}"))
            val objects=mutableMapOf<String,ByteArray>()
            val remote=object: CloudVault.Remote {
                override fun put(hash:String,bytes:ByteArray) { objects.putIfAbsent(hash,bytes.copyOf()) }
                override fun get(hash:String)=objects.getValue(hash).copyOf()
            }
            val vault=CloudVault(remote)
            CloudArchive.install(root,File(root,"ack"))
            val staged=BnfCandidateAuditArchive.maintain(root,owner,JsonCheckpointEntries(JSONObject()),{true})
            assertEquals(1,staged.staged)
            assertTrue(owned.isFile)
            assertTrue(foreign.isFile)
            assertTrue(unbound.isFile)
            val hash=CloudVault.hash(owned.readBytes())
            val path=BnfCandidateAuditArchive.archivePath(owned.name,hash)
            val stagedFile=File(root,path.removePrefix("files/"))
            assertArrayEquals(owned.readBytes(),stagedFile.readBytes())
            val entry=vault.store(stagedFile.inputStream())
            val manifest=JSONObject().put(path,entry)
            val badProof=JSONObject().put(path,JSONObject(entry.toString()).put("size",1))
            assertEquals(0,BnfCandidateAuditArchive.maintain(root,owner,JsonCheckpointEntries(badProof),{true}).released)
            assertTrue(owned.isFile)
            assertEquals(0,BnfCandidateAuditArchive.maintain(root,owner,JsonCheckpointEntries(manifest),{false}).released)
            assertTrue(owned.isFile)
            val original=owned.readBytes()
            val verify = { e: JSONObject, name: String ->
                assertArrayEquals(original,BnfCandidateAuditArchive.restoreExact(vault,e,name,owner).packed)
                true
            }
            // Manifest alone is not sufficient, and unavailable bytes cannot authorize release.
            assertEquals(0,BnfCandidateAuditArchive.maintain(root,owner,JsonCheckpointEntries(manifest),{true}).released)
            val chunk=entry.getJSONArray("chunks").getJSONObject(0).getString("hash")
            val actual=objects.remove(chunk)!!
            assertEquals(0,BnfCandidateAuditArchive.maintain(root,owner,JsonCheckpointEntries(manifest),{true},verifyArchived=verify).released)
            assertArrayEquals(original,owned.readBytes())
            objects[chunk]=actual
            val released=BnfCandidateAuditArchive.maintain(root,owner,JsonCheckpointEntries(manifest),{true},verifyArchived=verify)
            assertEquals(1,released.released)
            assertFalse(owned.exists())
            assertTrue(foreign.exists())
            assertTrue(unbound.exists())
            val restored=BnfCandidateAuditArchive.restoreExact(vault,entry,owned.name,owner)
            assertArrayEquals(original,restored.packed)
            val doc=restored.document
            assertEquals(123L,doc.getLong("cutoff_ms"))
            assertEquals(owner,doc.getString("owner_id"))
            assertTrue(runCatching { BnfCandidateAuditArchive.readExact(vault,entry,owned.name,other) }.isFailure)
        } finally { CloudArchive.install(null); root.deleteRecursively() }
    }

    @Test fun ownerChangeAndCorruptSidecarNeverStageOrRelease() {
        val root=Files.createTempDirectory("bnf-review-audit-corrupt").toFile()
        try {
            val a=create(root,owner,132)
            var checks=0; var stages=0
            BnfCandidateAuditArchive.maintain(root,owner,JsonCheckpointEntries(JSONObject()),
                ownerStillVerified={ ++checks==1 },stage={ stages++; true })
            assertEquals(0,stages)
            assertTrue(a.isFile)
            a.appendText("corrupt")
            val result=BnfCandidateAuditArchive.maintain(root,owner,JsonCheckpointEntries(JSONObject()),
                ownerStillVerified={true},stage={ stages++; true })
            assertEquals(0,result.staged)
            assertEquals(0,result.released)
            assertEquals(0,stages)
            assertTrue(a.isFile)
        } finally { root.deleteRecursively() }
    }

    @Test fun synchronizedShadowEvidenceUsesSamePrivateOwnerArchive() {
        val root=Files.createTempDirectory("bnf-shadow-archive").toFile()
        try {
            val a=create(root,owner,142,"mr.bnf.synchronized_shadow.review.v2")
            val foreign=create(root,other,143,"mr.bnf.synchronized_shadow.review.v2")
            val invalid=create(root,owner,144,"arbitrary.schema")
            val staged=mutableListOf<File>()
            val result=BnfCandidateAuditArchive.maintain(root,owner,JsonCheckpointEntries(JSONObject()),
                ownerStillVerified={true},stage={staged.add(it);true})
            assertEquals(1,result.staged)
            assertEquals(listOf(a),staged)
            assertTrue(foreign.isFile); assertTrue(invalid.isFile)
            assertFalse(CloudDataPolicy.portablePreference(BnfSynchronizedShadowCollector.OPT_IN_OWNER))
        } finally { root.deleteRecursively() }
    }
}
