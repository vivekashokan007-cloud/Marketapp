# Deployment state and post-deploy readback (review item 6) — 2026-12-07

## Exact deployment state (read-only checks on project `fdynxkfxohbnlvayouje`, 2026-12-07)

| Item | State | How checked |
|---|---|---|
| `public.bnf_paper_events` | **Does not exist** in production | `list_tables` / catalogue SELECT |
| `public.bnf_paper_settings` | **Does not exist** in production | same |
| Latest applied migration | `20261203085809` | `list_migrations` |
| Migration `20261206120000_bnf_paper_events.sql` (now includes kind `settlement`) | **Not applied** — repository draft only | as above |
| Migration `20261207120000_bnf_paper_settings.sql` | **Not applied** — repository draft only | as above |
| `bnf%` keys in `app_config` | none | SELECT |
| Installed APK carrying this code | **None.** No version bump, no candidate build, no signed release was made | owner approval is required by the existing process |
| Owner-scoped lifecycle rows in production | **none can exist** (the table is absent) | follows from the first row |

**Consequence — what may and may not be claimed.** The phone is **not yet established to be only a cache** for BNF
Paper lifecycle state. Today a plan lives in the phone's `bnf_decision_v1/plans.json` and a durable outbox; the remote
table that would make the phone disposable does not exist, and no device has run this code. Everything below that says
"restore", "owner settings remote" or "restore before recommendation" is verified by **tests against the real Python
authority plus a throwaway PostgreSQL 16 + PostgREST 12.2.3 stack**, not by a phone or by production. Both the
Android HTTP/auth path and the Kotlin files that need the Android SDK (`BnfPaperAndroidWiring`, `SupabaseClient`,
`NativeBridge` edits) are compiled only by the review CI (Gradle), not by any local run.

Applying the two migrations is a production write and needs the owner's explicit approval; this review did not apply them.

## Controlled post-deploy readback (SELECT-only)

Run **after** the owner has applied both migrations **and** installed a candidate build that carries this code. None of
these statements write. The owner-scoped checks must be made as the signed-in owner (their user JWT through PostgREST or
the app's own readback), because the RLS policies (`owner_id = auth.uid()`) make every other role see zero rows; running
them as the database administrator proves existence and shape only, not isolation. Never paste a token into a script or
log; pass it from the environment at run time.

### 1. Structure and policies (operator, SELECT on the catalogue)

```sql
select c.relname, c.relrowsecurity as rls_on, c.relforcerowsecurity as rls_forced
from pg_class c join pg_namespace n on n.oid = c.relnamespace
where n.nspname = 'public' and c.relname in ('bnf_paper_events', 'bnf_paper_settings');

select tablename, policyname, cmd, roles from pg_policies
where schemaname = 'public' and tablename in ('bnf_paper_events', 'bnf_paper_settings') order by 1, 2;   -- select/insert/update only; no delete

select conname, pg_get_constraintdef(oid) from pg_constraint
where conrelid = 'public.bnf_paper_events'::regclass and contype = 'c';   -- kind set includes 'settlement'
```

Expected: both tables RLS-enabled; owner-scoped select/insert/update policies for `authenticated` only; no `anon` policy
and no delete policy.

### 2. Lifecycle completeness per owner (operator or owner JWT)

```sql
-- one row per (decision, kind); count by kind for the owner's decisions
select kind, count(*) from public.bnf_paper_events group by kind order by kind;

-- every close must be preceded by decision + admission; a settlement-pending plan has a settlement row before its close
select d.decision_id,
       bool_or(kind = 'decision')  as has_decision,
       bool_or(kind = 'admission') as has_admission,
       bool_or(kind = 'settlement') as has_settlement,
       bool_or(kind = 'close')     as has_close
from public.bnf_paper_events d group by d.decision_id
having bool_or(kind = 'close') and not (bool_or(kind = 'decision') and bool_or(kind = 'admission'));   -- expect 0 rows
```

### 3. Owner isolation (owner JWT, PostgREST — never the admin role)

```
GET {SUPABASE_URL}/rest/v1/bnf_paper_events?select=decision_id,kind,received_at&order=received_at.desc&limit=20
GET {SUPABASE_URL}/rest/v1/bnf_paper_settings?select=updated_ms
```
Header values (`apikey`, `Authorization: Bearer …`) come from the environment, never from this file.
Expected: the owner sees only their own rows; the **anonymous** key sees none (RLS).

### 4. Phone-as-cache demonstration (the claim to verify, in this order)

1. Record on the phone (diagnostic export): the open plan ids and each plan's hash-chain head.
2. Read the owner's rows (steps 2–3). Confirm each open plan has decision + admission, and that each closed plan has a
   sealed `close` whose `close_hash` is the one in the phone's plan.
3. Clear only the app's `bnf_decision_v1` directory and `bnf_restore_v1` state (not the whole app, not the credentials),
   restart the app, and open the Trade view **before** any poll.
4. Expect: the recommendation/admit path stays gated (`REMOTE_RESTORE_*` status) until the paged readback completes; then
   the same plan ids, states (including an involuntary `SETTLEMENT_PENDING`) and hash-chain heads reappear; no second
   exposure is admitted while the gate is closed. Any plan whose seal fails is listed as **refused** with its reason and
   does not block independent rows.
5. Repeat the restart: the restored state must be unchanged (idempotent).

Pass/fail is read from the app's restore status (`bnf_restore_v1/status`), not inferred from the UI alone. Until this
sequence is run on a device against the applied tables, the statement "the phone is only a cache" remains **unverified**.

### 5. Owner settings and the removed ₹25,000 cap

After the settings migration: save a settings change on the phone; confirm one `bnf_paper_settings` row for the owner
with a monotonic `updated_ms` and a payload that has **no** per-trade cap key and no credentials/URLs (whitelist);
reinstall/clear and confirm the settings are adopted back, and that an older payload that still carries
`max_per_trade_capital_rupees` is stripped on read and does not reinstate a cap.

## What was demonstrated without a device (and how)

| Claim | Evidence |
|---|---|
| Hosted-shape lifecycle (owner RLS, immutability, upsert-merge, settlement kind, restore readback) | `tools/bnf_db_suite/run.sh` — 36 checks against PostgreSQL 16 + PostgREST 12.2.3 (CI step in `review-validation.yml`) |
| Android restore entry point: gate → owner-scoped paged readback with retry → restore → recommendation allowed; restart; auth isolation; partial-cache forward reconcile | `BnfDecisionCoordinatorTest` (16) run on the JVM against the **real** Python authority via `PyBridge`; raw-text transport proven |
| Sealed close/settlement validation, refusal of foreign/modified/malformed rows without aborting independent ones | `tests/test_bnf_restore_v1.py` |
| Cap removal on recommendation, admission, defaults, restored legacy settings | `test_bnf_review_outcomes_v1.py` (OwnerPerTradeCap), `test_bnf_paper_entry_v1.py`, `BnfPaperSettingsTest`, browser trace |
| Remote settings reconcile (push/adopt/no-op, stale refused) | `BnfPaperSettingsTest` (10), `lifecycle_suite.py` |

Not demonstrated: any run on an Android device or emulator; any production table; the real Supabase auth refresh path.
