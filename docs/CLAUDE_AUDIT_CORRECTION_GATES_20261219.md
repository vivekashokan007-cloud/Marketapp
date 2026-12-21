# Claude independent audit — consolidated correction gates (19 Dec 2026)
Baseline native 38eeb30b225502c482639dc0a0a841cbca8c34da; baseline PWA 4db5d70c9be72ae7d196bf32b0c7ec76b8cf71e6. No APK, main merge, Pages deployment, production write, real trade, or active model promotion in this review. Prior green CI 50436705753 is evidence for the baseline only.

## Batch 1 — calendar authority
Generate Kotlin holiday authority from Python's sourced year registry and fail explicitly when date/regime coverage is absent. Unknown weekdays may be observed but are not certified sessions; no guessed holiday or 2027 end-time. Before the year/contract cliff, owner must supply the official 2027 NSE F&O holiday notice (or retrieve and verify it independently), store source/document date/hash, and verify official regime and exact broker expiry/lot identity. Re-run cross-language parity and December-to-January integration. No inference from other exchanges or unofficial holiday lists. Non-expiring R2 15:45 close vs expiring 15:30. Closing snapshot is not an entry.

## Batch 2 — secure publication and raw source
The audit found that anonymous/signed-in legacy producers can mutate old inputs and client-supplied first_seen_at undermines time provenance. This was an authorization finding, not proof of tampering. The isolated capture-clock guard is for review only; the raw adapter explicitly excludes legacy clock rows, validates the exact owner, original decompressed size and SHA, exact expiry and contract, causal cutoff and bounded lookback, and accepts only trusted authorized exports. A marker in offline JSON is NOT authentication. The existing scheduled artifact publisher remains unchanged; dry-run cannot publish/fallback to legacy.
1. Inventory all REST/RPC/Edge Function, view and trigger dependencies on legacy snapshot/forecast/export tables. Verify grants, implicit PUBLIC functions, overloaded signatures, column privileges and RLS for anon/authenticated vs service role; audit at least the nine exposed RPCs identified in the independent review and EXPORTS access. Explicitly document why each role can read/write. Retain required Paper/owner operations.
2. Obtain owner-approved backup, deploy guard only in isolated staging with server clock, immutable idempotent duplicates, denied spoofed clock/marker/cross-owner writes. Historical rows preserve original timestamps with unverified provenance, no retroactive certification.
3. Request owner-approved, owner-filtered original-body export, compare counts/holes/expiry/token/capture hash by date; use exact source not legacy joins. Run the nonpublishing publisher challenger end-to-end on identical supported horizons. Fit/calibration gates and pre-target manifests; never train on newly uploaded overnight/synthetic observations. Confirm operational throughput/size limits.
4. Enumerate and migrate all consumers, including old app versions, exporters, policy evaluator, and signed-in clients. Test grants/revocation against actual API roles, no privilege escalation, protected forecast writes, idempotent retry, archived reads and readback. Dry-run migration on schema copy and prove rollback; rollback must not silently restore public producer-write authority or destroy raw originals. Plan compatible transition, then request a separate production approval. Verify production grants and signed-in role readback with SELECT-only evidence after cutover, no unauthorized mutation tests in production. Do not change scheduled publisher until trusted source validated; treat incumbent forecast publications as unqualified for promotion pending provenance.
5. Never store or share credentials, JWT, account ID, or raw sensitive account details in artifacts.

## Batch 3 — Android slot/restart/overlap
Separate durable attempt authority from large report and raw staging; preserve explicit degraded evidence. Critical bounded V3 quote/capture/brain/forecast precedes legacy/context requests; 401 rejection remains credential-specific, no oversized successes. Independent position protection continues. Preserve delayed actual clocks; only numerical receipt for this slot marks success, separately record completion, decision, and refusal. Validate full JVM and simulated 79-slot R2 grid (78 forecast-capable windows, last close observation); expiry-day contract end, multiple expiries, bounded retry, overlap, restart, noncooperative network, corrupt ledger, raw upload retry, evidence size, background/Doze, token replacement. Local Python shifted fixtures are not device or live exchange proof. Real Android lifecycle/resource process-kill validation and authorized cloud evidence still gate acceptance.

## Batch 4 — forecasting, ranking, and evaluation
Keep incumbent and Paper manual entry unchanged; Real stays disabled. Separately versioned long-first conservative denominator comparator and late held-out expiry/DTE research, no automatic activation. Evaluate on chronologically held-out dates with identical candidates and costs (bid/ask, fees, slippage), full horizons/expiry, pair exact instruments, frozen quote-time features, interval calibration/pinball/Winkler, rank stability, abstention, realized hold/exit and downside tails. Do not claim winner from synthetic fixtures or count candidate×horizon repricings as independent samples. Late model: same slot/regime/horizon; >=15 prior dates and >=2 *different* expiry cohorts for held-out DTE fit; >=40 matured matched sessions over >=2 expiry cohorts, preregistered metrics, no forward/expiry leakage. No exact matched evidence => refused. No overnight manual upload/adjustment. Independent owner export reader verifies body hashes, timestamps, covered day, ordered complete grid, one immutable revision chain, separate actual generated vs delayed vs refusal vs close vs decision/WAIT, and excludes unknown calendar or degraded evidence from certified coverage. No silent reconstruction.

## Batch 5 — end-to-end gate
Exact native/PWA SHAs and candidate manifest validated on test-only workflow; full JVM including Robolectric API 28/35, Python, PWA, SQL, packaging contract and pinned transport; capture logs/artifacts with exact counts. Confirm full synthetic grid and multi-expiry outcomes before considering an APK; actual prospective broker capture/forecast/report/cloud readback, late model qualification, calendar evidence and secure publisher remain required to call five batches complete. No signed build/version bump/release/main merge/production mutation on this branch.

### Remaining gates: independent continuation without waiting for 2027 calendar
- Read-only December 19 catalog: no trusted server-clock authority column yet;
  nine historical SECURITY DEFINER RPCs executable by anon and authenticated;
  25 tables with at least one anon write grant, 22 of those with anon/public
  policies (not proof each write passes). Legacy public EXPORTS bucket contains
  35 objects. Direct consumers in native/PWA require a compatible secured relay
  and owner-verified export retrieval before a production cutover. Review-only
  ACL rehearsal and isolated rollback tests are in tools/legacy_write_cutover.
- December 14–18 capture catalog has 36,639 raw rows; 74 bodyless NETWORK_ERROR receipts (HTTP 0, expected absent hashes), zero
  observed first-seen-before-response rows. These are aggregate receipt counts,
  not causal training data. No /slot-ledger raw reports and no ml_evaluation_runs
  records for those dates. No production write, no reading private raw bodies.
- Offline slot audit now accepts an explicit expected-session denominator;
  absent/rejected reports contribute no verified generated slots and cannot
  silently disappear, non-session/unknown-year/not-mature dates are distinct.
- Late offline walk-forward audit runs both exact-expiry and held-out-expiry
  DTE research arms, per-slot/regime/DTE/horizon paired score denominators and
  date-balanced metric summaries. Separate 40-complete-matched-date / two-expiry
  research denominator check does not authorize model promotion.
- Remaining real proof: authenticated relay/client compatibility and approved
  production trusted clock; genuine owner-authorized seal/readback and mature
  exact-contract outcomes; official missing 2027 dates; physical Android
  alarm/Doze/network/prospective evidence. Tracking those separately is not
  a reason to halt tests on known dates. No APK, release or model activation.
