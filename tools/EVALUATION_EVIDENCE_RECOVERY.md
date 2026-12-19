# Recovering evaluation evidence storage

This procedure preserves an independent private archive before any removal. It
does not upload mixed-account files to a signed-in account or acknowledge cloud
custody. It is an operator procedure, not an automatic action during trading.

## On-device release support

The native toolbar now includes **Evaluation evidence recovery**, independent of
the web page. Set a device screen lock, select **Export and verify**, confirm the
OS device credential and choose a private document location. The worker streams
a bounded ZIP, then reads the chosen document back and checks the exact archive
bytes. The manifest records pending and quarantined paths and their hashes,
including empty directories. Source evidence is retained on export failure or
cancellation. The file can contain multiple accounts' private evidence; this is
device-owner custody, never proof that the current account owns those files.

After a successful verified export, the same Activity offers **Clear exported
quarantine**. This requires another confirmation and OS credential check. It
reopens and rechecks the archive, then compares the current quarantine against
the archived inventory before removing anything. Pending files are never
removed. Per-item durable intent and completion records distinguish attempted
from completed removals. Changed evidence, unreadable files, links, excess
limits or market-priority work stop the operation. If interruption occurs after
some removals, the verified archive and local receipts preserve the recovery
record. Rotation/process death intentionally loses cleanup authorization; export
and authenticate again. No URI grant or authorization is restored automatically.

Limits are 8,192 entries and 512 MiB uncompressed source bytes. The temporary
private ZIP also requires free space. Storage-provider readback, real device
credential prompts and lifecycle interruption must be tested on the phone before
release. Android's document picker can offer cloud providers: choose private
local storage. This feature does not resolve globally full valid foreign queues;
their original owners must still drain them through authenticated transport.

## Private host operator path

1. Obtain a private copy of the app's no-backup directory with authorized device
   support. On a debuggable candidate, Android `run-as com.marketradar.app` can
   access `no_backup/evaluation_evidence_pending_v1` and the sibling
   `evaluation_evidence_pending_v1_quarantine_v1`. Stop the app and all writers
   throughout export and cleanup. Production release builds may deny run-as;
   do not root the phone or assume ordinary session export contains these files.
   Use the on-device native menu above for such a device. Its archive is a
   separate native format; do not pass it to this host tool's cleanup command.
   Copy to a private host directory, not public cloud.
2. Run from the repository:

   ```sh
   python tools/evaluation_evidence_recovery.py snapshot /private/evidence.zip --root /private/no_backup
   python tools/evaluation_evidence_recovery.py verify /private/evidence.zip
   ```

   The archive includes exact bytes, paths and SHA-256s and is created with
   owner-only host permissions. The command refuses links, concurrent changes,
   excessive files/bytes and overwrite. It measures nested file bytes. A failed
   archive remains inspectable but must not be used for cleanup. Keep a second
   verified copy on a different device before freeing storage.
3. Inspect the archive locally. Identify owners only from verified evidence; do
   not infer ownership from filenames or the current account. Valid pending
   checkpoints remain pending until their original owner drains them through
   the normal authenticated transport. With four full foreign queues, sign back
   into the original accounts to drain them, or preserve a device-support
   archive for that owner. Increasing a limit or moving data between directories
   does not recover disk space.
4. Only after the device owner explicitly approves the verified archive,
   quarantine originals can be cleared using the exact returned manifest hash:

   ```sh
   python tools/evaluation_evidence_recovery.py clear-quarantine /private/evidence.zip --root /private/no_backup --confirm CLEAR_QUARANTINE:MANIFEST_SHA256
   ```

   This verifies every archived file again, compares all selected originals
   before any deletion, refuses changed originals and writes a durable removal
   log containing the archive manifest and original file hashes. It deletes
   quarantined regular files only. Valid or foreign pending files are never
   deleted, reassigned, or imported as the current owner's evidence. A partial
   cleanup failure is recoverable from the archive and audit log. Empty nested
   directories may be removed. Keep writers stopped to avoid races; the tool
   is not a lock shared with the Android process.

Byte limits remain deliberate. Offline storage is finite. Quarantine full,
permission failure, disk full and globally exhausted foreign backlogs must stay
visible as backpressure, never report evaluation completion. Physical support
access through the new menu and production-phone recovery still need validation.
