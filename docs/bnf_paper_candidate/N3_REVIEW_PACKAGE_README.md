# BNF Paper — review package (N1–N3) 2026-12-06

See `N1_INPUTS_AND_ARTIFACT_TRACE.md`, `N2_VERIFICATION_MATRIX.md`, `N2_INTEGRATION_TRACE.json`, `EXPIRY_RULES_VERIFIED_20261206.md`,
`ENTER_EXAMPLE_CARD_LABELLED_INPUTS.json`. Branches: Marketapp `review/claude-bnf-paper-impl-20261206`, MarketVivi `review/claude-bnf-paper-pwa-20261206`.
Nothing is merged, deployed, version-bumped or signed; Real execution remains disabled; manual Paper is untouched.

## Known limitations / unverified
1. **No Gradle/Chaquopy build, no emulator/device run.** The wiring file type-checks against stubs plus the real `PyTimeout`/`AuthAccess`/`ManagedReadAdapters`; `NativeBridge`/`MarketWatchService` edits are uncompiled.
2. **Broker request/response semantics** (`/v2/charges/margin` `final_margin` vs `required_margin`, product `D`, funds field) are unverified against the live API.
3. **No daily artifact producer job**; with the real 2026-12-04 artifacts the 14:05:31 decision is WAIT (`LCB_NOT_POSITIVE`, DTE-25 support gap, margin evidence missing).
4. **Migration is a draft, not applied.** Verified in an isolated PostgreSQL 16 cluster; PostgREST/JWT verification and the real project are not exercised. App sync requires the G1 session flag + a signed-in user JWT.
5. **Expiry**: five items unverified (see EXPIRY_RULES). Voluntary hold-to-settlement is unavailable in production.
6. **Mobile workload** (≈3.9 s/poll on this container) unmeasured on a phone.

## Exact next action
Owner/Gemini review → decide the signed candidate build → on a device: build via the signed-release workflow, install in place, run one session with Paper limits entered on the Trade card, publish `bnf_artifacts_<session>` the evening before, and confirm the live margin/funds responses.
