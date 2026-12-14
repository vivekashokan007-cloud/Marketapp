# Paper session replay

Run from the repository root with Python 3.11, NumPy and SciPy available.

```sh
PYTHONPATH=app/src/main/python:tools/bnf_research python tools/bnf_research/session_policy.py private/session.json private/report.json
```

The input has the following fields.

| Field | Required evidence |
|---|---|
| start_ms, end_ms | Session or study-window bounds |
| capture_files | Paths relative to the input file, containing captured response rows with compressed body b and original_sha256 |
| installed_artifacts | Ordered installation records with installed_ms and artifacts |
| account | Opening balance_rupees, as_of_ms, source and opening_positions |
| budgets | Recorded owner loss budgets |
| rate, rate_provenance | Dated discount rate and source |
| opportunities | Ordered cutoff_ms, admission_ms and external risk and capital reservations at both times |
| monitor_ms | Explicit, increasing monitor times within the replay bounds |
| policies | Configurations selecting arm, priority and monitor |
| coverage | Description of evidence gaps, sampled times and assumptions |

Each opportunity supplies external_risk_at_cutoff, external_risk_at_admission, external_reserved_at_cutoff and external_reserved_at_admission. Optional margin_evidence is used for selection. admission_margin_evidence requires the exact contract legs, sides, quantity, amount, debit treatment and fresh timestamp for each spread.

An optional entry_horizons list restricts entry research. Continuation monitors always use the installation timeline. The allow_research_clock_forecast_artifacts setting follows the existing forecast authorization.

Each policy has its own account history. Native capital calculations include open simulated positions and external reservations. Native admission rechecks actual fills, current capital and total open exposure. Closed-trade proceeds become available at the recorded executable close time. Simultaneous closes are combined when calculating realized drawdown.

The current input supports an empty opening_positions list. A study involving positions carried into its start must first supply their historical admission and monitoring data. A missing starting portfolio prevents evaluation.

The report preserves WAIT, refused admissions, missing inputs, open positions, booked net results, realized drawdown and peak reservations. complete_net_rupees is unavailable if an entry has missing evidence, a held position has a quote gap, or a position remains open at the end. The coverage field remains part of every report so a sampled study window can be identified.

The regression suite exercises policy-specific capital reuse, concurrent positions, external reservations, portfolio exposure, booked gains, losses, missing quotes and chronological release. The archived 14 December sampled replay requires additional context quotes before it can establish a complete session result.
