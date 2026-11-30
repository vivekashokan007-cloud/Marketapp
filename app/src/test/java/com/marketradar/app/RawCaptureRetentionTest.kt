package com.marketradar.app

import java.io.File
import java.io.IOException
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class RawCaptureRetentionTest {
    @get:Rule val tmp=TemporaryFolder()
    private lateinit var root:File
    private lateinit var ack:File
    private lateinit var receipts:File
    private val now=1795999200000L
    private val id="${now-4*86400000L}_00000000-0000-0000-0000-000000000001"
    private fun meta()=File(root,"$id.json")
    private fun body()=File(root,"$id.body.gz")
    private fun seed(acknowledged:Boolean=true) {
        body().writeText("original compressed bytes")
        meta().writeText(JSONObject().put("body_file",body().name).toString())
        if(acknowledged) File(ack,id).writeText("verified")
    }
    private fun trim(allowed:()->Boolean={true},verify:(File,String)->Unit={_,_->}) =
        RawCaptureRetention.trim(root,ack,receipts,"owner-a",{now},allowed,verify,cap=0)
    @Before fun setup(){ root=tmp.newFolder("raw");ack=tmp.newFolder("acks");receipts=tmp.newFolder("receipts") }
    @Test fun verifiedOldPayloadCanBeEvicted(){seed();var calls=0;val r=trim(verify={_,_->calls++});assertEquals(1,calls);assertEquals(1,r.files);assertFalse(meta().exists());assertFalse(body().exists());assertFalse(File(ack,id).exists());assertEquals(0,r.remaining)}
    @Test fun pendingNeverDeleted(){seed(false);val r=trim(verify={_,_->fail()});assertEquals(0,r.files);assertTrue(body().exists());assertTrue(meta().exists())}
    @Test fun failedReadbackRetainsEverything(){seed();val r=trim(verify={_,_->throw IOException("offline")});assertEquals(1,r.errors);assertTrue(body().exists());assertTrue(meta().exists());assertEquals(0,receipts.listFiles()!!.size)}
    @Test fun cutoffPreventsDeletion(){seed();var allowed=true;val r=trim(allowed={allowed},verify={_,_->allowed=false});assertEquals(0,r.files);assertTrue(body().exists());assertTrue(meta().exists())}
    @Test fun changedDuringReadbackRetained(){seed();val r=trim(verify={_,_->body().appendText("changed")});assertEquals(1,r.errors);assertTrue(meta().exists());assertTrue(body().exists())}
    @Test fun recentCapturedDataProtected(){seed();val young="${now-86400000L}_00000000-0000-0000-0000-000000000001";meta().renameTo(File(root,"$young.json"));File(ack,id).renameTo(File(ack,young));assertEquals(0,trim(verify={_,_->fail()}).files);assertTrue(body().exists())}
    @Test fun unsafeBodyPathRefused(){seed();meta().writeText(JSONObject().put("body_file","../outside").toString());assertEquals(1,trim(verify={_,_->fail()}).errors);assertTrue(meta().exists())}
    @Test fun receiptResumesAfterBodyDeleted(){seed();File(receipts,"$id.json").writeText(JSONObject().put("owner","owner-a").put("metadata_sha256",EvaluationStore.sha256Plain(meta())).put("body_sha256",EvaluationStore.sha256Plain(body())).toString());body().delete();assertEquals(1,trim(verify={_,_->fail("must use durable proof")}).files);assertFalse(meta().exists())}
    @Test fun wrongOwnerReceiptRetains(){seed();File(receipts,"$id.json").writeText(JSONObject().put("owner","owner-b").put("metadata_sha256",EvaluationStore.sha256Plain(meta())).put("body_sha256",EvaluationStore.sha256Plain(body())).toString());assertEquals(1,trim().errors);assertTrue(body().exists())}
    @Test fun budgetAlreadySatisfiedDoesNoRemoteWork(){seed();val r=RawCaptureRetention.trim(root,ack,receipts,"owner-a",{now},{true},{_,_->fail()},cap=1024);assertEquals(0,r.files);assertTrue(body().exists())}
    @Test fun oldBacklogDrainsInBoundedBatchesRatherThanEightFilesPerTwentyMinutes() {
        for (i in 1..100) {
            val key="${now-4*86400000L}_${java.util.UUID(0,i.toLong())}"
            File(root,"$key.json").writeText(JSONObject().put("body_file",JSONObject.NULL).toString())
            File(ack,key).writeText("verified")
        }
        assertEquals(40,trim().files);assertEquals(40,trim().files);assertEquals(20,trim().files)
        assertEquals(0,root.listFiles()!!.size)
    }
    @Test fun oneBadOldCaptureDoesNotBlockOtherVerifiedCaptures() {
        seed()
        val second="${now-4*86400000L}_${java.util.UUID(0,2)}"
        File(root,"$second.json").writeText(JSONObject().put("body_file",JSONObject.NULL).toString());File(ack,second).writeText("verified")
        val r=trim(verify={_,key->if(key==id)throw IOException("mismatch")})
        assertEquals(1,r.errors);assertEquals(1,r.files);assertTrue(meta().exists());assertFalse(File(root,"$second.json").exists())
    }
}
