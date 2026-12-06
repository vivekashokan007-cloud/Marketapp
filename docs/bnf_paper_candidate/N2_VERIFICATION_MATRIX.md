# N1/N2 verification matrix (what ran where)

| Layer | What | Where it ran | Result |
|---|---|---|---|
| Python authority | admit ledger, card fields, funds clamp, margin refresh, artifact installer, producer reproducibility | `python -m unittest` (BNF suite, 295 tests) | OK |
| Kotlin coordinator | poll, once-only notices, outbox retry, tap, margin provider, artifact source; broker parsers | kotlinc 1.9.22 + JUnit on the plain JVM against real Python (7 + 5 tests) | OK |
| Database | owner-scoped `bnf_paper_events` (RLS, owner-in-key, immutability, no anon, no delete, real lifecycle rows retried) | isolated PostgreSQL 16 cluster, `tools/bnf_db_suite/run.sh` (25 checks) | OK. PostgREST/JWT verification and the real project are NOT covered |
| PWA + bridge + Python | ordinary Trade screen (real `index.html`/`app.js`, headless Chromium) through a synchronous local bridge to real Python: WAIT→settings→ENTER→tap→HOLD→interrupted upload→restart→retry→HOLD past outlook→managed exit; hedged position with one unquoted leg then paired close; tap vs changed recommendation | `MarketVivi tests/browser/bnf_paper_trace.mjs` (`N2_INTEGRATION_TRACE.json`, 23 checks) | OK. Not a device or emulator; the bridge is a stand-in for `NativeBridge` |
| Android compile | `BnfPaperAndroidWiring`, `MarketWatchService` hook, `NativeBridge` methods, `SupabaseClient.getAppConfigString` | **not compiled** (chaquo.com unreachable from the sandbox; no Android SDK) | UNVERIFIED |
| Device / emulator | foreground service, Chaquopy, real WebView, Upstox and Supabase calls | **not run** | UNVERIFIED |

Identities in the trace: `decision_id` == `plan_id` == outbox `decision_id` for decision, admission, exit and close rows in every scenario.
