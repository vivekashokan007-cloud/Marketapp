# Bank Nifty contract history and daily data checks

These offline diagnostics have no trade, phone, model installation or database write path.
They leave the registered V1 and continuous V2 comparisons unchanged. Run from the repository root.

## Reconstruct a decision cutoff

Use private JSON arrays in the existing replay_inputs format. Each Supabase raw capture
needs capture_id, endpoint, request_started_at, response_received_at, original_sha256,
contract_expiry for chains, and b containing the base64 gzip original. Select successful
responses and supply the dated option and futures masters, V2 chains and V3 context
batches. Keep the raw files outside Git. The loader checks SHA-256 against the stored
digest. A matching digest proves byte consistency only. Inspect receipt provenance and
check which captures actually reached the phone separately.

~~~sh
export PYTHONPATH=app/src/main/python:tools/bnf_research
python tools/bnf_research/expiry_memory.py --start "$WINDOW_START" --expiry "$EXPIRY" \
  --key "$BROKER_KEY" --strike "$STRIKE" --side PE --cutoff-ms "$EPOCH_MS" "$PRIVATE_DIR"/*.json
python tools/bnf_research/memory_coverage.py --start "$WINDOW_START" --expiry "$EXPIRY" \
  --cutoff-ms "$EPOCH_MS" "$PRIVATE_DIR"/*.json
~~~

- Supply ISO dates, a research window start and an epoch millisecond cutoff. The window
  start makes no claim about listing. Re-run at each as-of time for an evolving history.
  Include the immediate previous session if measuring changes from that session.
- One last supplied cash-session chain per day. A gap stays in the series. The code never
  takes a prior session mark as the current quote. Session summaries are samples.
  Use the original contract and observation clocks for execution or settlement studies.
- V2 chain time is HTTP receipt. Its midpoint has no exchange timestamp. The index,
  India VIX, sampled member counts and exact-expiry futures midpoint use separately
  timestamped V3 evidence. A completed historical batch permits up to 90 seconds
  after chain receipt within that cash session. The context cutoff and both source
  receipts are reported. No information beyond the requested cutoff is allowed.
  The count uses every member of a matching supplied roster with valid observations.
  This is unweighted. Dated index weights need separate validation.
- A displayable chain observation can lack master confirmation. The experimental
  research_point requires both previous and current master evidence. Its three
  coordinates are the log change of the matched futures midpoint, IV change in
  percentage points, and log change in raw open interest. It fits context_weights
  by instrument and cutoff. Never substitute it into a registered trial. Research
  weights require a separate design, adequate historical support and a fresh holdout.
  The coverage denominator is each side of each sampled strike, including refusals.
  A complete row count does not imply complete IV, liquidity or independent trades.

## Review a daily report supplied through an authorized channel

Only use files for which the intended storage and use are permitted. This tool has
no network client. Official catalog pages list [daily index reports](https://www.nseindia.com/all-reports)
and [derivatives reports](https://www.nseindia.com/all-reports-derivatives).
Check [NSE terms](https://www.nseindia.com/static/nse-terms-of-use) and feed terms.
Both parser dialects are provisional until checked against an authorized original.

~~~sh
python tools/bnf_research/nse_daily_overlay.py "$REPORT" "$MANIFEST" "$CELLS"
~~~

Supply a UTF-8 CSV or a ZIP with exactly one CSV. Manifest example with placeholders
for a separately recorded digest and a genuine receipt timestamp follows.

~~~json
{"kind":"NSE_INDEX_DAILY","session":"2026-12-11","received_ms":1796992200000,"source_ref":"replace-with-archive-reference","sha256":"replace-with-sha256-of-original-file"}
~~~

Supply only explicit daily fields from an independently verified daily reference
inventory. Use null for an authorized target that is genuinely missing.

~~~json
[{"session":"2026-12-11","instrument":"BANKNIFTY","field":"close","value":null},
 {"session":"2026-12-11","instrument":"INDIA_VIX","field":"close","value":"14.5"}]
~~~

For NSE_FO_UDIFF_FINAL the instrument form is BANKNIFTY/expiry/NSE-ID/CE/strike,
BANKNIFTY/expiry/NSE-ID/PE/strike or BANKNIFTY/expiry/NSE-ID/FUT. Use an unpadded
decimal strike and ISO expiry. Only close and open_interest_raw are supported.
Check ID mapping against the dated security master, verify OI units and any lot
changes before considering a comparison. Settlement and last trade are distinct.

REVIEW_MISSING is a candidate for review. AGREE, CONFLICT, INVALID_SOURCE and
UNAVAILABLE leave existing records unchanged. Keep revisions as separate hashes.
The comparison helper checks the immediately preceding trading session using the
existing calendar. A late file can support a retrospective discrepancy investigation.
The earliest input time is bounded by receipt and local intake, with no historical
backdating. The caller must independently validate the broker opening and reference.
The review plan cannot update a raw record or authorize a simulated fill.

Before persistence, validate genuine samples and rights, stage immutable receipts
separately, recheck target uniqueness and null status in the same transaction, verify
owner isolation, test concurrent arrivals, audit conflicts and rehearse rollback.
No daily report reconstructs an intraday book, changing Greeks or a realized fill.

## Tests

~~~sh
PYTHONPATH=app/src/main/python:tools/bnf_research python -m unittest discover -s tools/bnf_research -p 'test_*.py' -q
~~~
