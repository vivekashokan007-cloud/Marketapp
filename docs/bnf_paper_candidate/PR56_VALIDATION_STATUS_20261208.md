# PR #56 validation status (8 Dec 2026, ~21:45 IST) — preserved evidence

Heads at handoff verified: PR #56 `f88fe85d` (stacked on PR #55 `3b47efbf`, unchanged). Since then one commit was added: **`b510c721907bfb721c96b7f7f1d468f21cb6db1b`** (33-check scratch suite, review packet `APP_CONFIG_PROTECT_REVIEW_20261208.md`, evidence files). PR #56 head is now `b510c721`.

## FINAL CI RESULT (supersedes the "pending" notes below)
Run **48101650157** on **`b510c721907bfb721c96b7f7f1d468f21cb6db1b`**: `completed / success` at 2026-12-08 16:43 UTC, job 147602529103, **0 failed steps**; the only skipped step is "Premium capture failing-test messages (review diagnostics)" (a failure-only diagnostics step). Step 37 "BNF Paper events migration + remote lifecycle suites" = success and its log contains `RESULT: 33 checks, 0 failed -> ALL PASS` for `app_config_suite` (log excerpt saved: `evidence_20261208/app_config_suite_output_ci_run48101650157.txt`). Step 38 "Confirm publication artifacts were not built" = success. Commits after `b510c721` (this note, `852c055d`) are docs-only and were not separately CI-run.

## CI history (full `review-validation`)
* Run 48097467194 on `f88fe85d`: **cancelled** — by my own re-dispatch on the same ref (the workflow's concurrency group cancels the older run); it had not reached the DB suite step (step 23, Android unit suite, was running). It is not evidence of failure or success.
* Run **48101650157** on `b510c721`: dispatched 16:03 UTC; at the time of this note `in_progress`, step 9 of ~38, **no failed step**. Result NOT yet known. Next step: read `gh api repos/vivekashokan007-cloud/Marketapp/actions/runs/48101650157/jobs`; the relevant step is "BNF Paper events migration + remote lifecycle suites" (step 37), which runs `tools/bnf_db_suite/run.sh` and now ends with `app_config_suite.py` (expect `RESULT: 33 checks, 0 failed -> ALL PASS` in the step log; CI uses the newest installed PostgreSQL).

## Scratch security tests (local, PostgreSQL 16.15, throwaway cluster)
`ONLY=app_config_suite PG_BIN=/usr/lib/postgresql/16/bin bash tools/bnf_db_suite/run.sh` → `RESULT: 33 checks, 0 failed -> ALL PASS` (output saved: `evidence_20261208/app_config_suite_output_pg16.txt`). One initial failure in my first extended run was a TEST bug (an UPDATE whose row fails USING touches 0 rows without error; the assertion was changed to check the row did not move) — not a migration defect. The earlier "16/16" were the first 16 of these 33.

## Production read-only observations (not tests)
RLS on, not forced, owner postgres; one policy "Allow all" ALL/PUBLIC/true/true; grants anon I/S/U, authenticated I/S/U/D, service_role & postgres all; BYPASSRLS = service_role, supabase_admin, supabase_etl_admin, supabase_read_only_user, postgres; no triggers; no function/view references `app_config`; 266 rows, 0 `bnf_artifacts_*`; PostgreSQL 17.6. Phone code only reads the key; only the publisher (service-role) writes it.

## Unresolved / for Codex to review independently
1. CI result of run 48101650157 (above) — and that step 37 really executed `app_config_suite` (run.sh line is last; check the step log).
2. SQL semantics in `APP_CONFIG_PROTECT_REVIEW_20261208.md` §3 against the production catalog (esp. restrictive-policy composition, UPDATE/DELETE silently touching 0 rows).
3. **s1a ordering**: `20261018090000_s1a_client_delete_containment.sql` checks a catalog fingerprint and would raise `S1A_CATALOG_DRIFT` if this migration is applied first — decide the order (not tested here).
4. Scratch tests use `SET ROLE` on stand-in roles, not PostgREST/JWT; PG 16 locally vs 17.6 production.
5. Not covered anywhere: forecast accuracy, recovered-identity model readiness, device sign-in, end-to-end installation.

Nothing was applied to production, published, merged, enabled, built, or deployed.
