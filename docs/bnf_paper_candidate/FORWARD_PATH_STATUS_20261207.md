# Blueprint / forward-path status after the pre-APK audit implementation (2026-12-07)

Governing sections of 2026-12-06 are unchanged in intent: one BNF premium-forecasting authority on the Trade screen; no fixed 1:2 gate; no blanket 10% / ₹25,000 cap; actual affordability, hedged margin, loss budgets and existing exposure apply; Paper manual stays reachable; Real stays disabled; existing data and stability fixes preserved.

| Area | Status at this checkpoint |
|---|---|
| Valid forecast delivery (CP1) | DONE in code: transport-stable seals, raw-payload bundle, nightly job + inert workflow, reuse policy, per-horizon overnight accounting, bounded poll. OPEN: owner enables publisher; phone timing |
| Lifecycle (CP2) | DONE in code: capital reservation, async fresh-quote tap, durable manual close, jitter-tolerant thesis, deadline-before-commit, one rules registry, owner-scoped sync verified on real PostgREST/JWT. OPEN: migration not applied to production; live Upstox margin response unverified; device lifecycle |
| Expiry (CP3-A) | Scenario-wise intrinsic valuation implemented. **Voluntary hold remains UNAVAILABLE in production** (5 rules unverified incl. the official value feed and a close-price/VWAP source conflict; no forecast covers the 15:00–15:30 window; no constituent-VWAP inputs). Market exit is the production path; positions never exited are booked from the owner-entered official value exactly once |
| Calendars (CP3-B) | Date/contract-aware execution rules (15:40 → 15:45 from 2026-12-07; expiring contract 15:30); variance clock unchanged; native poll window still 15:40 (not changed) |
| Authorization | `allow_research_clock_forecast_artifacts` enforced at entry and continuation; exits unaffected |
| Card (CP3-C) | managed policy with its bound; held-to-horizon labelled; capital/margin/stop/target/thesis; verified credit/debit close labels; legacy collapsed |
| Not started / out of scope | Android Gradle compile (CI dispatch pending), signed candidate (owner gate), main/release promotion, constituent-VWAP data acquisition, multi-expiry/120-state phone timing |

Next decisions for the owner: (1) enable the publisher and apply the `bnf_paper_events` migration; (2) provide a read-only broker session to capture one real margin response for a BUY+SELL basket; (3) decide whether to acquire constituent-VWAP window data (only then can hold-to-settlement be offered); (4) decide whether to raise the native poll window to 15:45 for non-expiring contracts.
