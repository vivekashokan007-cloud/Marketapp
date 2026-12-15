# Prospective V2 — expiry-continuous direction context (15 December 2026)

Scope: separate offline BNF Paper research comparator; not an installed model,
a change to V1, a new decision authority, or a trading-hours rule. The frozen
PROSPECTIVE_POLICY_V1.md, PROSPECTIVE_DIRECTION_V1.md and original 88-slot
PROSPECTIVE_DEC2026_REGISTRY.json are unchanged. V2 uses the same slots and
admission clocks in its PRIMARY stratum, plus a separately reported,
predeclared CAPTURE_ALIGNED_45S stratum at each original cutoff +45 seconds
(and original admission +45 seconds). The second stratum has its own 88-slot
denominator, never replaces a missing primary slot and is not pooled with it.
The fixed offset is based on exploratory Dec 11/14/15 raw-quote receipt lag
(approximately 22–32 seconds after the sampled clock), not outcomes. No moving
slots after registration or using a quote received later than either cutoff.
Both strata apply only if this supplement is independently evidenced published
before the first registered opportunity on 16 December 09:20 IST. If not,
register a new future schedule; no retrospective V2 prospective scoring.

- Each listed option remains the same exact contract from listing to expiry.
  Recompute its remaining time, exact expiry/forward/IV/quote and eligible
  horizons at each actual decision; no daily rebasing of premium, bridging to
  another expiry's actual premium, artificial close or overnight backfill.
- Direction V2 replaces the one-hour same-session index context with a 60-minute
  **active cash-session** lookback. During the first hour, use the preceding
  calendar-valid session anchor for the remaining active minutes. Separate the
  prior active return, the overnight broker-derived close-reference-to-open gap,
  and current active return. Across a closure, total is their sum in log returns;
  active return excludes the gap. The reported open and last-minus-net-change
  reference are from the exact current captured V3 index quote, not a verified
  official daily close. Retain an independent near-close proxy when available,
  its discrepancy and raw provenance. Never infer missing inputs as zero.
  At exactly one active hour, use that quote's reported open (available at the
  current cutoff, not an invented earlier capture). Afterwards use same-session
  marks. At/after cash close freeze the cash-close context separately with age;
  it is not a live index tick or permission for a trade.
- V3 marks require exact token, successful response, unique latest receipt,
  raw capture hash from the authenticated loader, valid request/feed/receipt
  clocks, cash-session print time and 90-second mark/receipt freshness at each
  anchor. A 5-second source clock discrepancy tolerance follows the native
  snapshot convention; neither feed nor receipt may exceed the anchor/cutoff.
  The reported OHLC day timestamp, if present, must match that session. Missing
  prior anchor, open/reference, current print, calendar or requisite historical
  draw context is unavailable. No fixed opening waiting period.
- Use the same native maturity/expiry-specific complete candidate menu, draw
  identities and original paired return/IV innovations, costs, actual free
  capital, loss budgets, margin and common installed monitor as V1. Match
  historical draw starts by regime (closure crossing, in-session, frozen
  post-cash), total-return sign, active-return sign and gap sign (null when no
  crossing). At least five distinct matching sessions and native effective
  session minimum; all original draw contexts must exist. Same half-shrink,
  mass/location-scale challengers. No tuning after observed registered outcomes.
  These features are a small research alternative, not proof of calibrated
  direction, verified gap, or expiry-cycle statistical skill.
- Separate sealed decision/admission schemas, scope, score and receipt. Evaluate
  all 88 slots per stratum including missing or not-yet-mature slots, no partial menu or
  missing-as-WAIT; retain exact entry/exit/settlement/maturity and independently
  verify receipt, complete paths, historical source captures and control
  artifact availability. Same descriptive equal-session paired scores and
  review milestone as V1. Report opening/regular/late coverage and exclusions.
  Do not claim independent trade samples or sequential bankroll profit.
- This changes no runtime policy or admission threshold. It does not prove
  that late native pricing, artifact support, official daily close, phone
  evidence or settlement paths are usable. Breadth remains a separate future
  challenger. Manual Paper never locked, Real disabled. No forced first-hour
  wait, no fixed entry time, horizon or strike width.
