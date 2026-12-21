# Secure legacy evidence routes — 21 December 2026

Production prepare migration applied with owner authorization through Supabase MCP as
`20261221051505_mr_secure_legacy_routes_prepare_v1`. The SQL in the repository matches
that migration. Nine authenticated public invoker routes delegate through private
owner/session/device gates to the unchanged original validation functions.

The owner confirmed that the supplied b567 phone log came from their device while
signed into the registered account. Its logged device hash matched the registered
active device. The separate operator mapping was applied after that confirmation.
No raw device key or user token was obtained, stored, or published in this package.

## Validation

166 isolated PostgreSQL checks pass using the real repository legacy RPC definitions
and production-equivalent ACLs. Tests cover signature/definition/ACL drift, all nine
routes, negative identities and devices, idempotent replay, transactional reapply,
rollback preserving evidence, and refusal of rollback after partial permission
revocation for each of three roles on each of nine originals.

Run from repository root:

    node tools/secure_legacy_routes_20261221/rehearsal/verify_migration.mjs tools/secure_legacy_routes_20261221

Rollback now checks exact original ACLs on all nine routes before removing anything.
Execute rollback only within a transaction, after reviewing dependencies and client
impact. It removes mappings and new routes, returning b567 to retaining uploads.
It never reopens revoked original grants. Do not use after enforcement or ACL drift.

## Recovery verification

Use readback_mr_secure_v1.sql for route count, ACLs, mapping and known batch IDs.
Compare unique pending phone batch IDs to database rows. Check complete=true,
grouped digest against exact canonical bytes, policy digest against exact policy,
and batch ID against its canonical fields. An isolated rehearsal does not prove
signed HTTP calls or a drained phone queue. Require actual phone uploads to confirm.
Do not manufacture missing historical evidence or substitute new forecasts for it.

This is an additive recovery. Original legacy permissions are retained for compatibility.
Their retirement is a separate coordinated change. Existing database advisor findings
outside these routes remain open. No APK or forecasting-policy change is included.
