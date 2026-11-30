package com.marketradar.app

import android.app.Application
import java.io.File
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.annotation.Config

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [28], application = Application::class)
class BnfRetentionProofTest {
    @get:Rule val tmp=TemporaryFolder()
    private val now=1795999200000L
    private fun seed(id: String, dir: File, ack: File, size: Int=100): File {
        val body=File(dir,"$id.body.gz");body.writeBytes(ByteArray(size){42})
        return File(dir,"$id.json").apply {
            writeText(JSONObject().put("body_file",body.name).put("body_sha256","a".repeat(64))
                .put("http_status",200).put("url","marketradar://capture/coverage").toString())
            File(ack,id).writeText("verified")
        }
    }
    private fun id(i:Int)="${now-4*86400000L}_${java.util.UUID(0,i.toLong())}"
    @Test fun proofBatchUsesExactOwnerAndLocalGeneration() {
        val dir=tmp.newFolder();val ack=tmp.newFolder();val meta=seed(id(1),dir,ack)
        val proof=BnfSourceUploader.retentionProofs(dir,ack,"owner",now).single()
        assertEquals("owner",proof.getString("owner_id"));assertEquals(EvaluationStore.sha256Plain(meta),proof.getString("local_metadata_sha256"))
        BnfSourceUploader.verifyRetentionProof(meta,id(1),proof)
    }
    @Test fun mutationAfterBatchCannotAuthorizeDeletion() {
        val dir=tmp.newFolder();val ack=tmp.newFolder();val meta=seed(id(1),dir,ack)
        val proof=BnfSourceUploader.retentionProofs(dir,ack,"owner",now).single()
        File(dir,"${id(1)}.body.gz").appendText("new data")
        try {BnfSourceUploader.verifyRetentionProof(meta,id(1),proof);fail()} catch(_:IllegalArgumentException){}
        assertTrue(meta.exists())
    }
    @Test fun changedMetadataCannotUseOldProof() {
        val dir=tmp.newFolder();val ack=tmp.newFolder();val meta=seed(id(1),dir,ack)
        val proof=BnfSourceUploader.retentionProofs(dir,ack,"owner",now).single();meta.appendText(" ")
        try {BnfSourceUploader.verifyRetentionProof(meta,id(1),proof);fail()} catch(_:IllegalArgumentException){}
    }
    @Test fun batchHasBoundedRows() {
        val dir=tmp.newFolder();val ack=tmp.newFolder();for(i in 1..100)seed(id(i),dir,ack)
        assertEquals(40,BnfSourceUploader.retentionProofs(dir,ack,"owner",now).size)
    }
    @Test fun oneLargeExistingPayloadDoesNotStarveTheQueue() {
        val dir=tmp.newFolder();val ack=tmp.newFolder();seed(id(1),dir,ack,3*1024*1024)
        assertEquals(1,BnfSourceUploader.retentionProofs(dir,ack,"owner",now).size)
    }
}
