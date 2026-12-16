# Steps 6–12 implementation checkpoint — 16 December 2026

Review only. Base native revision ca5e5ba33877c7c639d7df276f9fc6638c81e670.

6. Selection now shares one tested ranking helper across the selector and multi-expiry projection. The isolated memory challenger retains eligible single-leg priority across horizons; invalid scores cannot win. The current control retains its score ordering. Existing economic, quote, capital and protection requirements remain prerequisites.
7. Existing lifecycle/held-model, stop/target and restart regressions ran with the revised selector. Complete observed entry-to-exit qualification remains open.
8. Existing dated-calendar and unknown-settlement refusal regressions ran. Unverified exercise/assignment charges, actual settlement receipt and 2027 calendar remain open; no sourced rule was invented.
9. New persistent publisher worker archives exact packets, retries ambiguous writes, atomically records verified readback and resumes from durable receipts. Dry runs cannot suppress later publication. Malformed and historical replay packets cannot publish. A single filesystem lock prevents duplicate local workers. The producer remains a separate five-minute job; this worker does not regenerate or backdate a forecast. Deployment requires an approved persistent host, protected RPC migration and host credential. This workspace does not constitute a deployed service.
10. New integration regression sends a worker-published packet through backend readback into the real native Python installer, verifies identity and repeats installation after restart. Backend transport is a test double. Android fetch/consumed-decision receipt and actual phone round trip remain open.
11. Review workflow includes this branch. Exact-revision CI and independent review must pass. The existing Phase 4 scorer still requires 40 matured matched-entry sessions and two expiries plus its economic/forecast assessment; this patch does not alter registered studies. A build requires the remaining release gates and owner approval.
12. Phone exercise remains open: installed candidate, one full Paper position, background/screen-off, reconnect and quote gaps, exact closes, receipt identity, latency/memory/battery. No device result is inferred from tests.

## Worker operation on an approved host

The worker accepts either atomic JSON spool files or the current session subdirectory of the existing producer's packet archive. For `rolling_host_job_v12.run(..., enabled=False)` or the existing scheduler without --publish, point --inbox at that producer archive's `packets` directory: the generator archives and validates each current issue without publishing, and this worker performs publication and durable retries. Previous session archive directories are retained and not retried. For a new producer, atomically rename complete current-issue JSON files into an inbox. Use a private persistent state directory. Run from the repository with the service role key supplied only by the host's protected environment. First run without --publish; then enable it only after the migration and exact source are approved:

```sh
python3 tools/bnf_research_publish_worker.py --inbox /var/lib/market-radar/inbox --state /var/lib/market-radar/publisher
python3 tools/bnf_research_publish_worker.py --inbox /var/lib/market-radar/inbox --state /var/lib/market-radar/publisher --supabase-url "$MR_SUPABASE_URL" --serve --publish
```

Keep stdout and `last_run.json` as operational evidence. A supervisor should restart the process on failure. UNACKNOWLEDGED packets remain visible and preserved; a receipt requires server readback. Archive retention must follow the existing evidence-retention process before deleting spool files. The 15-second inbox check is host publication handling, not a change to five-minute analysis or phone quote monitoring.

## Validation recorded locally

53 selection/lifecycle/publisher/joint-path/installer tests passed. Another 23 calendar/settlement/Phase-4/worker tests completed with two skips. After adding the readback-to-installer regression, all four worker tests passed. These overlapping suites are not independent evidence and are not a performance qualification. Full repository validation follows on the review commit.
