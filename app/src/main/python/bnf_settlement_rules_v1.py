"""ONE rules registry for expiry settlement (cessation time, settlement method, charges, broker treatment, official value source).

bnf_expiry_v1 (decision + booking) and ev_v12_fees (fee authority / Mechanism-B gate) both read THIS module, so there is a single
place where an item is VERIFIED or UNVERIFIED, with its dated source. No module may assert settlement availability by itself.
Reviewed 2026-12-06 / 2026-12-07.
"""
from __future__ import annotations

RULES = {
    "expiring_index_trading_cessation": {
        "status": "VERIFIED", "value": "15:30 IST on expiry day (index derivatives otherwise 15:45)",
        "source": "SEBI circular HO/47/11/11(3)2025-MRD-POD2/I/23843/2026 dated 2026-10-15, para 4.2.4; effective 2026-12-07 (para 6.1)"},
    "settlement_value_method": {
        "status": "VERIFIED", "value": "index value from constituent VWAPs over the last 30 minutes of the cash continuous session (15:00-15:30)",
        "source": "same circular, para 4.9.1 (new para 1.1.9)"},
    "stt_on_exercised_long_options": {
        "status": "VERIFIED", "value": 0.0015,
        "source": "NSE 'Securities Transaction Tax' page (nseindia.com/static/products-services/equity-derivatives-securities-transaction-tax, "
                  "read 2026-12-07): sale of an option where the option is exercised, 0.15% w.e.f. 1 April 2026, payable by the purchaser, value = "
                  "intrinsic value (settlement price minus strike). Same rate on Upstox's Brokerage Charges page. Finance Act text not read."},
    "exercise_brokerage": {
        "status": "UNVERIFIED", "value": None,
        "source": "Upstox publishes 'flat Rs 20 per executed order' for options; no order is executed on exercise and the page is silent on exercise."},
    "exercise_exchange_transaction_charges_stamp_gst": {
        "status": "UNVERIFIED", "value": None,
        "source": "NSE/Upstox basis for transaction charges, stamp duty and GST on an EXERCISED index option (premium vs intrinsic) not found."},
    "assigned_short_leg_charges": {
        "status": "UNVERIFIED", "value": None,
        "source": "No source found for charges on an assigned (short, ITM) index option leg."},
    "upstox_expiry_rms_treatment": {
        "status": "UNVERIFIED", "value": None,
        "source": "Upstox RMS rule for index-option positions open at expiry (auto square-off, ITM exercise margin) not found."},
    "official_final_settlement_value_source": {
        "status": "UNVERIFIED", "value": None,
        "source": "CONFLICT / NOT CONFIRMED: SEBI circular (above) sets the constituent-VWAP method from 2026-12-07, but NSE Clearing's "
                  "'Settlement Price' page (nseclearing.in/clearing-settlement/equity-derivatives/settlement-price, 'Updated On 07/05/2024', read "
                  "2026-12-07) still says index F&O final settlement = close price of the underlying index. NSE's own notice implementing the new "
                  "method, its published final-value feed/page and publication time were not found."},
}


class Rules:
    """Registry + the cost function it licenses. Production uses PRODUCTION_RULES; tests may build a fully verified
    registry with LABELLED SYNTHETIC cost items to exercise the hold path -- production never does."""

    def __init__(self, registry, *, label="PRODUCTION", approximate_settlement_authorized=False):
        self.registry, self.label = registry, label
        # Whether an APPROXIMATE (quantified, not exact) settlement-value estimate may drive a voluntary hold. An owner decision, not a
        # sourced fact; False for PRODUCTION until the owner records it together with a verified implementing NSE notice.
        self.approximate_settlement_authorized = bool(approximate_settlement_authorized)

    def unverified(self):
        return sorted(k for k, v in self.registry.items() if v.get("status") != "VERIFIED")

    def hold_available(self):
        return not self.unverified()

    def stt_rate(self):
        r = self.registry["stt_on_exercised_long_options"]
        return r["value"] if r.get("status") == "VERIFIED" else None


PRODUCTION_RULES = Rules(RULES)


TEST_RULES_LABEL = "LABELLED_SYNTHETIC_ALL_VERIFIED_TEST_ONLY"


def test_rules(label=TEST_RULES_LABEL):
    """Every item VERIFIED with placeholder values and the approximation authorised -- for tests. It is only reachable through
    bnf_expiry_v1.active_rules, which refuses it unless the process was started with BNF_ALLOW_TEST_RULES=1 (never set in the app)."""
    reg = {k: dict(v, status="VERIFIED", value=v.get("value") if v.get("value") is not None else "LABELLED_SYNTHETIC_TEST_ITEM")
           for k, v in RULES.items()}
    return Rules(reg, label=label, approximate_settlement_authorized=True)
