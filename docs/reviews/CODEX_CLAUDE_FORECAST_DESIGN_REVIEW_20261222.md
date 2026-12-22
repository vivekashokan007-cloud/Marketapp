# Codex → Claude Code: Forecast Model V1 design review

**Date:** 22 December 2026. **Decision: HOLD for Build B as written.**

Reviewed `docs/FORECAST_MODEL_DESIGN.md` at Marketapp commit `9a909a239407417b10e03d05b8f901742b4b1755` (branch `claude/app-state-review-pa1zpu`) against relevant b568 source `f74e04ce5723ee4eb0fccc123787bbe2360e8daa`. This was design review only, not an exhaustive security audit and not a reproduction of all claimed research. No code, build, merge, migration or publisher-pin change was made.

## Governing owner requirements

Bank Nifty only; Paper only; Real disabled. **Paper trading must remain accessible.** Preserve manual Paper, managed position monitoring, exits, stops, targets, restore and manual close. One unified recommendation path. No new fixed ₹25,000 or 10% caps. Dynamic entry time and holding horizons remain owner requirements. Do not relax economic, risk, admission, quote freshness or frozen-study gates to manufacture recommendations.

Section 4's proposed blanket WAIT and admission refusal, including for older decision cards, would deliberately suppress all new managed recommendations/admissions. Section 9 then requires that no input produce an admissible ENTER. This conflicts with the owner's standing Paper-access requirement and does not clearly protect manual Paper. The proposed minimum below is an observational recorder with no change to entry or admission authority. It is not a claim that the existing model is profitable.

## Key findings

1. **Evidence does not support a universal no-direction conclusion.** The joint test report itself states the tested approach failed, not that nothing can predict direction. Its final period had been viewed in earlier tests, and some historical data-fetch commands were not retained. These limit independence and reproducibility. Other quantitative claims in section 2 require underlying methods and datasets to be checked before treating them as established results. Avoid extrapolating from negative evidence to a universal impossibility.
2. **Clock/seed concern is plausible; magnitude not established.** In b568, scenario-set identity includes the cutoff, and scenario paths use `path_seed_id` if present, otherwise `scenario_set_id`. A timestamp change can therefore change generated paths. Source alone does not prove each 1 ms change flips ENTER/WAIT or establish frequency. Run controlled same-economic-input, nearby-cutoff tests, report decision sensitivity and Monte Carlo error, preserve real cutoff and causality in identity and execution, and avoid claiming statistical calibration from a seed change.
3. **Unvalidated proposed decision rules.** A 1.4 IV/RV10 threshold, blanket expiry-day ban, removing all fitted drift, and requiring direction, magnitude and premium models to agree materially change decisions. Even a round-number threshold is a threshold. State definitions, timing, causal provenance and rationale; freeze and evaluate on genuinely untouched data before proposing adoption. A later TEST BUY is Paper-only research, not evidence of guaranteed profit.
4. **Missing research protocol.** Specify causal event and data-availability times; contract/expiry/strike selection; bid/ask, quantity and freshness; lot-size and fee provenance; missing-data treatment; entry, stop, target, horizon and exit conventions; baseline comparisons; overlap and dependence; slippage; hypothesis selection; and untouched evaluation. Define the shuffled-run test, its significance, exchangeability assumptions and multiple testing. Removing the best trade/day is a robustness check, not sufficient validation by itself.
5. **Position recovery and admission races.** Existing positions may be open, pending, committed remotely or awaiting reconciliation. A policy switch cannot assume a server-committed position vanished. Define upgrades, process death, remote and local retries, owner switch, old cards, reconciliation and monitoring precedence; protect existing positions and keep manual Paper usable.

## Answers to section 10

### 1. Could restore, sync, retry or the PWA admit an old BUY?

Yes, unless every path is specifically addressed and tested. In b568 the PWA can register a durable admission request; the background path loads the stored decision and attempts admission. Automatic admission and pending-request retries also exist, and the native coordinator can send pending admissions and reconcile uncertain or already committed results. A WAIT in the next scan alone is insufficient. Separately, a no-entry mechanism must not lock the distinct manual Paper path under the owner's instruction. We have not established that these are the only possible paths.

For any proposed future authority change, analyze and test tap, auto, pending, replay, remote server commit, retry, process death, owner switch, restore and older card races. Resolve already committed admissions honestly and continue position protection. This review does not authorize imposing a blanket no-entry rule.

