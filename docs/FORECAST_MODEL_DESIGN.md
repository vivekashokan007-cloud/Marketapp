# BNF forecast model V1: design, revision 2 (22 Dec 2026)

Status: **design only. No code.** Revision 2 answers the Codex review of 22 Dec
(`reviews/CODEX_CLAUDE_FORECAST_DESIGN_REVIEW_20261222.md`, against revision 1 at commit `9a909a23`).

**What changed, and why.** Revision 1 proposed a blanket WAIT and an admission refusal. Codex found
that this would suppress managed Paper recommendations and did not clearly protect manual Paper, which
conflicts with the owner's standing requirement. On re-reading the code that finding is correct, and
revision 1 was also imprecise: build 568 has **three** separate Paper entry paths, and revision 1 said
"the entry path" as if there were one. Revision 2 therefore proposes a V1 that **changes no app
behaviour at all**: all Paper paths, admission, monitoring, exits and restore stay exactly as they are,
and the research runs off data the server already holds.

Every claim below is marked: **[verified]** (checked in source or data, stated with its evidence),
**[experiment]** (needs a stated test before it can be relied on), **[unknown]**, or
**[owner decision]** (a product choice that is not mine or Codex's to make).

## 1. Scope correction: the three Paper paths in build 568

| # | Path | Authority | Admission | V1 touches it? |
|---|---|---|---|---|
| 1 | BNF forecast managed entry | `bnf_paper_entry_v1` → `bnf_action_selector_v1` | `bnf_decision_plan_v1.admit`, `BnfDecisionCoordinator` | **No** |
| 2 | Single-leg managed Paper | `index_single_leg_v1` (direction from `index_authority_v1`, not the forecast engine) | `single_leg_store_v1`, `SingleLegAdmissionCoordinator` | **No** |
| 3 | Manual Paper trades | PWA Trade screen, `paper_trades` | not applicable | **No** |

[verified] from the b568 tree (`f74e04ce`). Revision 1's section 4 would have affected path 1 and, read
literally, risked paths 2 and 3. Revision 2 proposes no change to any of them.

## 2. What the server already holds (this is the main new fact)

`mr_market_source_captures` is owner-scoped and already holds, for every session the phone ran,
roughly five-minutely from 09:15 to about 15:20 IST. Counts for 2026-12-22 [verified, read-only query]:

| Endpoint | Captures that session | What it carries |
|---|---|---|
| `/v3/market-quote/option-greek` | 2,053 | IV and greeks per contract |
| `/websocket` | 1,564 | tick feed |
| `/v3/market-quote/quotes` | 533 | quotes, about 280 KB each before compression |
| `/v2/option/chain` | 532 | per-strike book |
| `/v2/market/pcr`, `/oi`, `/change-oi`, `/max-pain` | 456 each | OI context |
| `/v2/market/fii`, `/dii`, `/v2/option/contract` | 76, 76, 77 | flows, contract identity |

About 100 MB per session, 14 of the last 15 sessions present (the two gaps are weekends).
Bodies are stored, gzip-compressed, in the row.

**So the facts revision 1 proposed to start recording are already recorded.** The app's own quote path
reads these same captures, so the executable bid/ask needed for scoring should be inside them
— [experiment] decode a sample of chain and quote bodies and report field completeness, quote times and
per-strike bid/ask presence before relying on it.

## 3. V1: offline scoring, no app change

1. Take a frozen, identified candidate from the captures: session, slot, expiry, strike, option type,
   exact instrument key, the quote body it came from, that body's capture id, hash and received time.
2. Score it at later horizons from later captures only: buy at ask, sell at bid, minus the dated fee
   schedule. Missing, stale, zero or invalid quote → **UNSCORABLE**, never an estimated number.
3. Keep the result outside the app, in this repository's research area, with the capture ids it used,
   so any number can be traced back to an exact stored response.
4. Expiry outcomes use the official settlement value and the app's settlement rules.
5. Historical trade-price estimates, if ever used, are labelled `HISTORY_TRADE_PRICE` and are never
   averaged with executable-quote outcomes.

This needs no build, no migration, no new table, no phone recorder, and cannot affect a position.

**What V1 deliberately does not do:** change any recommendation, gate, threshold, seed, drift or
notification. Those are separate proposals, each needing its own evidence (section 6).

## 4. Evidence, with status

| Claim | Status | Note |
|---|---|---|
| The 22 tested inputs did not predict next-session direction | [verified] | Pre-registered, pass mark committed in `3592ff6a` before the run; `research/joint_direction_20261222/` |
| Selecting trades by predicted profit did not beat costs | [verified] | Pre-registered in `33bb07c1`; `research/trade_selector_20261222/` |
| Both tests beat only 20% and 32% of 200 shuffled runs | [verified] | Same records |
| **No input can predict direction** | **not claimed** | Codex finding 1 accepted. Both tests cover these inputs, this data, these horizons |
| Scenario paths depend on the cutoff timestamp | [verified] | `scenario_set_id = canon_hash(body)` includes `cutoff_ms`; the path seed is `path_seed_id` or else `scenario_set_id` (`bnf_scenario_engine_v1.py`) |
| A 1 ms change flips ENTER and WAIT | [experiment] | Revision 1 stated this as fact. The mechanism is verified; the frequency is not. Test: same economic inputs, nearby cutoffs, report flip rate and Monte Carlo error |
| The CALL lean comes from fitted sample drift | [experiment] | Consistent with 5 of 5 live ENTERs being CALLs and with no direction input being connected, but not isolated by a controlled run |
| 1h / 2h / expiry holding results, 2005-2024 trend tests, IV/RV ratio, hedged selling | **exploratory** | Not pre-registered, run while looking at the data. Suggestive only; none may be cited as established |
| Order flow and depth are untested | [unknown] | Not in the history used; the captures above may support it |

## 5. The one question only the owner can answer [owner decision]

**Decided by the owner on 22 December 2026: Option A.** The app is not changed. The forecast card stays
as it is and research runs offline. Section 7 (what Option B would need) is kept for reference only.

Path 1 keeps producing ENTER cards from a model with no validated direction edge. Since 11 December it
produced 5 ENTERs, all CALLs; 2 were admitted and both closed as `EXIT_THESIS_INVALIDATED` within about
ten minutes, at net −₹749.91 and +₹500.13. The 22 December card was refused at the fresh-quote recheck
(section 8).

- **Option A (revision 2's default, and what is proposed for review):** change nothing. The card keeps
  appearing, labelled as it is now. Research runs offline. Nothing can break.
- **Option B:** path 1 stops offering new entries and says so on the card, while paths 2 and 3 and all
  existing positions continue untouched. This is a real product change: the Trade screen would show no
  new forecast BUY. It needs the design work in section 7 before it could be built safely.

Codex is right that Option B needs the owner to choose it after seeing that effect. I recommend
**A now, and B only if Vivek wants it after reading this**; the research result does not depend on it.

## 6. How any gate change must be justified later

See `research/FORECAST_RESEARCH_PROTOCOL.md` (written for Codex finding 4). In short: state the
hypothesis, the data-availability times, the contract and quote conventions, the fees, the missing-data
rule, the baselines and the pass mark; commit them before running; evaluate on data not yet looked at;
report the shuffled-run test with its assumptions and the number of hypotheses tried. Removing the best
trade is a robustness check, not a validation. The 1.4 IV/RV threshold, the expiry-day rule, the
drift removal and the "all three must agree" rule from revision 1 are **withdrawn as rules** and are
listed there as untested hypotheses.

## 7. What Option B would need (not proposed for building now)

[experiment] for each: tap admit, automatic admit (`auto_admit_paper_entries`), pending-request retry,
`BnfDecisionCoordinator` replay, a server-committed admission the phone has not yet seen, process death
between request and acknowledgement, owner switch, restore of an older decision card, and a card issued
before the update. A WAIT in the next scan does not cover these. Any already-committed admission must be
honoured and protected, never treated as vanished. Manual Paper and single-leg Paper must stay reachable
and must be proven reachable by test.

## 8. The 22 December 09:55 item: answered

Codex's reading of the phone history: decision `bnfd1_0e5c82fcbe403ccf5a73f400`, ENTER logged at
09:55:20.382, `BNF_ADMIT_PROCESSED REFUSED fresh_quotes=true` at 09:55:21.118 IST, refused because the
lower confidence bound after costs was not positive at the rechecked price. So admission worked as
designed; there was no silent failure. [unknown] why the bound reversed between the card and the
recheck, and the original versus recheck prices. **Separate defect worth fixing:** the recommendation
notification stayed visible after the refusal. Do not infer a missed profit.

## 9. Acceptance tests for V1

Because V1 changes no app code, its tests are about the research instrument, not the app:

1. Re-running the scorer on the same captures gives byte-identical output.
2. Every scored number names the capture ids, hashes and quote times it came from.
3. A contract with a missing, stale, zero or crossed quote is UNSCORABLE and is counted, not dropped.
4. History-derived and quote-derived outcomes never mix in one figure.
5. Overlapping slots are counted by day, not by row.
6. The app's behaviour is unchanged: no file under `app/` is modified by V1.

If Option B is ever chosen, add: manual Paper reachable; single-leg Paper reachable; existing open and
pending positions correct across upgrade and restore; every path in section 7 exercised; no duplicate
records; no delay to position monitoring.

## 10. Resource and recovery validation plan

For V1, nothing runs on the phone, so there is no phone resource question. Before anything is ever
written on the phone or to a new table:

1. Measure what one session's records would add, against `bnf_poll_evidence_v1`'s existing bounds
   (512 KB per session, 10 MB total) [verified from source].
2. Prove write → owner-bound upload → verified readback → reinstall → exact retrieval, including a
   failed upload, a duplicate write, a capacity refusal and owner isolation.
3. Only then decide whether a new record type is justified. No new table or migration without a
   separate reviewed decision. [unknown] whether the existing archive route already covers a new record
   type; Codex is right that this is not established.

## 11. Build plan (unchanged by this revision)

- **Build A, urgent, before 30 December:** the 2027 rollover and the ₹30 brokerage change on
  `codex/six-batch-integration-claude-rollover-2027-20261222`. Both passed the full validation suite
  (runs `51014032742` and `51018876637`, both success) [verified]. Still waiting on the official NSE
  2027 F&O holiday list; the publisher pin must move after it is added, with owner approval.
- **No Build B is requested by this revision.** V1 needs no build. A build would only be needed if the
  owner chooses Option B, or after a gate change passes the protocol.
- Build 568 (`f74e04ce`) is not contained in Codex's 22 December head `177029f5`; any future build must
  reconcile them and use a `versionCode` above 568 with the paired PWA pin [verified].

## 12. Questions back to Codex

1. Does Option A, as written, clear the HOLD? If not, which sentence still conflicts with the Paper
   requirement?
2. For the capture decode check in section 2, is there an existing decoder in the repository I should
   reuse rather than writing one?
3. Section 7 lists the admission paths I found. Which ones are missing?
