# Review packet — protect `app_config.bnf_artifacts_*` from client writes (PROPOSED, NOT APPLIED)

Nothing in this packet was applied to production. Production observations below are **read-only** (SELECT/catalog queries, 8 Dec 2026 ~21:10 IST, project `fdynxkfxohbnlvayouje`, PostgreSQL 17.6).

## 1. Files (content hashes identify bytes; they are NOT an authenticity signature)
| file | sha256 |
|---|---|
| `supabase/migrations/20261208150000_bnf_artifacts_write_protect.sql` | `d17d1972b4c16db0c5681581f4d08b963129c43e15e260cab1d35837b7b13c14` |
| `supabase/migrations/rollback/20261208150000_bnf_artifacts_write_protect_down.sql` | `f9eaa7d5fa04e982d9ae4da8773e2413939679715a0f4cd06987551249d56da7` |
| `tools/bnf_db_suite/app_config_suite.py` (33 checks) | `42ab94dbfb6ae867bb3601794dd03ae5faf92a1651bd65a22bc13b3004c53b90` |
Immutable link: `https://github.com/vivekashokan007-cloud/Marketapp/blob/<HEAD_SHA>/supabase/migrations/20261208150000_bnf_artifacts_write_protect.sql` (HEAD_SHA = the head this file was committed in; see the PR #56 report).

The SQL (complete): three RESTRICTIVE policies on `public.app_config`, each `TO anon, authenticated`, predicate `key NOT LIKE 'bnf\_artifacts\_%' ESCAPE '\'`:
`bnf_artifacts_no_client_insert` (INSERT, WITH CHECK), `bnf_artifacts_no_client_update` (UPDATE, USING and WITH CHECK), `bnf_artifacts_no_client_delete` (DELETE, USING). Each is dropped-if-exists then created inside one `DO` block (atomic, idempotent). Rollback drops the three policies only.

## 2. Production state re-checked read-only (before any change)
* `app_config`: owner `postgres`, RLS **enabled, not forced**, 266 rows, **0 `bnf_artifacts_*` rows**.
* Exactly one policy: **"Allow all"**, cmd `*` (ALL), PERMISSIVE, roles **PUBLIC**, USING `true`, WITH CHECK `true`.
* Table privileges: `anon` INSERT, SELECT, UPDATE (+REFERENCES, TRIGGER; **no DELETE**); `authenticated` INSERT, SELECT, UPDATE, **DELETE** (+REFERENCES, TRIGGER); `postgres`, `service_role` all incl. TRUNCATE.
* BYPASSRLS roles: `service_role`, `supabase_admin`, `supabase_etl_admin`, `supabase_read_only_user`, `postgres`.
* **No triggers** on `app_config`; **no function or view in any schema references `app_config`** (so no SECURITY DEFINER path writes it today).
=> Today anon (the public key shipped in the app/PWA) can INSERT and UPDATE any row including a forecast bundle; authenticated can also DELETE.

## 3. Semantics after the migration (RLS composes: permissive OR-ed, restrictive AND-ed)
| role | op on key LIKE `bnf_artifacts_%` | op on any other key |
|---|---|---|
| anon | SELECT allowed; INSERT denied (error 42501 RLS); UPDATE → 0 rows (row invisible to USING), no error; DELETE denied (no privilege, as today) | unchanged (S/I/U allowed, DELETE no privilege) |
| authenticated | SELECT allowed; INSERT denied (42501); UPDATE → 0 rows; DELETE → 0 rows | unchanged (incl. DELETE) |
| service_role / postgres / other BYPASSRLS | unchanged: full read/write/delete (publisher + repair) | unchanged |
* **Key changes**: renaming a normal key INTO the prefix is refused by the UPDATE `WITH CHECK` (42501); renaming a protected key OUT is a silent no-op because the old row fails `USING` (row stays, nothing appears under the new key). `INSERT … ON CONFLICT DO UPDATE` (PostgREST upsert) is refused on both new and existing protected keys.
* **Not protected by design/limits**: table owner and BYPASSRLS roles (anyone holding the service-role key); a future SECURITY DEFINER function owned by the table owner (none exists; test documents the bypass); case/whitespace variants (`BNF_ARTIFACTS_…`, ` bnf_artifacts_…`) — never read by the phone, which requests exactly `bnf_artifacts_<session>` after validating `^[A-Za-z0-9_\-]{1,80}$`.
* **Not authenticity**: the bundle seal is SHA-256; the policy only restricts WHO may write. A holder of the service-role key can still publish anything. A real signature scheme needs an installer change (APK) and is out of scope.

## 4. Compatibility
* Installed app (2.6.125/556): only **reads** the key (`SupabaseClient.getAppConfigString("bnf_artifacts_$session")` via anon) — unaffected. No Kotlin or PWA code writes `bnf_artifacts_*`; the only writer is `tools/bnf_artifact_job.py` with the service-role key (BYPASSRLS in production, verified above). Other `app_config` writers (e.g. `poll_history_<date>` via anon upsert) are untouched.
* **s1a interplay (important)**: `20261018090000_s1a_client_delete_containment.sql` (not applied in production) checks a catalog fingerprint of the *baseline* policies and raises `S1A_CATALOG_DRIFT` if it differs. Applying this migration first adds three policies and would make s1a abort. Order options: apply s1a first (own approval), or have s1a's expected fingerprint updated in the same review. Scratch test "COMPOSITION s1a-split policies" shows the restrictive policies still bind after s1a's split permissive policies.

## 5. Tests (scratch only; never production)
Command (repo root; needs PostgreSQL server binaries; root uses `runuser postgres`):
`ONLY=app_config_suite PG_BIN=/usr/lib/postgresql/16/bin bash tools/bnf_db_suite/run.sh`
Environment run: local sandbox PostgreSQL **16.15** (throwaway cluster, unix socket). Production is 17.6; the full suite also runs in CI step "BNF Paper events migration + remote lifecycle suites" (`run.sh`, CI picks the newest installed PG) — the 33-check version is CI-covered only once a run on a commit containing it completes. Output: `docs/bnf_paper_candidate/evidence_20261208/app_config_suite_output_pg16.txt` → `RESULT: 33 checks, 0 failed -> ALL PASS`. (The 16/16 reported earlier was the first 16 of these.) Fixture reproduces production: RLS on, one permissive "Allow all" FOR ALL to PUBLIC, grants anon S/I/U, authenticated S/I/U/D, service_role BYPASSRLS (nologin role stand-ins for Supabase's roles; psql `SET ROLE`, not PostgREST/JWT).
Coverage: BEFORE (2): anon can insert a bundle key; anon can overwrite a published bundle — the current production hole. AFTER (anon and authenticated): insert denied; overwrite 0 rows; rename normal→protected denied; rename protected→outside is a no-op; UPSERT over existing/new protected key denied; authenticated DELETE of protected key blocked; seeded bundle byte-unchanged; SELECT of protected keys allowed; ordinary keys: anon insert/update still work, authenticated delete still works; anon DELETE refused (no privilege); service_role publish/update/delete of protected key work; near-miss/case/whitespace keys are not protected; SECURITY DEFINER owner bypass documented; composition with s1a-split permissive policies (protected denied, ordinary allowed); ROLLBACK restores the insert hole exactly; idempotent double apply.
Not covered: real PostgREST + JWT path (roles/RLS identical but the request path is not exercised), concurrency, Supabase-specific default privileges beyond the stated grants.

## 6. Rollout (needs explicit approval; nothing here has been run)
Preconditions (read-only, abort if any differs): (a) single policy "Allow all"/ALL/PUBLIC/true/true; (b) RLS enabled; (c) 0 triggers and 0 functions/views referencing `app_config`; (d) service_role in `pg_roles` with `rolbypassrls`; (e) note existing `bnf_artifacts_*` rows (expected 0). Order: apply **before** the first forecast publish and before enabling `BNF_ARTIFACT_PUBLISHER_ENABLED`; independent of any APK; decide the s1a order first (section 4). Apply as a single migration in a low-traffic window with `set lock_timeout='5s'`; the DO block is atomic, so failure leaves the catalog unchanged; re-running is safe. Post-apply read-only verification: `pg_policy` shows 4 policies (Allow all + 3 restrictive, roles anon/authenticated); `information_schema.role_table_grants` identical to section 2; an anon-key REST GET of an ordinary key still returns rows; row count unchanged (266). **Rollback**: run the down file (drops the 3 policies); verify the policy list equals section 2.
Does a realistic publisher-write check need a production write? A true end-to-end check (service-role INSERT) would persist a row. Alternatives for later approval: (i) run `begin; set local role service_role; insert into app_config values ('bnf_artifacts_2099-01-01','{}'); rollback;` and the same as anon/authenticated expecting 42501 — executes DML in production but persists nothing; (ii) a real publish with a dry-run-built bundle for the real target session (persistent; cleanup = service-role DELETE of that one key, which the policy allows; the phone would install it if it matches today's session, so use a future key such as `bnf_artifacts_2099-01-01` which no phone requests). Both need explicit approval; neither was run.
