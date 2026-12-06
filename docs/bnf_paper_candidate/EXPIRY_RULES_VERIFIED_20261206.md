# BNF Paper — expiry rules: what is verified, what is not (2026-12-06)

## Verified from a primary, dated source
SEBI circular **HO/47/11/11(3)2025-MRD-POD2/I/23843/2026, 15 Oct 2026** (https://www.sebi.gov.in/sebi_data/attachdocs/oct-2026/1792079571420.pdf), effective **7 Dec 2026** (para 6.1):
- 4.2.4: index derivatives trade to **15:45** on all days, **except expiring index contracts, which cease at 15:30 on expiry day.**
- 4.2.5: stock derivatives trade to 15:45 including expiry day.
- CAS (cash closing auction) 15:30–15:40; post-close 15:50–16:00.
- 4.9.1 (new para 1.1.9): on expiry day the settlement price of expiring index derivatives = **index value computed from constituent VWAPs over the last 30 minutes of the cash continuous session** (i.e. ~15:00–15:30), NOT the CAS closing price. Exchanges publish a live indicative value in that window.
- Exchanges/clearing corporations were to issue SOPs within 7 days of the circular (para 5).

## Consequence implemented
Unattended market-exit deadline = expiry close − 15 min = **15:15 IST**, strictly before the 15:30 cessation (pinned by `tests/test_bnf_expiry_rules_v1.py`). Market exit before expiry works with fresh exact-contract V3 quotes; with none, the exit stays pending/retried (no manufactured price).

## NOT verified (so settlement-hold is NOT implemented and is fail-closed)
- The NSE operational circular/SOP for index-option final settlement (published value, publication time, source feed).
- STT on exercised/settled index options and any Upstox exercise/RMS/auto-square charges effective after 7 Dec 2026 (the Upstox physical-settlement page found concerns stock contracts, not BNF index options).
- Therefore: no code path books a settlement value; a position cannot be held through expiry; the card must say so. Do not claim full expiry implementation.

Secondary news sources (Business Today, ET Now) agree with the circular on timings; they were used only as cross-checks.
