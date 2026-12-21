# Section 8 revision — response to the REVISE review (2026-12-06)

Base: `e29d1d963b89247323e7cd392dee773dd6ecc308` (branch `review/claude-bnf-s8-revision-20261206`).
Scope: research review only. No production wiring, no external orders, no APK, no version bump,
no database write. All Supabase access was SELECT-only. Real stays disabled; manual Paper untouched.

## 0. Retraction

My v1 headline, "M2X next_session intervals are 3–6x too wide (sd_ratio 6.36)", is **withdrawn**.
`sd_ratio` divided the artifact's cross-session predicted SD by the realised SD *within* one
session. The overnight gap is a constant shift inside a session and cancels from that spread, so
the quotient did not measure width. I reproduced the review's corrected arithmetic from my own
data. Replaced by pinball, Winkler, CRPS and a between-session standardized squared error
(`tools/legacy_oos_score.py`). On the 27-session panel `next_session` r is
CONSISTENT_WITH_NOMINAL (standardized MSE 1.43, S=12, PROVISIONAL). The same-day r horizons are the
genuinely over-wide ones (60m MSE 0.11, 120m 0.32). Neither 6.36 nor 1.01 is used as a multiplier
anywhere.

## 1. Finding dispositions

| # | Disposition | Evidence |
|---|---|---|
| F1 overnight share | Estimated from observed intervals only: share 0.646 (bootstrap 5–95% 0.372–0.838) for r, 0.691 (0.450–0.949) for dIV; 19 session pairs incl. Aug 4–5. Sealed into the artifact through a new optional `overnight_variance_share` argument (default None, behaviour unchanged). Open-to-09:45 move is measured, not assumed. | `tools/overnight_variance_share.py`, `out_v2/overnight_f1.json` |
| F2 IV convention | Engine-convention Black-76 trading-time re-solve is the schema IV; vendor kept as provenance. Vendor/resolved median 1.0069. Gemini's weekend sign is reversed: resolved Fri→Mon dIV −0.00591 (n=218) vs vendor +0.00003. | adapter, 66 tests |
| F3 wings | Band centred on the observed parity forward (±700), per-expiry DTE and strike coverage recorded. Gemini's boundary K=64800 is wrong; it is 64900. | `out_v2/panel.json` `expiry_coverage` |
| F4 probe | Snapshot now attached to `admission_evidence`; real prior-only evidence replaces `[]`. | `tools/dec4_probe_v2.py` |
| F5 input validation | Key/expiry/session validators. | tests |
| F6 slots | Usable nested chain filtered before nearest-slot ranking; 11 of 162 slots missing and 3 degraded captures reported, not backfilled. | `slot_coverage` |
| F7.1 | IV unit determined per fold from training-time snapshots only. | `legacy_oos_score.py` |
| F7.2 | Only folds the engine's own support gate admits are scored. | same |
| F7.3 | `scenario_set(..., calendar=)` threaded. | `test_bnf_s8_revision_v1.py` |
| F8 budgets | First run uses `unset_budgets()`. No blanket 10% or Rs 25,000 cap anywhere. Synthetic runs are labelled. | probe |
| F9 weighting | Equal per entry slot, then equal per session. S<15 labelled PROVISIONAL. | scorer |
| F10 calendar | Dated monthly expiry (2026-11-23, 2026-12-29 correct). | adapter tests |
| F11 | `max_samples` honoured at snapshot level. | adapter tests |

## 2. Challenger comparison (spec frozen first: `M2X_VOL_SCALED_V1_SPEC.md`, sha256 `3f2fa94a…`)

Same contracts and chronological decisions for both models; entry slots equal, then sessions equal.
Marks: 288/228/245 executable-quote exits (60m/120m/next_session), 4/4/35 missing exits excluded.
Option P&L marks for the *model* side are proxy marks (Black-76 with observed entry half-spread).

| horizon (sessions) | Winkler r80 | CRPS r | after-cost P&L CRPS | r80 coverage base→chal |
|---|---|---|---|---|
| 60m (16) | chal better, significant | chal better, sig. | chal better, sig. (−₹40.5) | 0.988 → 0.950 |
| 120m (16) | chal better, sig. | chal better, sig. | chal better, sig. (−₹51.1) | 0.922 → 0.859 |
| next_session (12, PROVISIONAL) | baseline better (n.s.) | chal (n.s.) | chal −₹4.0 (n.s.) | 0.736 → 0.528 |

