#!/usr/bin/env python3
"""Checkpoint-2 replay: forecast -> scenario economics -> unified action selection -> decision/exit plan -> Paper
lifecycle (HOLD/EXIT/close once), on the step-1 fixture. RESEARCH_ONLY; nothing is wired into the app.

Usage: python3 tools/bnf_cp2_decision_replay.py <fixture_dir> <out_dir>
Sections (labelled):
  REPLAY     M1 artifact per supported horizon with the ACTUAL (unset) owner budgets -> explicit WAIT.
  REPLAY     M2 from real same-contract (forward, IV) observations in the fixture -> INSUFFICIENT_SUPPORT stamp.
  SYNTHETIC  sealed artifact + SYNTHETIC test budgets on REPLAY quotes -> ENTER -> admit -> HOLD -> EXIT_DEADLINE
             at 15:05:31 IST with the 15:05 exact-contract snapshots -> close, repeat close returns the same record.
Deterministic: every time is the fixture's; the store is written under <out_dir> then removed."""
import csv, json, os, shutil, sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "app", "src", "main", "python"))
import bnf_action_selector_v1 as sel        # noqa: E402
import bnf_decision_plan_v1 as dp           # noqa: E402
import bnf_market_state_v1 as ms            # noqa: E402
import bnf_premium_forecaster_v1 as fc      # noqa: E402
import bnf_scenario_engine_v1 as se         # noqa: E402
import ev_v12_calendar as cal               # noqa: E402
import ev_v12_fees as fees                  # noqa: E402

FIX, OUT = sys.argv[1:3]
IST, C, FEE, DEC, SESSION = ms.IST, cal.DEFAULT_CALENDAR, fees.one_side_fee, "2026-12-29", "2026-12-04"
T0 = ms.ist_to_ms(datetime(2026, 12, 4, 14, 5, 31, tzinfo=IST))
T1 = ms.ist_to_ms(datetime(2026, 12, 4, 15, 5, 31, tzinfo=IST))
GRID = (64300.0, 64400.0, 64500.0, 64600.0, 64700.0)
SYN_DRAWS = [(0.010, -0.004)] * 52 + [(-0.002, 0.002)] * 12
SYN_SESSIONS = ("2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27")
SYN_EXTERNAL_OPEN_RISK = 0.0     # SYNTHETIC: no legacy / manual Paper exposure (explicit, Gemini B5)
SYN_BUDGETS = {"max_per_trade_capital_rupees": 500000.0, "max_loss_budget_rupees": 20000.0,
               "max_worst_case_loss_rupees": 60000.0, "portfolio_max_loss_rupees": 120000.0,
               "settings_source": "SYNTHETIC_TEST_SETTINGS"}


