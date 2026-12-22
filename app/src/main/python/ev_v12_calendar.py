"""Versioned NSE trading calendar and NF weekly expiry schedule for the implied-EV experiment (C4/C5).

Sessions: weekdays not in the holiday list. The holiday list is the same NSE F&O list brain.py
uses (_CONST['NSE_HOLIDAYS'], NSE/FAOP/71777); callers pass it in so this module never imports brain.
Expiry schedule: NF weekly expiry is Tuesday; when Tuesday is a holiday it moves to the previous
session. This is a calendar RULE used to build scheduled slots; the live contract expiry from the
chain must agree with it or the decision fails closed (NO_VALID_HORIZON / EXPIRY_CALENDAR_MISMATCH).

Trading-time clock: tau uses trading SECONDS between full actual timestamps in 09:15:00-15:30:00 IST
sessions (C4: the research tmins helper dropped exit seconds).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
SESSION_OPEN_S = 9 * 3600 + 15 * 60
SESSION_CLOSE_S = 15 * 3600 + 30 * 60
SESSION_SECONDS = SESSION_CLOSE_S - SESSION_OPEN_S
CALENDAR_RULE_VERSION = "ev_v12_nse_cal_nf_weekly_tue_prev_session_v1"

# Same list as brain._CONST['NSE_HOLIDAYS'] (2026, NSE/FAOP/71777). tests assert equality.
NSE_HOLIDAYS_2026 = (
    '2026-01-26', '2026-03-03', '2026-03-26', '2026-03-31',
    '2026-04-03', '2026-04-14', '2026-05-01', '2026-05-28',
    '2026-06-26', '2026-09-14', '2026-10-02', '2026-10-20',
    '2026-11-10', '2026-11-24', '2026-12-25',
)
# This is the sole holiday authority. Add a year only after verifying its official
# F&O circular; attach reference, document URL and verified PDF SHA-256.
# The historical 2026 circular was verified before this registry existed; its
# PDF bytes were not retained, so the digest is explicitly unavailable.
HOLIDAY_AUTHORITIES = {
    2026: {"holidays": NSE_HOLIDAYS_2026, "circular": "NSE/FAOP/71777",
           "url": "https://nsearchives.nseindia.com/content/circulars/FAOP71777.pdf",
           "document_date": "2025-12-12", "pdf_sha256": None},
}
COVERED_YEARS = tuple(sorted(HOLIDAY_AUTHORITIES))
NSE_HOLIDAYS = tuple(h for y in COVERED_YEARS for h in HOLIDAY_AUTHORITIES[y]["holidays"])


class CalendarUnavailable(ValueError):
    pass


def _d(x):
    if isinstance(x, date) and not isinstance(x, datetime):
        return x
    if isinstance(x, str):
        return date.fromisoformat(x[:10])
    raise CalendarUnavailable("BAD_DATE")


class Calendar:
    def __init__(self, holidays=NSE_HOLIDAYS, covered_years=COVERED_YEARS):
        self.holidays = frozenset(str(h)[:10] for h in holidays)
        self.covered_years = tuple(covered_years)
        self.version = CALENDAR_RULE_VERSION + ":" + ",".join(str(y) for y in self.covered_years)

    def _covered(self, d):
        if d.year not in self.covered_years:
            raise CalendarUnavailable("CALENDAR_YEAR_NOT_COVERED")

    def is_session(self, d):
        d = _d(d)
        self._covered(d)
        return d.weekday() < 5 and d.isoformat() not in self.holidays

    def next_session(self, d, n=1):
        x = _d(d)
        c = 0
        while c < n:
            x += timedelta(days=1)
            if self.is_session(x):
                c += 1
        return x

    def prev_session(self, d):
        x = _d(d) - timedelta(days=1)
        while not self.is_session(x):
            x -= timedelta(days=1)
        return x

    def sessions_between(self, a, b):
        """Sessions strictly after a up to and including b (research 'sessions_to_expiry')."""
        x, e = _d(a), _d(b)
        n = 0
        while x < e:
            x += timedelta(days=1)
            if self.is_session(x):
                n += 1
        return n

    def sessions(self, start, end):
        x, e = _d(start), _d(end)
        out = []
        while x <= e:
            if self.is_session(x):
                out.append(x)
            x += timedelta(days=1)
        return out

    def nf_expiry_for_week(self, any_day):
        d = _d(any_day)
        tue = d + timedelta(days=(1 - d.weekday()) % 7)
        exp = tue if self.is_session(tue) else self.prev_session(tue)
        return exp

    def nf_front_expiry(self, session_date):
        """Nearest NF weekly expiry on or after session_date."""
        d = _d(session_date)
        e = self.nf_expiry_for_week(d)
        if e < d:
            e = self.nf_expiry_for_week(d + timedelta(days=7))
        return e

    def nf_expiries(self, start, end):
        out = []
        x = _d(start)
        while x <= _d(end) + timedelta(days=7):
            e = self.nf_expiry_for_week(x)
            if _d(start) <= e <= _d(end) + timedelta(days=7) and e not in out:
                out.append(e)
            x += timedelta(days=7)
        return sorted(out)

    # ---- trading clock ------------------------------------------------------------------
    def trading_seconds(self, t0, t1):
        """Trading seconds between two aware datetimes (IST sessions 09:15-15:30)."""
        if t0.tzinfo is None or t1.tzinfo is None:
            raise CalendarUnavailable("NAIVE_TIMESTAMP")
        a, b = t0.astimezone(IST), t1.astimezone(IST)
        if b < a:
            return 0.0
        total = 0.0
        d = a.date()
        while d <= b.date():
            if self.is_session(d):
                s0 = SESSION_OPEN_S
                s1 = SESSION_CLOSE_S
                if d == a.date():
                    s0 = max(s0, a.hour * 3600 + a.minute * 60 + a.second + a.microsecond / 1e6)
                if d == b.date():
                    s1 = min(s1, b.hour * 3600 + b.minute * 60 + b.second + b.microsecond / 1e6)
                if s1 > s0:
                    total += s1 - s0
            d += timedelta(days=1)
        return total

    def tau(self, entry_ts, exit_ts, expiry):
        """Variance-clock fraction from full timestamps; expiry close = 15:30:00 IST on expiry date."""
        e = _d(expiry)
        close = datetime(e.year, e.month, e.day, 15, 30, 0, tzinfo=IST)
        den = self.trading_seconds(entry_ts, close)
        num = self.trading_seconds(entry_ts, exit_ts)
        if den <= 0:
            raise CalendarUnavailable("ZERO_HORIZON")
        return num / den


# ---- contract/date-aware SESSION RULES (audit CP3-B) ---------------------------------------------------------------------
# Two different clocks, deliberately separate:
#   * VARIANCE CLOCK = the underlying index's cash session 09:15-15:30 on every date (SESSION_CLOSE_S above). The index level does
#     not move outside it, so fitted artifacts, trading-time IV and scenario ticks keep ONE definition and no existing artifact is
#     reinterpreted (Calendar.version is unchanged).
#   * EXECUTION WINDOW = when a given option contract can still be traded, which depends on the DATE and on whether it is the
#     EXPIRING contract. That is what these rules answer.
# Dated regimes (the SAME three-plus-one the Android ResearchCalendar encodes; a shared fixture, session_rules/parity_cases.json, is read by
# BOTH test suites so the two languages cannot drift). Sources, read 2026-12-07:
#   R0  up to 2026-07-31      15:30 for every index derivative (CNBC-TV18/Informist/Angel One on the 3 Aug change: "from 3:30 to 3:40").
#   R1  2026-08-03..12-04     15:40 for every index derivative INCLUDING the expiring one: the Upstox notice of 3 Dec 2026 (summarising SEBI
#                             circular HO/47/11/11(3)2025-MRD-POD2/I/23843/2026) lists "Expiring index F&O contracts on expiry day: Now till
#                             3:40 PM". NSE/CMTR/75479 (30 Jul 2026) is the CAS go-live for 3 Aug 2026. CORRECTED 2026-12-07: this rule
#                             previously carried a 15:30 expiring close that no primary source supports.
#   R2  2026-12-07..  (split at 2027-02-08, same times)  non-expiring index derivatives 15:45; the EXPIRING contract on expiry day 15:30 (NSE CAS page
#                             nseindia.com/static/products-services/closing-auction-session, "Index Derivatives: 9:15 am to 3:45 pm on all
#                             trading days, except on expiry days where trading in expiring index derivatives contracts shall cease at 3:30 pm";
#                             Upstox notice; SEBI circular of 15 Oct 2026).
#   R2b 2027-02-08..          SAME end times as R2. CORRECTED 2026-12-22 from the circular itself (sebi.gov.in attachdocs/oct-2026/1792079571420.pdf):
#                             para 4.2.4 sets 15:45 / expiring 15:30; para 6.1 puts everything except para 4.8 in force from 2026-12-07 with no end
#                             date; para 6.2 starts only para 4.8 on 2027-02-08, and para 4.8 is the carry-forward of unexecuted CASH limit/iceberg
#                             orders into the closing auction. It does not touch derivative hours. The row is kept so the date stays visible.
# Both calendar days and variance clock are unchanged: the cash/variance close stays 15:30 (SESSION_CLOSE_S).
SESSION_RULES_VERSION = "nse_index_deriv_session_rules_v3_dated_regimes_r0_r1_r2_r2b"
SESSION_RULES = (
    {"id": "R0_UNTIL_2026_07_31", "effective_from": None, "effective_to": "2026-07-31",
     "non_expiring_close_s": 15 * 3600 + 30 * 60, "expiring_close_s": 15 * 3600 + 30 * 60,
     "status": {"non_expiring_close": "SECONDARY_SOURCES_PRESS_AND_BROKER", "expiring_close": "SECONDARY_SOURCES_PRESS_AND_BROKER"}},
    {"id": "R1_2026_08_03_TO_2026_12_04", "effective_from": "2026-08-03", "effective_to": "2026-12-04",
     "non_expiring_close_s": 15 * 3600 + 40 * 60, "expiring_close_s": 15 * 3600 + 40 * 60,
     "status": {"non_expiring_close": "VERIFIED_NSE_TIMINGS_PAGE_AND_BROKER_NOTICE",
                "expiring_close": "BROKER_NOTICE_SUMMARISING_SEBI_CIRCULAR_PRIMARY_NSE_FAOP_PDF_NOT_RETRIEVED"}},
    {"id": "R2_SEBI_2026_10_15_FROM_2026_12_07", "effective_from": "2026-12-07", "effective_to": "2027-02-07",
     "non_expiring_close_s": 15 * 3600 + 45 * 60, "expiring_close_s": 15 * 3600 + 30 * 60,
     "status": {"non_expiring_close": "VERIFIED_NSE_CAS_PAGE_AND_BROKER_NOTICE", "expiring_close": "VERIFIED_NSE_CAS_PAGE_AND_BROKER_NOTICE"}},
    {"id": "R2b_SEBI_2026_10_15_FROM_2027_02_08", "effective_from": "2027-02-08", "effective_to": None,
     "non_expiring_close_s": 15 * 3600 + 45 * 60, "expiring_close_s": 15 * 3600 + 30 * 60,
     "status": {"non_expiring_close": "VERIFIED_SEBI_CIRCULAR_PARA_4_2_4_AND_6_1", "expiring_close": "VERIFIED_SEBI_CIRCULAR_PARA_4_2_4_AND_6_1"}},
)


def session_rule_for(day):
    d = _d(day).isoformat()
    for rule in SESSION_RULES:
        if (rule["effective_from"] is None or d >= rule["effective_from"]) and (rule["effective_to"] is None or d <= rule["effective_to"]):
            return rule
    raise CalendarUnavailable("SESSION_RULE_NOT_DEFINED")


def derivative_close_s(day, contract_expiry=None):
    """(seconds-of-day, rule id) when an option on `contract_expiry` stops trading on `day`: the EXPIRING contract on its own expiry
    date ceases earlier than the rest. Cash/variance close is always SESSION_CLOSE_S."""
    rule = session_rule_for(day)
    expiring = contract_expiry is not None and _d(contract_expiry) == _d(day)
    secs = rule["expiring_close_s"] if expiring else rule["non_expiring_close_s"]
    if secs is None:
        raise CalendarUnavailable("SESSION_RULE_NOT_STATED:" + rule["id"])
    return secs, rule["id"]


def expiring_contract_close(expiry):
    """Aware datetime at which the expiring contract of `expiry` ceases trading (and the settlement window ends)."""
    secs, _ = derivative_close_s(expiry, expiry)
    e = _d(expiry)
    return datetime(e.year, e.month, e.day, secs // 3600, (secs % 3600) // 60, 0, tzinfo=IST)


DEFAULT_CALENDAR = Calendar()


def ist_dt(day, hh, mm, ss=0):
    d = _d(day)
    return datetime(d.year, d.month, d.day, hh, mm, ss, tzinfo=IST)