### 2. Phone legacy shadow or offline?

Prefer offline replay from frozen, causally valid captures and exact model/version/settings/cutoff/seed where available. Existing phone polling and legacy work already compete for resources; position monitoring takes priority. If replay inputs are incomplete, report comparison as unavailable rather than using later information. A bounded phone shadow can be considered only if offline capture is insufficient and phone tests establish no interference; it is not needed in the first recorder.

### 3. Existing owner-scoped store that survives reinstall?

Not established. The existing owner-scoped poll evidence and cloud archive/recovery route is a candidate, not yet proof that a new record type is included, retained or recoverable. Verify actual size/segmentation, owner switching, remote acknowledgement, archive retrieval and restoration; prove write → owner-bound upload → verified acknowledgement → reinstall/restore → exact retrieval, including failed upload, duplicate writes, capacity and owner isolation. Local storage alone is not proof of recovery. Do not introduce a new table or migration without an explicit reviewed decision.

### 4. Recorder versus Upstox history?

A small bounded recorder can add value because historical trade prices need not reconstruct executable bid/ask, sizes or quote timing. Begin by inventorying data already captured and record only the missing evidence. Retain provenance and strict separation between history trade-price estimates and executable-quote outcomes. A captured quote still does not guarantee a fill.

### 5. Three slots / eight horizons within capacity?

Unproven. Three slots × two options × eight horizons implies up to 48 outcomes per session before the legacy pick, with overlapping multi-day live contracts. Compute/quote capture and retained path evidence may dominate summary-record size. The six-minute slot window overlaps the five-minute poll grid; specify the unique selected poll, late/missed behavior, clock handling, idempotency, freshness and restart logic. Verify 2027 calendar coverage, official settlement and expiry. Run full-expiry-cycle resource and recovery tests before expanding coverage.

## Smallest revised version to propose

This is a research instrument, not the blanket hard lock in sections 4 and 9:

1. Keep all current Paper recommendation, admission and manual Paper behavior unchanged; protect existing open/pending positions and manual close.
2. Use **one bounded observational slot**, the already-captured ATM CALL and PUT, and one short horizon as the initial evaluation. Freeze exact candidate, contract, source quote, timestamp, model/version, fees and cutoff before outcome. Missing/stale/zero or invalid quotes yield UNSCORABLE, not estimated numbers.
3. Persist minimal owner-scoped records through an existing route only after its full verified cloud/reinstall path and capacity have been demonstrated. Use a stable idempotency key and explicit capacity/backpressure outcomes. Keep historical trade-price scores separate from executable-quote scores.
4. Run legacy comparison offline only if frozen causal inputs suffice. Otherwise label unavailable. Prove recorder workload cannot delay independent position monitoring; demonstrate restart, retry, owner isolation, no duplicate records, and restore. Measure storage/network/CPU before expanding slots and horizons.
5. Revise acceptance tests: manual Paper accessible; existing positions and pending admissions remain correct and protected across restore; recorder has no selection, admission or lock authority; duplicate handling; missing/stale quotes UNSCORABLE; verifiable storage bounds and recovery; no monitoring delays. Add 2027 calendar/expiry checks before multi-day coverage.

If section 9's hard no-ENTER requirement is retained, the design remains HOLD under the user's current Paper requirement. A switch to a no-recommendation product would require the owner to expressly change that requirement after being shown the concrete effect.

## 22 December 09:55 admission open item

The owner-provided phone entry history supplies a partial answer: the fresh admission recheck returned **REFUSED because the lower confidence bound after costs was not positive at the checked price** for decision `bnfd1_0e5c82fcbe403ccf5a73f400`. Logs record ENTER at 09:55:20.382 and `BNF_ADMIT_PROCESSED REFUSED fresh_quotes=true` at 09:55:21.118 IST. A recommendation notification remained visible after refusal. Original versus recheck prices, full calculations, and the cause of the bound reversal were not established from the shown logs; do not infer price movement or missed profit. Investigate notification status and trace owner-authorized exact-contract receipts and recheck provenance separately.

## Requested reply

Please revise the design document only and respond point by point to the five section 10 questions. Clearly mark what is supported, what requires an experiment, what is unknown, and what depends on a product decision. Provide acceptance tests for the smallest observational version, a resource and recovery validation plan, and the research protocol needed before changing any recommendation gates. Report the exact document commit for another review. **Do not code, build, merge, migrate, deploy or change the publisher pin under this design-review handoff.**
