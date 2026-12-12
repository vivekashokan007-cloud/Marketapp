# Batch 1 cloud recovery and rollback

The review branch can read both checkpoint formats. Normal backup and restore use a disposable, owner-scoped SQLite index. Format 1 reads one object within the legacy size limit. Format 2 verifies the root, reads one shard at a time, and rejects duplicate paths before using the index. The writer keeps the verified and draft tables separate until cloud head readback succeeds. Checkpoint objects, shard counts, archive routing and server revision checks still apply. If the device runs out of space while building the index, recovery leaves the confirmed head intact.

## Legacy rollback and large checkpoints

b559 reads format 1 only when version_code is at most 559. Ordinary b560 format 1 saves are also incompatible. A lossless format 1 rollback object can be prepared from the **current** checkpoint when every current entry fits within 8 MiB. The writer refuses an oversized object without uploading it. A head change would still require the owner's current device lease, an exact expected revision and an app-compatible file schema. An older checkpoint omits any data first saved after it.

For a larger checkpoint, preserve the current head and use a format 2-capable recovery build. If a behavior change must be rolled back, prepare a higher-version corrective build that preserves the recovery reader, file and preference schemas while reverting the affected behavior. Rehearse the correction on a separate installation against the current head before any rollout. The existing phone remains intact. This is a separate build and installation decision.

An operator can independently export the complete confirmed checkpoint before changing either device. The exporter supports a private --object-cache directory for resumable verified downloads. An optional MARKET_RADAR_RECOVERY_REFRESH_TOKEN renews the authenticated session. Supply credentials through environment variables, never command arguments or logs. No checkpoint write is performed. A refresh token is an authentication credential and remains private. The exporter uses the owner's normal read access and checks whether a newer head exists before presenting its pinned revision. It verifies all content-addressed objects, every file digest and the complete manifest. The private tar includes Paper positions and preferences, retained archives, and the verified root and shard metadata. Use a destination with room for the archive, temporary index and the largest individual file.

```sh
# Supply MARKET_RADAR_RECOVERY_API_KEY and MARKET_RADAR_RECOVERY_ACCESS_TOKEN
# through the shell's approved secret mechanism. Use the signed-in owner's
# access token and the project's public API key.
python3 tools/cloud_recovery/export_checkpoint.py \
  --supabase https://PROJECT_REF.supabase.co \
  --output /private/path/market-radar-recovery.tar
```

With a local copy of immutable objects named by hash, pass the confirmed hash and revision from the checkpoint record.

```sh
python3 tools/cloud_recovery/export_checkpoint.py \
  --objects /private/path/checkpoint-objects \
  --manifest CONFIRMED_SHA256 --revision CONFIRMED_REVISION \
  --output /private/path/market-radar-recovery.tar
```

The tar is independent recovery evidence. The app's supported activation path remains its verified cloud restore. Keep the tar private and use an isolated device for restore testing.

## Phone verification

Verify the installed phone's checkpoint hash and revision, and check for pending local writes. On the isolated installation, verify currently open Paper positions and history, settings, morning and evening inputs, PWA state, the BNF graph, models and session evidence. Retrieve a retained archived session after a newer checkpoint. On the original phone, measure foreground sync, background/restart behavior and lease continuity while Paper, Logs, Sandbox and the Hostinger connection remain accessible.

## Interactive owner sign-in

When no access token is available, use --login with the public project API key in MARKET_RADAR_RECOVERY_API_KEY. The exporter prompts for the account email and uses a hidden password prompt. Passwords never belong in command arguments, log files or the archive. This signs in through the same password grant used by the app and renews authorization during the export. The checkpoint data endpoints remain read-only.

```sh
python3 tools/cloud_recovery/export_checkpoint.py \
  --supabase https://PROJECT_REF.supabase.co --login \
  --object-cache /private/path/recovery-objects \
  --output /private/path/market-radar-recovery.tar
```

For a restarted process, sign in again to resume from the verified object cache. Do not reuse a stale rotated refresh token. Check the completed tar and its pinned revision before using it as recovery evidence.
