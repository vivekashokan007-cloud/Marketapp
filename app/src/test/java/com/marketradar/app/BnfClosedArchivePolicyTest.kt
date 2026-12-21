package com.marketradar.app

import org.junit.Assert.assertTrue
import org.junit.Test
import org.json.JSONObject

class BnfClosedArchivePolicyTest {
    @Test fun closedPlansAndTheirContentReferencesRemainInRecoveryInventory() {
        val path = "bnf_decision_v1/closed/" + "a".repeat(64) + ".json"
        assertTrue(CloudDataPolicy.portablePath(path))
        val raw = JSONObject().put("closed_archive_version", 1)
            .put("archive_ref", JSONObject().put("sha256", "a".repeat(64)).put("bytes", 123))
        val clean = CloudDataPolicy.clean(raw) as JSONObject
        assertTrue(clean.getJSONObject("archive_ref").getString("sha256") == "a".repeat(64))
    }
}