def r6(x):
    if isinstance(x, float):
        return round(x, 6)
    if isinstance(x, dict):
        return {k: r6(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [r6(v) for v in x]
    return x


with open(os.path.join(FIX, "captures_20261204.json")) as f:
    caps = [ms.normalize_capture(c["meta"], c["body"]) for c in json.load(f)]
with open(os.path.join(FIX, "spot_path_20261105_20261204.json")) as f:
    spot_path = [{"session_date": r["session_date"], "slot_ms": ms.parse_db_ts_ms(r["poll_ts"]), "spot": r["spot"]}
                 for r in json.load(f)]
with open(os.path.join(FIX, "b554_snapshot_9780.json")) as f:
    b554 = json.load(f)
b554_bnf = dict(b554["verdict_by_index"]["BNF"], snapshot_id=b554["id"], poll_ts=b554["poll_ts"])


def state(k, cp, cutoff):
    m = ms.option_master(caps, cutoff)
    key = next(i for i, v in m.items() if (v["expiry"], v["strike"], v["option_type"]) == (DEC, k, cp))
    return ms.build_state(caps, instrument_key=key, cutoff_ms=cutoff, rate=0.0, rate_provenance="SYNTHETIC_ZERO_RATE",
                          calendar=C)


states = {(DEC, k, cp): state(k, cp, T0) for k in GRID for cp in ("CE", "PE")}
k0 = {DEC: 64500}
horizons = fc.supported_horizons(T0, DEC, C)
rows = []


def summarize(selection, label):
    for r in selection["candidates"]:
        rows.append([label, r["candidate_id"], r["kind"], r["horizon"], r["eligible"]] +
                    [r6(r.get(k)) for k in ("lcb_rupees", "var10_rupees", "score", "planned_target_rupees",
                                            "planned_stop_rupees", "worst_case_loss_rupees",
                                            "affordability_capital_rupees", "reward_to_risk")] +
                    ["|".join(r["refusals"])])
    return {"action": selection["action"], "n_candidates": selection["n_candidates"], "n_eligible": selection["n_eligible"],
            "binding_refusal_counts": selection["binding_refusal_counts"], "horizon_refusals": selection["horizon_refusals"],
            "chosen": None if not selection["chosen"] else {k: selection["chosen"].get(k) for k in (
                "candidate_id", "kind", "horizon", "lcb_rupees", "var10_rupees", "score", "planned_target_rupees",
                "planned_stop_rupees", "realized_stop_rupees", "exit_counts", "t_crit", "se_session_rupees",
                "worst_case_loss_rupees", "affordability_capital_rupees", "reward_to_risk")},
            "omitted_structures": selection.get("omitted_structures", []),
            "expiry_eligibility": selection.get("expiry_eligibility", {})}


# ---- REPLAY M1 with actual unset budgets
m1_sets, m1_arts = {}, {}
for name, h in horizons.items():
    if h.get("status") != "OK":
        m1_sets[name] = h
        continue
    hh = dict(h, name=name)
    fit = fc.fit_m1(spot_path, cutoff_ms=T0, session_date=SESSION, horizon=hh)
    art = se.m1_artifact(fit, session_date=SESSION, horizon_name=name, cutoff_ms=T0)
    m1_arts[name] = {k: art.get(k) for k in ("artifact_id", "model_id", "status", "limitations", "n_independent_sessions", "reasons")}
    try:
        m1_sets[name] = se.scenario_set(art, cutoff_ms=T0, horizon=hh)
    except fc.EvidenceError as e:
        m1_sets[name] = {"status": "REFUSED", "reason": str(e)}
m1_sel = sel.select(states, k0, m1_sets, fee_fn=FEE, budgets=sel.unset_budgets(), calendar=C,
                    model_notes={"M1": se.M1_LIMITATIONS, "M1_replacement": se.M1_REPLACEMENT})
m1_dec = dp.build_decision(m1_sel, cutoff_ms=T0, session_date=SESSION, b554_decision=b554_bnf,
                           input_provenance={"label": "REPLAY", "fixture": "bnf_forecast_step1"})

# ---- REPLAY M2 from real observations (same-contract forward + IV at each exact-contract capture)
obs = []
for t in (T0, T1):
    for k in GRID:
        for cp in ("CE", "PE"):
            st = state(k, cp, t)
            f0, q = st["forward"]["forward"], st["quote"]
            iv = fc.solve_iv(q["mid"], f0, k, st["tau_entry_years"], cp, st["discount"]["df"])
            obs.append({"instrument_key": st["instrument_key"], "expiry": st["identity"]["expiry"], "session_date": SESSION, "t_ms": t, "forward": f0, "iv": iv,
                        "strike": st["identity"]["strike"], "option_type": cp,
                        "expiry_regime": "MONTHLY", "iv_unit": "DECIMAL_ANNUALIZED"})   # BNF trades monthly expiries only (declared regime)
pairs = se.m2_pairs_from_observations(obs, horizon_name="60m", calendar=C)
# REPLAY M2X (Forecast completion A) on the SAME genuine captures, causal for the next session (labels matured)
m2x = se.fit_m2_cross_expiry(pairs, cutoff_ms=T1 + 86400000 * 3, session_date="2026-12-07", horizon_name="60m",
                             expiry=DEC, expiry_regime="MONTHLY", calendar=C)
m2 = se.fit_m2(pairs, cutoff_ms=T0, session_date=SESSION, horizon_name="60m", expiry=DEC, calendar=C)
m2_next = se.fit_m2(pairs, cutoff_ms=T1 + 86400000 * 3, session_date="2026-12-07", horizon_name="60m", expiry=DEC,
                   calendar=C)

# ---- SYNTHETIC lifecycle
h60 = dict(horizons["60m"], name="60m")
SYN_SURFACE = {"status": "OBSERVED_RANGE", "log_moneyness": [-0.05, 0.05], "dte_days": [25, 40], "label": "SYNTHETIC"}
syn_art = se._seal({"schema": se.ARTIFACT_SCHEMA, "model_id": se.M2_MODEL_ID, "status": "OK", "session_date": SESSION,
                    "horizon": "60m", "horizon_identity": se.horizon_identity("60m"), "expiry": DEC,
                    "cutoff_ms": T0, "model_cutoff_ms": T0 - 86400000, "n_independent_sessions": 6,
                    "overnight_variance_share": None, "label": "SYNTHETIC", "draws": [[r, d] for r, d in SYN_DRAWS],
                    "surface_support": SYN_SURFACE,   # SYNTHETIC declared moneyness/DTE coverage (Codex R1)
                    # SYNTHETIC session identities (Gemini B6/B7): draws assigned round-robin to 6 labelled sessions
                    "draw_sessions": [SYN_SESSIONS[i % 6] for i in range(len(SYN_DRAWS))]})
syn_states = {}
for k in GRID:
    for cp in ("CE", "PE"):
        st = state(k, cp, T0)
        syn_states[(DEC, k, cp)] = st
syn_sel = sel.select(syn_states, k0, {"60m": se.scenario_set(syn_art, cutoff_ms=T0, horizon=h60)}, fee_fn=FEE,
                     budgets=SYN_BUDGETS, calendar=C)
syn_dec = dp.build_decision(syn_sel, cutoff_ms=T0, session_date=SESSION, b554_decision=b554_bnf,
                            input_provenance={"label": "SYNTHETIC_ARTIFACT_REPLAY_QUOTES"})


def leg_quotes(dec, t):
    out = {}
    for lg in dec["exit_contract"]["legs"]:
        st = state(lg["strike"], lg["option_type"], t)
        out[lg["instrument_key"]] = dict(st["quote"], snapshot=st["_snapshot"])
    return out


store = os.path.join(OUT, "_store", dp.STATE_DIR_NAME)
os.makedirs(OUT, exist_ok=True)
life = {"label": "SYNTHETIC", "decision_id": syn_dec["decision_id"], "trade_card": syn_dec["trade_card"],
        "notification": syn_dec["notification"], "exit_contract": syn_dec["exit_contract"]}
if syn_dec["action"] == "ENTER":
    adm = dp.admit(store, syn_dec, now_ms=T0 + 1000, admission_quotes=leg_quotes(syn_dec, T0), fee_fn=FEE,
                   external_open_risk_rupees=SYN_EXTERNAL_OPEN_RISK)
    pid = adm["plan_id"]
    life["admission"] = {"admission_id": adm["admission_id"],
                         "fills": [{k: f[k] for k in ("instrument_key", "order_side", "fill_px", "decision_entry_px",
                                                      "snapshot_ts")} for f in adm["fills"]],
                         "economics": {k: v for k, v in adm["economics"].items() if k != "stats"}}
    life["admit_repeat"] = dp.admit(store, syn_dec, now_ms=T0 + 2000, admission_quotes=leg_quotes(syn_dec, T0), fee_fn=FEE,
                                    external_open_risk_rupees=SYN_EXTERNAL_OPEN_RISK)["status"]
    life["monitor_14_06"] = dp.monitor(store, pid, now_ms=T0 + 60000, leg_quotes=leg_quotes(syn_dec, T0), fee_fn=FEE,
                                       remaining_stats={"basis": dp.REMAINING_BASIS, "mean": 1.0, "p10_var10": -1.0})
    life["monitor_15_05_stale_quotes"] = dp.monitor(store, pid, now_ms=T1, leg_quotes=leg_quotes(syn_dec, T0), fee_fn=FEE)
    life["monitor_15_05_fresh_quotes"] = dp.monitor(store, pid, now_ms=T1 + 1000, leg_quotes=leg_quotes(syn_dec, T1), fee_fn=FEE)
    life["close"] = dp.close(store, pid, close_id="replay-close-1", now_ms=T1 + 1000, leg_quotes=leg_quotes(syn_dec, T1),
                             fee_fn=FEE, trigger="EXIT_DEADLINE")
    life["close_repeat"] = dp.close(store, pid, close_id="replay-close-2", now_ms=T1 + 2000,
                                    leg_quotes=leg_quotes(syn_dec, T1), fee_fn=FEE, trigger="EXIT_DEADLINE")["status"]
    life["recover_after"] = dp.recover(store, now_ms=T1 + 3000)
    with open(os.path.join(store, dp.DOC)) as f:
        life["n_updates"] = len(json.load(f)["plans"][0]["updates"])
shutil.rmtree(os.path.join(OUT, "_store"))

# ---- deterministic REFUSED examples (Gemini B1/B4/B5/B6/B11; SYNTHETIC inputs over REPLAY quotes)
refused = {}
_st = dict(syn_states)
_st[(DEC, 64500.0, "CE")] = dict(_st[(DEC, 64500.0, "CE")], status="REFUSED", reasons=["SYNTHETIC_REFUSED_STATE"])
_r = sel.select(_st, k0, {"60m": se.scenario_set(syn_art, cutoff_ms=T0, horizon=h60)}, fee_fn=FEE, budgets=SYN_BUDGETS,
                calendar=C)
refused["b1_refused_state_isolated"] = {"action": _r["action"], "refusals": next(
    c["refusals"] for c in _r["candidates"] if c["candidate_id"] == "LONG_CE_%s_64500" % DEC)}


def _refusal(fn):
    try:
        fn()
        return "NOT_REFUSED"
    except (dp.PlanError, fc.EvidenceError) as e:
        return str(e)


_store2 = os.path.join(OUT, "_store2", dp.STATE_DIR_NAME)
if syn_dec["action"] == "ENTER":
    _q = leg_quotes(syn_dec, T0)
    _locked = {k: dict(v, bid=v["ask"], snapshot=dict(v["snapshot"], bid=v["ask"])) for k, v in _q.items()}
    refused["b4_locked_book_admission"] = _refusal(lambda: dp.admit(_store2, syn_dec, now_ms=T0 + 1000, admission_quotes=_locked,
                                                                    fee_fn=FEE, external_open_risk_rupees=0.0))
    refused["b5_admission_before_cutoff"] = _refusal(lambda: dp.admit(_store2, syn_dec, now_ms=T0 - 1, admission_quotes=_q,
                                                                      fee_fn=FEE, external_open_risk_rupees=0.0))
    refused["b5_external_open_risk_unset"] = _refusal(lambda: dp.admit(_store2, syn_dec, now_ms=T0 + 1000, admission_quotes=_q,
                                                                       fee_fn=FEE))
_bad = se._seal(dict({k: v for k, v in syn_art.items() if k != "artifact_id"}, model_cutoff_ms=None))
refused["b6_artifact_timestamp_invalid"] = _refusal(lambda: se.validate_artifact(_bad, cutoff_ms=T0))
refused["b11_nonfinite_record"] = _refusal(lambda: se.canon_hash({"x": float("inf")}))
shutil.rmtree(os.path.join(OUT, "_store2"), ignore_errors=True)

out = {"authority": "RESEARCH_ONLY", "labels": {"m1": "REPLAY", "m2_real": "REPLAY", "lifecycle": "SYNTHETIC"},
       "cutoff_ist": ms.ms_to_ist(T0).isoformat(), "b554_by_index_BNF": b554_bnf,
       "m1_replay": {"artifacts": m1_arts, "selection": summarize(m1_sel, "REPLAY_M1_UNSET_BUDGETS"),
                     "decision_id": m1_dec["decision_id"], "trade_card": m1_dec["trade_card"],
                     "notification": m1_dec["notification"]},
       "m2_real": {"n_observations": len(obs), "n_same_contract_pairs": len(pairs),
                   "pair_sessions": sorted({p["session_date"] for p in pairs}),
                   "session_2026_12_04": {k: m2.get(k) for k in ("status", "reasons", "artifact_id")},
                   "next_session_2026_12_07": {k: m2_next.get(k) for k in ("status", "reasons", "artifact_id")},
                   "m2x_cross_expiry_2026_12_07": {"status": m2x.get("status"), "reasons": m2x.get("reasons"),
                                                   "n_pairs": m2x.get("n_pairs"),
                                                   "n_independent_sessions": m2x.get("n_independent_sessions"),
                                                   "pair_expiries": sorted({p["expiry"] for p in pairs}),
                                                   "pair_sessions": sorted({p["session_date"] for p in pairs})}},
       "synthetic": {"selection": summarize(syn_sel, "SYNTHETIC_ARTIFACT_SYNTHETIC_BUDGETS"), "lifecycle": life},
       "refused_examples": refused}
with open(os.path.join(OUT, "cp2_replay.json"), "w") as f:
    json.dump(r6(out), f, indent=1, sort_keys=True, allow_nan=False)     # Gemini B11: strict JSON
    f.write("\n")
with open(os.path.join(OUT, "cp2_candidates.csv"), "w", newline="") as f:
    w = csv.writer(f, lineterminator="\n")
    w.writerow(["label", "candidate_id", "kind", "horizon", "eligible", "lcb_rupees", "var10_rupees", "score",
                "planned_target_rupees", "planned_stop_rupees", "worst_case_loss_rupees", "affordability_capital_rupees",
                "reward_to_risk", "refusals"])
    w.writerows(rows)
print(json.dumps({"m1": m1_sel["action"], "m2": m2["status"], "synthetic": syn_sel["action"],
                  "close": (life.get("close") or {}).get("status"), "close_repeat": life.get("close_repeat")}))
