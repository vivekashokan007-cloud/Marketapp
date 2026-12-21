# BNF secure evidence boundary — review-only, 19 December 2026

Do not execute these SQL files in production. They are not migrations. The isolated
fixtures use PGlite 0.6.3, the production-catalog relation names, and the five
original repository migrations defining nine legacy RPCs. Fixture users, keys,
JWT claims, storage objects and payloads are invented. Tests do not require paid
staging, external writer credentials, an APK, or a broker.

## Findings and actions

* Nine legacy security-definer RPCs can be invoked by anon/authenticated with only
  their historical device credential. Prepare exact-signature owner/session/device
  gates; preserve original function bodies, receipt hashes, idempotent replay,
  status, quotas and exact text payload; no endpoint fallback in native transport.
  The cutover script separately removes old grants and refuses incomplete device mapping.
* Catalog inventory: 45 relations (43 tables and two views) with legacy anonymous
  write-related privileges. Rehearse exact, owner-scoped write modes and deny
  unrelated sessions and destructive operations. This does **not** remove all
  historical read exposure. Catalog/schema/ACL changes, inherited grants, dependent
  views, production service/collector writers and current APK routes must be verified
  against the live schema before any apply. Keep established forecast-publication
  guard and independent service authority; never widen owner forecast writes.
* All 35 legacy objects in the EXPORTS bucket lack both owner columns. Do not
  assign them to the single observed active account. Quarantine; map only explicit
  independently verified object ID, name, version, bytes/hash and owner. The
  proposed private read path checks both storage owner fields, live mapping and
  exact bytes; no public list, overwrite, delete, or public URL fallback.
  Current clients and external archive retrieval must be verified separately.
* Server first-seen authority is still absent from the live source table. Test-only
  clock guard stamps new inserts with server receipt time and leaves historical
  rows unchanged. That is cloud receipt time, not exchange quote time.
* Evaluation receipts: newly created owner-bound runs stage immutable checkpoints
  before overwriting the mirror and transfer through the existing raw outbox. Exact
  run-text and frozen manifest hash, run identity, predecessor, scope, covered day,
  actual observation time, owner-bound upload/readback. Legacy unbound runs remain
  unverified. Checkpoint failure is not silently called cloud completion.
  Offline audit validates the entire chain and identity sets; verified receipts
  are NOT independent confirmation of outcome row persistence, labels, model
  training, promotion, or performance.
* Slot report audit now distinguishes observations sharing the endpoint from final
  reports; separately matches exact original forecast receipt hashes. Missing or
  mismatching original observations remain visible and do not count as corroborated
  generation. A matched summary is not an independent numeric replay or live
  predictive-performance validation.

## Before production cutover, in order

1. Independent audit of actual live schema, policies, grants (including inherited
   roles), function definitions, triggers, auth sessions and writer call sites.
   Confirm the current mobile/PWA/collector compatibility matrix and required
   service paths. Export a restorable ACL/function/policy/bucket snapshot. Verify
   owner + device proof of possession and independently verified archive mapping.
   Never log/export credentials or keys. Review the historical read privacy policy.
2. Review separate transactional, additive prepare migration and staging
   observation; do not apply the isolated fixture scripts. Verify new path
   against a real protected staging environment or approved controlled owner
   probe with rollback. Do not enable real trading, publish weights or change
   current client during this review. Do not fake time or history.
3. With explicit owner approval, coordinate paired client availability, device
   owner mapping, service writer paths, private storage retrieval and final ACL
   lock-down. Establish rollback without reopening anonymous writes; staged
   migration failure is a release blocker, not permission to bypass. Test actual
   current and candidate clients, Paper admit/hold/exit and owner archive recovery.
4. Obtain genuine server-stamped new-day source receipts, slot report + observation
   links, evaluation checkpoints + independent output identities, complete live
   owner-scoped readback and physical background/Doze recovery. Check unmatched
   slots, exact expiry/horizon and genuine held-out forecast quality separately.
   No retrospective server-clock assignment, owner inference, or overnight
   alteration of raw market data. Calendar-unverified sessions remain ineligible.

## Reproduction (test-only, no APK)

Run from repo root after npm install --no-save --package-lock=false @electric-sql/pglite@0.6.3:

  node tools/secure_evidence_boundary/verify_rpc.mjs
  node tools/secure_evidence_boundary/verify_exports.mjs
  node tools/secure_evidence_boundary/verify_tables.mjs
  node tools/review_capture_clock/verify.mjs
  node tools/verify_capture_batch.mjs
  PYTHONPATH=app/src/main/python:app/src/main/python/tests python -m unittest test_bnf_evaluation_evidence_audit test_bnf_slot_evaluation_audit

Use pinned SDK and PWA app.js for transport; run the complete paired test-only CI,
including targeted and full native JVM tests and the independent backlog workload.
No APK assemble, package, sign, version bump, release, or main/Pages publication.

### Separate advisor-object rehearsal
The later read-only advisor scan lists 31 RLS-enabled tables without policies
(many are deliberate private fail-closed tables), 2 definer views, 2 mutable
search-path trigger functions, 1 exposed materialized view, 9 anon and 13
authenticated definer functions (the 9 overlap; the remaining four are owner
Paper admission/account RPCs), plus leaked-password protection disabled.
The additional review script `review_advisor_objects.sql` is separate from the
full security-review CI commit: convert two global views to invoker and service-only
access and remove user API grants from the materialized view, including column
grants; pin the two actual timestamp trigger function search paths. Rehearse
with `verify_advisor_objects.mjs` on simplified synthetic view relations and exact
trigger bodies. Current Android/PWA source has no direct references to those
three report names; external consumers, dependencies, service underlying
grants and historical read privacy still need confirmation before production.
Never create permissive policies simply to clear the RLS-no-policy advisor.
Review the four intentionally authenticated Paper RPCs against their existing
owner-specific contracts; don't revoke them blindly. Separately confirm Auth
plan/settings and sign-in compatibility before enabling leaked-password
protection. No Auth settings were changed.
