# Capture-clock migration deployment record — 20 December 2026

Production migration `20261220045515_mr_capture_server_clock_v1` applied after
owner approval and preflight/rehearsal. The migration file is the exact SQL
submitted (including the original review-draft comment, preserved for byte
identity). SHA-256:
`62896263c4114c24a262e043e5f30d42e9d68bc952e5bda31c540a3b5acb33cc`.

Preconditions and guard are concatenated without a separator; the rehearsal
asserts the exact migration bytes. Production readback confirmed RLS retained,
owner-only insert/select, no anon access or authenticated update/delete, and
the new BEFORE INSERT trigger follows the legacy normalization trigger.
120,503 existing rows preserved; legacy metadata digest unchanged
`aab605dd256ae7fded56360c976a948e`; no historical marker backfill.
The security-invoker guard is not directly executable by anon/authenticated.
Service role remains trusted and privileged.

No synthetic production inserts were made. First actual authenticated collector
receipt after migration still requires readback including marker, valid UTC
timestamp, body integrity and owner access. Receipt availability is not proof
of exchange quote time. Do not rerun the migration or change legacy timestamps.
