package com.marketradar.app

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import java.io.File
import java.nio.file.Files

/** Codex R1 finding R4: confirmed framework noise is not portable, each exclusion is named
 *  individually, every preference file the app itself opens stays portable, and a checkpoint
 *  written by an older build that still lists the excluded files restores cleanly. */
class CloudDataPolicyFrameworkTest {
    @Test fun confirmedFrameworkNoiseIsNotPortable() {
        assertFalse(CloudDataPolicy.portablePath("profileInstalled"))
        assertFalse(CloudDataPolicy.portablePreferenceFile("AwOriginVisitLoggerPrefs"))
        assertFalse(CloudDataPolicy.portablePreferenceFile("WebViewChromiumPrefs"))
        assertFalse(CloudDataPolicy.portablePreferenceFile("chaquopy"))
        // Exact names only: an app file that merely shares a prefix stays portable.
        assertTrue(CloudDataPolicy.portablePath("profileInstalled_notes/a.json"))
        assertTrue(CloudDataPolicy.portablePath("status/profileInstalled"))
        assertTrue(CloudDataPolicy.portablePreferenceFile("AwOriginVisitLoggerPrefsBackup"))
    }

    /** Every name passed to getSharedPreferences / declared as a PREFS constant in app source. */
    private fun appPreferenceNames(): Set<String> {
        val root = listOf(File("src/main/java"), File("app/src/main/java")).first { it.isDirectory }
        val open = Regex("""getSharedPreferences\("([^"]+)"""")
        val const = Regex("""const val PREFS(?:_NAME)?\s*=\s*"([^"]+)"""")
        return root.walkTopDown().filter { it.isFile && it.name.endsWith(".kt") }.flatMap { f ->
            val t = f.readText(); (open.findAll(t) + const.findAll(t)).map { it.groupValues[1] }
        }.toSet()
    }

    @Test fun everyAppOwnedPreferenceFileStaysPortableUnlessDeliberatelyLocal() {
        // Device-local by design (credentials/leases/telemetry/scheduling), each pre-existing or documented.
        val deliberatelyLocal = setOf("cloud_vault_v1", "lifecycle_diagnostics", "bnf_source_upload_status",
            "cold_history_status", DaytimeMaintenance.PREFS)
        val names = appPreferenceNames()
        assertTrue("source scan found the app's preference files: $names", "market_radar" in names && names.size >= 5)
        for (n in names) {
            if (n in deliberatelyLocal) assertFalse(n, CloudDataPolicy.portablePreferenceFile(n))
            else assertTrue("app preference file '$n' must stay portable", CloudDataPolicy.portablePreferenceFile(n))
        }
        assertTrue("no framework exclusion collides with an app name",
            CloudDataPolicy.FRAMEWORK_PREFS.none { it in names })
    }

    private class Memory : CloudVault.Remote {
        val objects = HashMap<String, ByteArray>()
        override fun put(hash: String, bytes: ByteArray) { objects.putIfAbsent(hash, bytes) }
        override fun get(hash: String) = objects.getValue(hash)
    }

    @Test fun anOlderCheckpointListingFrameworkFilesRestoresWithoutThem() {
        val root = Files.createTempDirectory("old-manifest").toFile()
        try {
            val files = File(root, "files").apply { mkdirs() }
            val privateRoot = File(root, "private").apply { mkdirs() }
            val vault = CloudVault(Memory())
            // What a b546/b547 checkpoint could contain.
            val entries = JSONObject()
                .put("files/single_leg_v1/positions.json", vault.store("OPEN paper position".byteInputStream()))
                .put("files/profileInstalled", vault.store(ByteArray(24) { 1 }.inputStream()))
                .put("prefs/market_radar.json", vault.store("{\"capital\":1000000}".byteInputStream()))
                .put("prefs/AwOriginVisitLoggerPrefs.json", vault.store("{\"x\":1}".byteInputStream()))
            val manifest = vault.manifest(vault.publishManifest(entries, 547), 547)
            val stage = File(root, "stage"); vault.stage(manifest, stage)
            val prefs = mutableMapOf<String, String>()
            CloudRestoreTransaction(files, privateRoot).activate(stage, entries, emptyList(),
                { name, file -> if (CloudDataPolicy.portablePreferenceFile(name)) prefs[name] = file.readText() })
            assertEquals("OPEN paper position", File(files, "single_leg_v1/positions.json").readText())
            assertFalse("left for ProfileInstaller to recreate", File(files, "profileInstalled").exists())
            assertEquals(setOf("market_radar"), prefs.keys)
            assertFalse(File(privateRoot, "cloud_restore_pending").exists())
        } finally { root.deleteRecursively() }
    }
}
