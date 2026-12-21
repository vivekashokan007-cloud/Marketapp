# Batch 1 audit corrections

The review keeps the format 2 reader, disk index, Paper rules and retained archives.

A checkpoint can be adopted after a lost response only when its hash matches the durable pending or promoted baseline for this owner and device, and its revision is the expected next revision. The server's device_id identifies the lease holder and cannot establish checkpoint authorship. A deferred restore followed by another claim must still restore or reconcile the newer state.

A cached worker can resume monitoring from an exact verified local checkpoint after fresh ownership and revision checks. That path requires durable web-entry verification and cannot run with a restore marker. It performs no manifest hydration. Active hydration can reuse hash-verified, owner-scoped immutable JSON objects. Cache space is bounded and upload readback still uses fresh remote bytes.

Required commit bookkeeping precedes optional prune and audit work. Restores and proven lost responses save the checkpoint hash, verification time and live/archive totals. Actual pending writes remain distinct from a deferred recheck. Unresolved error states remain visible. The PWA requires zero pending files and no error before displaying verification.

Restore preflight reserves staging plus activation copies and 32 MiB headroom. The stage is tied to its manifest hash. A retry verifies and reuses staged files. A partially activated restore stays gated while its files are incomplete. A durable activation plan lets an active recovery pass verify every staged file and finish locally when signed out or when the signed-in device cannot reach the head. When the head is reachable, the device checks it and claims the lease before activation. Already installed matching files are reused. Manual Paper can then open while automatic monitoring still requires a fresh lease. A damaged stage remains gated. An actual process-death and recovery rehearsal is still required before primary-phone rollout.

Archive lookup validates all routes, including unrelated shards, before returning evidence. Verified JSON cache reduces repeat network transfers. Empty verified results have their own label. Lookups have a bounded queue and close their transports. Backup shard presence checks use three workers and preserve deterministic root ordering. Authentication and server failures still stop unsafe publication. Unsupported HEAD falls back to create-only upload and fresh readback.

SQLite exceptions close and discard the temporary workspace. The two-table design stays in place for confirmed/draft separation. Retained evidence is preserved.

The exporter retries dropped connections and temporary HTTP failures. --object-cache keeps verified objects in private owner directories across restarts. Optional MARKET_RADAR_RECOVERY_REFRESH_TOKEN renews owner authorization without checkpoint writes. Rotated credentials stay in process memory. A newer cloud head does not invalidate a verified export of the starting revision, which remains explicitly identified in checkpoint/verified.json. Unsupported hard links use exclusive file creation and synced copying. An existing destination is never replaced.

## Rollout boundary

Both format and writer version constrain b559. Even format 1 with version_code 560 is unreadable by b559. A newer corrective build must retain format 2 and the compatible file/preference schemas. The tar is independently verified evidence and has no in-app importer. Format migration is logged after confirmed commit. Do not clear or uninstall the primary phone, rewind its cloud head or claim its lease from a test installation. For physical restore and corrective-reader rehearsals, use a separate test owner in an isolated environment or a test owner seeded with synthetic checkpoints. Check that the test app shows the test owner's identity before allowing a lease claim or write. A signed-in secondary install under the primary owner shares the primary lease and can publish a new head on its first UI save. Use a read-only verified export to check the primary owner's objects. That export does not test Android activation. Building the APK remains a separate owner decision.

The native pin must name the reviewed PWA commit and bytes. This change updates both candidate pairing tests to the final PWA correction. Test results and outstanding device checks belong in the final verification record.

## Second audit corrections

The restore pass compares the portable inventory again after staging. Activation excludes state writers from the last comparison through durable checkpoint metadata publication. A Paper entry or close that arrives during staging is preserved and the divergent copies are reported. Manual writes remain available during ordinary offline use. The previous screen bridge cannot write its old web state after activation. The activity reloads from restored native state.

An interrupted stage records full checkpoint totals. When online, a newer remote head is restored before exposing Paper state. When offline, an intact owner-bound stage can complete locally and leaves automatic monitoring paused. Verify the staged files and check available space before opening the temporary SQLite index. Older plans with live rows only report archive totals as unknown until online verification.

Detected changes remain pending across a background abort. A deferred clean recheck requires a foreground inventory walk before the verified status can return. The verified archive index can answer a same-owner, same-head lookup using only the requested session rows. Cold scans use bounded parallel shard downloads and still validate all routes.

The exporter handles absent or expired authorization at start, independent transient retry budgets across token renewal, filesystems that refuse hard links with EINVAL, and loss of connectivity during the final head recheck. The export proof records the pinned revision and whether a later head was observed. A known change of owner still stops the export.

Three concurrent upload workers limit concurrent compression and buffering. The earlier JVM allocation warning did not establish the cause of the test failure or the impact on Android.
