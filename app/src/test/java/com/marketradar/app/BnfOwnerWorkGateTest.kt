package com.marketradar.app

import org.junit.Assert.*
import org.junit.Test
import java.io.File
import java.nio.file.Files
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

class BnfOwnerWorkGateTest {
    @Test fun sameOwnerVerificationAndProtectionCanShareReadLaneButSwitchCannot() {
        val root = Files.createTempDirectory("owner-gate").toFile()
        val a = "11111111-1111-4111-8111-111111111111"
        val b = "22222222-2222-4222-8222-222222222222"
        File(root, "bnf_owner_binding.json").writeText("""{"owner_id":"$a"}""")
        val started = CountDownLatch(1)
        val finish = CountDownLatch(1)
        val thread = Thread {
            BnfOwnerWorkGate.run(root, false) { started.countDown(); finish.await(5,TimeUnit.SECONDS) }
        }.apply { start() }
        try {
            assertTrue(started.await(5,TimeUnit.SECONDS))
            assertEquals("same", BnfOwnerWorkGate.bind(root,a) { "same" })
            var switched = false
            assertTrue(runCatching { BnfOwnerWorkGate.bind(root,b) { switched = true } }.isFailure)
            assertFalse(switched)
            File(root, "bnf_paper_card_v1.json").writeText("A card")
            assertEquals("A card",BnfOwnerWorkGate.card(root,a,"bnf_paper_card_v1.json"))
            assertEquals("null",BnfOwnerWorkGate.card(root,b,"bnf_paper_card_v1.json"))
            File(root, "bnf_owner_switch_v1.json").writeText("{}")
            assertEquals("null",BnfOwnerWorkGate.card(root,a,"bnf_paper_card_v1.json"))
        } finally { finish.countDown(); thread.join(); root.deleteRecursively() }
    }
}
