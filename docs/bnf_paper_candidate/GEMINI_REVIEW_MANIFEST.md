# BNF Paper candidate — Gemini review manifest (pre-APK)

Prepared 2026-12-06 IST for Vivek's Gemini review, before any APK build. Nothing here is
activated: decisions carry `RESEARCH_ONLY` / `NOT_ACTIVATED_OWNER_APPROVAL_REQUIRED`, Real is
disabled, and the ordinary app path does not yet invoke the new authority (see Limitations).

## Revisions / SHAs

| What | SHA |
| --- | --- |
| Repo | `vivekashokan007-cloud/Marketapp` |
| Review branch | `review/claude-bnf-paper-impl-20261206` |
| **Branch HEAD** | **`87a044ae3ef002b9a172b76aa7b2f4d16c44d57f`** |
| Base — Codex outlook | `c769f86762cbe0a30d356dd899a67038a62e36f2` |
| Base — Claude section-8 | `cba15f5bc6e978d3859c36d184738174ec8ec05d` |
| Prior base chain | `e29d1d9` → `0a617a11` |

Commits added on this branch over the Codex base:
- `bb280840` CP1 — dynamic-hold lifecycle: machine-readable thesis, executable stop/target prices, full §2.2 invalidation (regime-break + gap/flash), continuation signals preserved through `_remaining`.
- `87a044ae` CP2 — `admit_json`/`close_json` native bridges, `BnfDecisionCoordinator.kt`, research-clock authorization provenance, fail-closed expiry settlement.

PWA (MarketVivi) is a **separate repo not in this session's scope**. Phone candidate per the
handoff: native `f4bdd9ea`, PWA `5a7196ca`, v2.6.123 / b554 — confirm the current candidate and
preserve its stability changes when integrating.

## Plain-text source bundle

`BNF_PAPER_CANDIDATE_SOURCE_87a044ae.txt` (sent separately) concatenates the files below with
per-file blob SHAs and a table of contents. It is the Paper decision/lifecycle authority and its
wiring surface — not the whole app.

| File | lines | blob (12) |
| --- | --- | --- |
| app/src/main/python/bnf_projection_v1.py | 179 | `9617f729cf41` |
| app/src/main/python/bnf_decision_plan_v1.py | 885 | `53b74a59fba7` |
| app/src/main/python/bnf_action_selector_v1.py | 446 | `10ddcc8aa738` |
| app/src/main/python/bnf_scenario_engine_v1.py | 785 | `3e8e1d21aedb` |
| app/src/main/python/bnf_premium_forecaster_v1.py | 440 | `299c3c891dc2` |
| app/src/main/python/bnf_market_state_v1.py | 538 | `754e79e3436a` |
| app/src/main/python/bnf_legacy_evidence_v1.py | 495 | `38875738d416` |
| app/src/main/python/ev_v12_fees.py | 136 | `7412a318e059` |
| app/src/main/python/ev_v12_calendar.py | 156 | `0b7b9e5c28be` |
| app/src/main/java/com/marketradar/app/BnfDecisionCoordinator.kt | 187 | `cee849efaad0` |
| app/src/main/python/tests/test_bnf_paper_lifecycle_v2.py | 234 | `38b0a303638e` |
| app/src/main/python/tests/test_bnf_expiry_settlement_gate_v1.py | 34 | `9c696490ada0` |
| app/src/main/python/tests/test_bnf_s8_revision_v1.py | 67 | `55bb3388d035` |
| app/src/main/python/tests/test_bnf_projection_v1.py | 60 | `8a6efe86afd0` |
| app/src/main/python/tests/test_bnf_decision_plan_v1.py | 399 | `3d9073cfc7f1` |
| docs/bnf_paper_candidate/CP2_INTEGRATION.md | 78 | `c4d4472036d4` |

Any file's exact bytes: `git show 87a044ae:<path>`.

## Verification (run in this session)

- `python3 -m compileall` of the BNF + ev_v12 modules: **OK**.
- `python3 -m unittest discover -s app/src/main/python/tests -p "test_bnf*.py"`: **253 tests, OK**.
- End-to-end bridge trace on the real `captures_20261204.json` bytes: `admit_json` → ADMITTED →
  `quote_targets_json` (one open plan, exact contract) → `close_json` → CLOSED (paired) →
  ALREADY_CLOSED on retry; empty captures → EXIT_PENDING (never fabricated).
- Deterministic lifecycle cases: HOLD beyond outlook, EXIT_TARGET, EXIT_STOP with a down-gap
  filling worse than L0, profitable 2-tick thesis exit, regime-break exit, 1-tick gap/flash exit
  (+ no-fire control), two-leg EXIT_PENDING → single paired close.

## Design points for Gemini to weigh

1. **Model in the recommendation path is UNCONDITIONAL M2X, not the entry-IV-scaled variant.**
   The vol-scaled challenger narrowed intervals and under-covered out of sample (section-8 Part 2),
   so per the 2026-12-06 governing override it is excluded from recommendations. Confirm you agree
   the path model should stay unconditional until a scaled variant demonstrably improves coverage.
2. **Legacy research-clock forecast is authorized to recommend; execution stays V3-only.**
   Admission/close quote exclusively from `BROKER_SNAPSHOT_V3`. Confirm this split is acceptable
   or should stay WAIT until fresh raw-capture V3 sessions accumulate.
3. **Unattended exits** auto-close stop/target/thesis when market-open + fresh quotes; 09:45 is a
   reassessment, never a forced exit. Confirm the trigger set and the no-quote → EXIT_PENDING rule.
4. **Multi-session horizon exit convention** (`session_exit_ms`) currently exits at the same clock
   time on D+N, not the design's 09:45 / close-guard ladder, and expiry-day checkpoints are not in
   the ladder. This is deferred to the verified-calendar work (below). On current evidence most
   multi-session durations are reported UNSUPPORTED (fail-closed), so recommendations are
   short-horizon or WAIT until fresh capture exists.

## Limitations (explicit)

- **Not activated.** The ordinary Android/PWA Trade path does not yet invoke `BnfDecisionCoordinator`.
  `BnfDecisionCoordinator.kt` has **not been compiled** (no Android SDK in this session; the
  signed-release CI is the compile gate). Remaining call sites are in `docs/bnf_paper_candidate/CP2_INTEGRATION.md`.
- **PWA not included** — MarketVivi is a separate repo; the Trade-card rendering change lives there.
- **Expiry settlement (Mechanism B) is fail-closed.** `ev_v12_fees.settlement_fee()` refuses and
  `settlement_available()` is `False`. I could **not verify** from this environment the SEBI CAS 2.0
  F&O close-time split (15:45 vs 15:30), the exercised-option STT on intrinsic, or the Upstox NRML
  exercise/assignment + RMS rules — all forward-dated India-specific specifics. The calendar split
  is deliberately **not hardcoded**; Mechanism A (market exit) works via the existing deadline/close.
  Before Mechanism B is enabled, verify those items and load a reviewed rate entry.
- **No APK built from this branch.** Use the existing owner approval gate for the signed candidate.
