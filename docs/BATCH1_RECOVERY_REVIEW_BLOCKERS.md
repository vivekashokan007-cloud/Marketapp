# Batch 1 recovery: review blockers

Status: review only. Do not merge, publish an APK, activate format 2 on a phone,
or treat a checkpoint as verified solely because the local tests pass.

## Bounded manifest hydration

Format 2 shards the stored index, but `CloudVault.manifest` still hydrates the
entire index as a `JSONObject`. It refuses more than 100,000 entries or 32 MiB
of aggregate shard bytes. These bounds protect the process; they do not solve
the long-term growth problem. A synthetic 22,415-entry JVM test passing with a
256 MiB heap does not establish sufficient phone headroom or future capacity.

Replace full hydration with a bounded-memory, authenticated index that supports
point lookup, iteration, change detection and retention without reconstructing
all entries in RAM. Convert every consumer before removing the safeguards,
including restore activation, archive retention and retrieval, pruning, baseline
comparison, and diagnostics. Preserve immutable object verification, owner
isolation, duplicate and path validation, and compare-and-swap publication.

Exercise growth beyond the current byte and entry limits; restart and interruption
at each migration/publication stage; archive retrieval after later writes; missing,
duplicated and corrupt shards; memory, disk and network bounds; and a populated
fresh-device restore. Never publish a partial index or discard an earlier head
when a capacity check or verification fails.

## Compatibility and rollback

The actual b559 reader rejects format 2. The current format 1 rollback candidate
contains current entries only if the complete index fits its 8 MiB limit; otherwise
it fails closed. A successful test for a small index is not a general downgrade
plan. Define and test an operator-executable recovery route for larger indexes,
including open Paper positions, preferences, and archived session evidence. Verify
file and preference schema compatibility separately from index compatibility.
Never switch the head to an older snapshot and silently lose newer data.

## Phone and operational proof

The user's last observed phone state was pending upload. Synthetic tests cannot
establish that its current revision has reached the cloud. Verify on-device
checkpoint identity and no pending changes, test lease behavior with market-open
and position monitoring, then perform a separate real fresh-install recovery and
archive export. Do not clear application data or uninstall the existing app to
obtain this proof. Keep manual Paper available, and preserve the BNF graph,
morning/evening inputs, Logs exports, Sandbox, and Hostinger connection.
