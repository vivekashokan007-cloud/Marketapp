# Paper admission reconciliation — review draft

This is not a production migration. The app-side review code calls a new RPC which is intentionally absent from production. The SQL and app must not be released independently.

## Safety argument and assumptions

For each owner, the draft RPC, replacement `bnf_admit` and revised close-release trigger take the same transaction advisory lock. The existing trigger did not take it, so the review adds it to serialize an already in-flight close with reconciliation. The RPC checks the exact stored admission and reservation. If the server clock is past the request's sealed expiry and no reservation exists, the RPC writes a persistent owner/operation tombstone before releasing the lock. Future old or delayed calls to the replacement `bnf_admit` reject a tombstoned operation even if their payload differs. A concurrent in-flight admit or close must commit or roll back before the RPC can decide; the RPC explicitly requires READ COMMITTED so later reads take a new snapshot after the wait. A close that starts after reconciliation may still occur at any time; the normal lifecycle sync must subsequently deliver it.

The phone checks that the queued admission record equals the verified local plan before calling the RPC. A RESERVED result confirms only an identical server event. A RELEASED result carries the server close, which the phone independently checks using the existing restore verifier; the raw response must reach Python without Kotlin reserialization. Missing, malformed or conflicted evidence remains pending. Manual Paper remains available; this is a managed admission reconciliation path.

## Remaining checks and rollout constraints

- Run the real two-session concurrency, delayed-request, expiry, identity, owner-isolation, denial and released-close tests in disposable PostgreSQL/PostgREST. Add crash/restart, close/admission race, timeout, old-client and rollback coverage before acceptance. Verify both SQL apply and repeated application against the effective production schema, using an isolated copy.
- A legacy client that still uses its old unlocked table lookup is **not fixed** by adding the RPC. A coordinated client/server cutover must prevent its managed admission reconciliation from running while preserving manual Paper and existing-position exits. Test cross-version behavior before any rollout.
- The SQL stores durable cancellation tombstones. Do not casually drop or clear them on rollback: delayed requests and pre-upgrade clients could then revive a cancelled operation. Design and test retention and a safe rollback barrier.
- Test phone owner binding, event ordering, duplicate close, restart/restore and orphan recovery against the new server. Capture any blocked or corrupt queue evidence and ensure it is visible. Validate Android, paired PWA and phone behavior before a candidate build decision.
- Source review and synthetic unit tests alone cannot establish distributed correctness or model profitability.
