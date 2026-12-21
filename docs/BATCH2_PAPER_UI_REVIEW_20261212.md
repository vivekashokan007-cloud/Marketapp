# Batch 2 Paper UI and lifecycle review

This change builds on installed Batch 1 candidate 2.6.129/b560, native
`da06044fab818859f3adfa8b63c54f067ebb50ee`, paired with MarketVivi
`6acd648f39eaba03f0d13a51999fcf6b4550fc6f`. Review version is 2.6.130/b561.
The paired PWA commit is `8012334644b4d0a9127ecc24150f6fa3dd65f3f0`.

## Implemented

- Manual Paper supports Buy CALL, Buy PUT and the four existing hedged vertical
  spreads. Validated expiry and quantity now accompany every new manual record.
- Explicit expiry, dated NSE contract lot authority, integer lots and total units,
  positive owner fill prices, stop and target premiums, and entry reason are
  required. Correct strike ordering is checked separately for credit/debit and
  call/put spreads. Calls have unbounded gross profit potential, rather than a
  fabricated zero maximum.
- Cached contract identity is selected only for the exact BNF expiry, strike and
  option type. An entered key conflicting with that cached identity is refused.
  Owner fills are labelled owner-recorded and never labelled exchange-fresh.
- Paper-only entry keeps the existing cloud insert and typed offline native save
  acknowledgement. A failed offline save cannot be presented as a saved entry.
  The complete lot/contract/exit-plan metadata survives the local fallback.
- Native P1 structure validation, executable bid-based close valuation and Python
  live valuation/friction now support exactly one LONG_CE/LONG_PE buy leg. Naked
  short structures remain excluded. Invalid or incomplete quote books remain
  unavailable for close valuation.
- Position cards show the owner exit plan. Closing and settlement refresh Market,
  Position, ticker and footer projections. Settlement requires an explicit NSE
  source reference from the submitting form.
- Logs details refresh alongside log rows. ML coverage messages retain a verified
  bundle's own/reused coverage instead of contradicting the artifact status.

## Already present in installed b560

The familiar six tabs, BNF graph, morning/evening inputs, top-of-Logs exports,
collapsed closed history, managed-capital ticker, current routing label, readable
ML projection, OI unavailable-breadth wording and honest backup cooldown display
are retained. Existing regression suites exercise these projections.

## Validation

The complete paired PWA suite passes locally, 413 tests with no failures/skips.
The candidate pin/packaging suite passes locally, 22 tests. Added native tests
exercise single-leg roles, structural bounds, executable bid close and refusal of
missing/crossed books. Added Python tests exercise both option types, exact
multi-lot live valuation and round-trip friction.

Refer to this branch's GitHub checks for the complete Android and Python results.
They compile native sources and run tests without producing or publishing an APK.
A phone install check follows a separately approved APK build.

## Scope

Paper mode remains available and Real remains disabled. No changes are made to
forecast fitting, candidate ranking, fee rates, automated entry pricing, admission
freshness or market schedules. Batch 3 research is outside this patch. No Supabase
migration, production write, merge, Pages publication or APK build is included.
