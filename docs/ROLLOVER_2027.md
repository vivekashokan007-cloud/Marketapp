# 2027 rollover (prepared 2026-12-22)

After the 2026-12-29 expiry every BNF forecast is refused, because the app has no 2027 holiday authority.

## Done on this branch
- **Charges** (`ev_v12_fees.py`): supported to 2027-02-28. STT, transaction, stamp and GST were read back from the
  broker's charges API on 2026-12-22 and match the table. Re-verify after the Union Budget (1 Feb).
- **Trading hours from 2027-02-08** (`ev_v12_calendar.py`, `ResearchCalendar.kt`): the app treated them as unknown and would have refused
  the whole February expiry. SEBI circular HO/47/11/11(3)2025-MRD-POD2/I/23843/2026 (15 Oct 2026) para 4.2.4 and 6.1 set 15:45, and
  15:30 for the expiring contract, from 2026-12-07 with no end date. Para 6.2 starts only para 4.8 (cash order
  carry-forward) on 2027-02-08.
- **Lots**: broker contract listing on 2026-12-22 shows 30 for the 2027-01-25 and 2027-02-23 BNF monthlies. No change needed.

## Not done: the holiday list
NSE had not published the 2027 F&O holiday circular on 2026-12-22. Third-party lists are marked tentative and disagree (for example Holi:
22 or 23 March). Do not register them.

When it is published:
1. Add a `2027` entry to `HOLIDAY_AUTHORITIES` in `ev_v12_calendar.py`: dates, `NSE/FAOP/<n>`, URL, document date, PDF SHA-256.
2. Run `tools/generate_nse_holiday_authority.py` to regenerate `NseHolidayAuthority.kt`.
3. Update the tests that pin "2027 is not covered". A rehearsal with a synthetic list showed failures in `test_b510_paper_buying_x1`,
   `test_b511_f1_year_boundary_readiness`, `test_bnf_artifact_job_v1`, `test_bnf_consolidated_brain_review`,
   `test_bnf_legacy_evidence_v1` and `test_bnf_compact_recovery` (its artificial 18 kB cap is too small once a second
   expiry is in the decision). The rehearsal was not run to the end, so expect more.
4. **Publisher**: `bnf-artifact-publisher.yml` on main runs a pinned commit (`REVIEWED_PUBLISHER_SHA`). The pinned code returns no expiries for sessions
   from 2026-12-30, so no forecast is published until the pin moves to a reviewed commit that contains the list.
   A new APK alone does not fix this.

## Review points
- Once 2027 is covered, later expiries are priced alongside the front one. Check decision size and poll time on the phone.
- The broker reported brokerage of 30 per order for this account; the app uses 20. Not changed here (owner decision).
