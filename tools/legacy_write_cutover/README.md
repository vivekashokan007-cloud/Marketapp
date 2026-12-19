# Market Radar legacy write cutover

These scripts are for a Supabase test project with the production schema and representative synthetic records. The current Android and PWA clients default to the anonymous path for legacy tables. The existing authenticated BNF Paper, raw capture and recovery paths continue to use their current policies.

## Verify the compatible clients

1. Use a known, verified app account. Supply its Supabase Auth UUID with the `market_radar.verified_writer` PostgreSQL session setting. Explicitly approve each writer account. The scripts do not assign any of the historical rows to an account.
2. Run `prepare.sql` in a transaction on the test project. Its additive policies let the verified account use the existing table interface, while old app versions can still use the current anonymous path.
3. Test the Android cloud session and the standalone PWA with an authenticated, refreshing session. Verify signed-in and expired-session behavior, no silent downgrade to anon, and the offline Paper queue and resync. Test with the actual paired versions and the active relays.
4. Run `enforce.sql` in a transaction on the test project and repeat the tests. Verify manual Paper open and close, managed decision and close, cloud settings and recovery, morning/evening inputs, poll and candle history, chain and candidate recording, PC2, evaluation upload and readback, and forecast service publication/readback. Include restart, duplicate submission, failed network and token refresh.
5. Check unauthenticated and unrelated authenticated roles. They must be unable to modify the 13 tables. Confirm that even verified clients cannot write forecast artifact keys. Keep legacy read behavior as required by existing views and dashboards, and review privacy separately.

The scripts assume the verified account is authorised to write to the shared legacy tables. A multi-account version needs explicit row ownership and historical mapping before sharing this writer role. The scripts cover direct writes to the 13 listed tables. Audit the remaining tables, views and RPCs independently before claiming an application-wide access cutover.

Use the paired phone/PWA validation and actual relay results to decide when to apply the production migration. Production migration should keep the same account identity and preserve the queues. If a preflight or runtime check fails, pause the rollout. Keep a previously validated authenticated client or service route available for recovery.

## Local verification without a hosted database

Run `npm install --no-save --package-lock=false @electric-sql/pglite`, then `node tools/legacy_write_cutover/verify.mjs` and `node tools/legacy_write_cutover/verify_production_columns.mjs` from the repository root.

The first suite covers 82 role and idempotency checks with synthetic tables. The second covers 80 access checks using the 13 December production column definitions, sequence ownership, and primary, unique and check constraints. The catalog contains no production rows or credentials. It excludes foreign keys, triggers, existing policy definitions and Supabase REST/authentication behaviour. Its deliberately permissive starting policies reproduce the legacy access boundary so that restrictive gates are exercised.

A paid Supabase staging branch was not created. Continue local verification without provisioning hosted infrastructure. Production enforcement still requires compatible authenticated clients and queue/refresh validation.

The generated-candidate and sandbox-order tables remain append-only for the verified account. Additive preparation must pass CI before production application. Anonymous enforcement stays separate and follows installed-client and relay verification.

## December 19 remaining legacy RPC / export boundary (review only)

The read-only production catalog confirms nine SECURITY DEFINER RPCs still
executable by both anon and authenticated. The Android client directly calls
all nine (SupabaseClient.kt and PaperMenuUploader.kt); the PWA legacy export
browser directly lists EXPORTS (app.js). Directly revoking these RPCs or
privatizing EXPORTS on the currently installed pair is not a compatible
production migration. Do not execute the staging SQL on production.

`review_rpc_exports.sql` is an isolated rehearsal of the stricter service-only
boundary. It checks every exact signature, rejects overload drift and inherited
client execution, removes PUBLIC/anon/authenticated execute, preserves only
service-role access, makes EXPORTS private, and adds a restrictive storage
policy preventing other permissive policies from granting access. The fixture
gate and transaction permit rollback. `verify_rpc_exports.mjs` exercises
both roles, service access, unrelated RPC/bucket compatibility, idempotency,
signature failure and rollback. The test uses synthetic functions and objects,
not production RPC bodies, HTTP/CDN, service credentials or installed clients.

Before a production proposal: verify authenticated owner identity and
per-device authorization in a restricted service relay (no service-role
credential on the phone/PWA), map each of the nine consumer call contracts,
run exact request/response and duplicate/retry tests, preserve unauthenticated
local manual Paper and offline queues, migrate the PWA legacy export browser
to owner-verified retrieval with short-lived signed URLs, audit every legacy
object's ownership without guessing, and verify current/previous app upgrade,
auth refresh, recovery, readback and rollback. No direct grant to all signed-in
users is a substitute for this authorization. No restoration of public
permissions as an operational rollback; preserve the validated secure service
route. Production catalog also has 25 tables with a direct anonymous write
grant (22 have anon/public policies); the existing 13-table gate is not an
app-wide cutover. Inventory and validate all remaining consumers and policy
checks separately. No blanket ACL revocation or production change here.