Result: the hypothesis that motivated the challenger (shocks scale with entry IV, so high-IV sessions
get wider intervals) is **not supported**. The challenger shrinks width by roughly 25–30% everywhere; it
wins same-day scores only because the baseline was over-wide there, it lowers coverage at every
horizon, and it is worse on Aug 4 at 120m (Winkler 0.00958→0.01556). `next_session`, where the
IV-tercile coverage decline was observed (r80: 1.00 / 0.71 / 0.50), gets worse coverage, not better.
No model is recommended for promotion. Aug 4–5 are in the aggregate and reported separately. Fresh
raw-capture sessions are untouched.

## 3. Dec 4 14:05:31 IST decision (full ids in `out_v2/dec4_probe.json`)

Prior-only evidence: 148 snapshots, 27 sessions, all strictly before the cutoff. Broker snapshot
attached: admission passes only for the BROKER_SNAPSHOT_V3 quote; the v1 shape fails with
`BROKER_SNAPSHOT_UNAVAILABLE`; legacy quotes and fills are refused
(`RESEARCH_QUOTE_NOT_EXECUTION_EVIDENCE`). 120m is refused by the engine (`HORIZON_AFTER_CLOSE_GUARD`).

Funnel (attempted/supported/priced/failed/eligible), each family × {60m, next_session}: 5/5/5/0/0 for
LONG_CE, LONG_PE, BULL_CALL, BEAR_PUT, BULL_PUT, BEAR_CALL.

* Run 1, actual owner settings (all budgets unset): WAIT, 0/60 eligible. Binding: `LCB_NOT_POSITIVE` 60,
  `LOSS_BUDGET_UNSET:*` 60 each, `MARGIN_EVIDENCE_MISSING` 40, `REWARD_TO_RISK_BELOW_1_2` 24,
  `TARGET_STOP_UNSUPPORTED` 36. Decision `bnfd1_6909e357ce8920db027e3846`,
  hash `aa2d9dd9384bdd23322be920c5aa91e85cbfa1ae4d13f737add5b50e37551170`.
* Run 2, SYNTHETIC loose budgets (not owner settings): WAIT, 0 eligible.
* Run 3, SYNTHETIC budgets and SYNTHETIC margin (not broker margin): WAIT, 0 eligible; remaining
  binding reasons are `LCB_NOT_POSITIVE` 60, `TARGET_STOP_UNSUPPORTED` 36, `REWARD_TO_RISK_BELOW_1_2` 24.

**This is an economic WAIT, not a plumbing failure:** every candidate is priced and none has a
positive lower-confidence-bound edge after executable fees, even with budgets and margin removed
as constraints. The 1:2 minimum is the selector's own POLICY value. The decision authority is
`RESEARCH_ONLY` on every run; no function exercised admits, writes or schedules anything.
09:45 is treated as an evaluation horizon only.

## 4. Remaining data gaps

* `next_session` support is S=12, below the provisional threshold of 15.
* The 09:15 poll is an auction-state print (near-ATM relative spread 14.7%, zero valid vendor IV;
  0.3% from 09:16). The 09:15–09:16 window is not observable and sits inside the overnight leg.
* Legacy source carries no exchange, feed or last-trade timestamps; clock basis stays DEVICE_POLL.
* Model-side option P&L uses proxy marks; the realised side uses executable quotes.
* No broker margin response exists in the Dec 4 capture; margin runs are synthetic.
* 3 degraded captures, 11 of 162 target slots missing.

## 5. Commands

```
python3 -m compileall -q app/src/main/python
python3 -m unittest discover -s app/src/main/python/tests -p "test_bnf*.py"      # 222 tests
cd research/bnf_legacy_panel_20261205
python3 -I tools/verify_batch_checksum.py raw_v2/batch_0N.json --expect checksums_v2/batch_0N.server.json
python3 -I tools/legacy_panel_run.py raw_v2 out_v2/panel.json
python3 -I tools/overnight_variance_share.py raw_v2 raw_v2/boundary_legs.json out_v2/overnight_f1.json
python3 -I tools/legacy_oos_score.py raw_v2 out_v2/oos_score.json
python3 -I tools/challenger_compare.py raw_v2 out_v2/challenger.json
python3 -I tools/dec4_probe_v2.py raw_v2 out_v2/dec4_probe.json
```
