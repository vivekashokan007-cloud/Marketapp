-- Read-only quote availability screen for the archived 7–11 December 2026 sessions.
-- Workload and counts refer to captured Bank Nifty option books, never Paper admissions.
with quotes as materialized (
    select distinct on (date_trunc('minute', poll_ts), instrument_key) session_date, date_trunc('minute', poll_ts at time zone 'Asia/Kolkata') as slot,
           instrument_key, expiry, option_type, strike,
           ask > 0 and bid > 0 and ask > bid and (market_data_json->>'ask_qty')::numeric >= 30 and (ask-bid)/nullif((ask+bid)/2,0) <= 0.03 and (option_greeks_json->>'iv')::numeric > 0 as entry_ok,
           ask >= bid and bid > 0 and (option_greeks_json->>'iv')::numeric > 0 and (market_data_json->>'bid_qty')::numeric >= 30 as exit_ok
    from public.ml_option_chain_snapshots
    where session_date between '2026-12-07' and '2026-12-11' and index_key = 'BNF'
      and (poll_ts at time zone 'Asia/Kolkata')::time >= '09:15'
      and (poll_ts at time zone 'Asia/Kolkata')::time < '15:45'
    order by date_trunc('minute', poll_ts), instrument_key, poll_ts desc
), targets as (
    select q.*,
           case when q.slot::time <= time '09:45' then '09:15–09:45' else '15:30–15:44' end as entry_window,
           h.name as horizon, q.slot + h.hold_date as target
    from quotes q
    cross join (values ('60m', interval '60 minutes'), ('120m', interval '120 minutes'),
                       ('next session same time', interval '1 day')) h(name, hold_date)
    where (q.slot::time <= time '09:45' or q.slot::time >= time '15:30')
      -- These five consecutive trading sessions need no weekend or holiday mapping.
      -- Friday's next-session exit is outside this extract.
      and (h.name <> 'next session same time' or q.session_date < '2026-12-11')
)
select a.entry_window, a.horizon,
       count(*) as observed_option_marks, count(distinct a.slot) as observed_poll_slots,
       count(*) filter (where a.entry_ok) as entry_books,
       count(*) filter (where a.entry_ok and x.exit_ok) as same_contract_pairs,
       count(distinct a.session_date) as opportunity_days,
       count(distinct a.session_date) filter (where a.entry_ok and x.exit_ok) as paired_days
from targets a
left join quotes x on x.slot = a.target and x.instrument_key = a.instrument_key
     and x.expiry = a.expiry and x.strike = a.strike and x.option_type = a.option_type
group by a.entry_window, a.horizon
order by 1, 2;
