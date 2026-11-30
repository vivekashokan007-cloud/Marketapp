# Bounded phone history — b546 candidate

30 November 2026 IST. Implementation by Codex; continue the existing review source, no delegation.

## Measured starting point

Installed b545 native 79beb4a / PWA ada218c. Overnight on 29–30 November, 317 eligible evaluation files were compressed with zero reported errors; the queue was empty at 05:36 IST and the cloud checkpoint verified at 05:39. Android Storage at 06:00 shows data 3.06 GB / total 3.20 GB, versus data 15.58 GB / total 15.68 GB previously. This establishes accumulated compression, not prevention of future accumulation or a battery-life claim.

## One persistence path

Use the existing authenticated CloudVault chunks, private bucket, owner-scoped conditional checkpoint head and existing `mr_market_source_captures` table. No new table, bucket, cloud service, auth flow or parallel history store. No production database writes/migrations in this patch.

A small fsynced, owner-bound and checksum-verified device-private index records which exact checkpoint entries are remote-only. Those paths remain virtual entries in every subsequent recovery inventory and checkpoint. A full later backup must not drop their references just because local bytes were reclaimed. Ordinary current-session files without index references take the fast local path, without waiting for the cloud inventory guard.

## Targets, eligibility and failure behavior

| Store | Target | Eligibility |
| --- | --- | --- |
| day_evaluation + evaluation_metrics_ledger (combined) | 256 MiB | Confirmed compressed snapshot/chain/outcome files, original teacher reports and metrics mirrors, date at least 7 days old, unchanged at least 48 hours, no active session or read/write pins |
| evaluation_local_cache | 128 MiB | Confirmed full brain-snapshot JSONL files, date at least 3 days old, unchanged at least 48 hours, no active session/pins |
| bnf_raw_capture_v1 | 64 MiB | At least 2 days old, local acknowledgment present AND fresh authenticated readback of actual payload from the existing table |

These are reclaim targets, not a promise that total Android app data is at most 448 MiB. Protected recent/active files, other app stores, files above the per-file verification limit, unacknowledged uploads and failed verification remain local. Diagnostics explicitly report `PENDING_OR_PROTECTED` rather than deleting required evidence to satisfy a number. Sustained offline operation can exceed the targets; preserving pending data takes priority.

History trim: at most 16 files / 128 MiB and a checked 20-second work budget per pass. The 128 MiB single-file limit protects phone resources; larger files remain local. Existing night compression is retained unchanged. Eviction runs only during 21:00–before07:00 IST, while charging, battery at least20%, outside market hours, without a pending restore or thermal restriction. Network operations may take longer than the work budget; the window and safety conditions are checked again before local deletion. Raw cleanup runs after new uploads drain, at most40 files / 16 MiB per pass and no more often than every minute, with one batched readback (at most40 rows / 2 MiB packed local bytes, or one existing payload up to4 MiB / 10 MiB HTTP response).

For history, match local SHA-256/size to the confirmed head, restore/check every remote chunk and the final file into a digest-only sink, then acquire an idle-date lock, recheck local bytes and safety conditions, fsync the remote reference, and only then remove local bytes. Concurrent-reader acquisition and source changes are protected. A crash before deletion leaves a redundant copy; a crash after deletion leaves the durable reference. Failed verification retains local data.

For raw captures, do not trust legacy local `verified` files alone. Verify authenticated owner, actual stored gzip payload bytes, hash/size metadata, HTTP status and source URL. Persist a per-file proof receipt before removing body/metadata; interrupted deletion can resume. Pending files never enter cleanup. The existing upload representation is unchanged; comparison handles PostgreSQL hex data across JSON escaping layers. A direct hex encoder replaces per-byte String.format calls while preserving the existing upload representation byte-for-byte.

## Reading history and updates

Historical native reads and all evaluation writer entry points pin the date and retrieve missing indexed bytes through the same owner-authenticated vault. Download to a temporary file, verify chunks/size/hash, fsync and atomically activate before the consumer's existence gates. For evaluation writers the existing gzip-to-plain path then applies. Cached snapshot consumers and writers use date pins too. Offline/sign-in/corrupt-history failures are explicit `EVAL_STORAGE_HISTORY_*` errors, never invented empty history. C3's strict reader continues to return its explicit read-failure result.

The old 45-day age-only deletion of full snapshot JSONL is replaced by the verified cold-history lifecycle. Original teacher reports remain plain JSON when resident, can be retrieved verbatim after verified eviction, and do not cause false FAILED_RESEARCH merely because they are remote-only. The measured 225 MB of evaluation metrics mirrors shares the evaluation budget; its writer is pinned, and its existing native consumers read the authoritative Supabase metrics path. Summary/other auxiliary cache retention remains unchanged. Buffered reverse-tail reads replace one seek per byte and preserve UTF-8 across block boundaries.

A new device can still use the existing full verified checkpoint restore; on-demand retrieval is for evicted history on this installed phone. The device-private index is intentionally not another cloud truth. Do not claim a fresh-device lazy restore was implemented.

After any eviction, a downgrade to code that does not understand this index is unsafe for historical reads. Preserve b546 or use a forward correction; an older build requires materializing and verifying all indexed history first. No automatic downgrade is introduced. Existing Paper positions/settings/history, manual Paper access, capture endpoints and trading decisions are unchanged. Real stays disabled.

## Validation and phone acceptance

Run the new ColdHistoryStore, RawCaptureRetention, ByteaHex and RecentLines tests, existing R6/R7 transaction/night suites, real CloudRecovery integration tests, full Android debug/candidate unit suites, Python gzip readers and candidate packaging/PWA identity checks. Record actual counts in the completion report; do not infer full-suite success from the standalone core tests.

Phone acceptance: version/bundle pin, storage + pending baseline, historical read and historical evaluation after eviction, restart/readback, safe offline historical-read error, current-session polling without a recovery wait, new capture table acknowledgment, no dropped pending uploads, stable background use, and measured battery/growth across a real session. A signed candidate requires owner authorization and the existing candidate-apk gate. Nothing merges main, publishes Pages or creates a release automatically.
