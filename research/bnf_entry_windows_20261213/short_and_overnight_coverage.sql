-- Read-only coverage for late-session entries and explicitly dated exit marks.
with q as materialized (
 select distinct on (date_trunc('minute', poll_ts), instrument_key) session_date, date_trunc('minute',poll_ts at time zone 'Asia/Kolkata') as slot,
        instrument_key,expiry,strike,option_type,
        ask>0 and bid>0 and ask>bid and (market_data_json->>'ask_qty')::numeric>=30 and (ask-bid)/nullif((ask+bid)/2,0) <= 0.03 and (option_greeks_json->>'iv')::numeric > 0 as entry_ok,
        ask>=bid and bid>0 and (option_greeks_json->>'iv')::numeric>0 and (market_data_json->>'bid_qty')::numeric>=30 as exit_ok
 from public.ml_option_chain_snapshots
 where index_key='BNF' and session_date between '2026-12-07' and '2026-12-11'
   and (poll_ts at time zone 'Asia/Kolkata')::time between '09:15' and '15:44:59'
    order by date_trunc('minute', poll_ts), instrument_key, poll_ts desc
), targets as (
 select q.*, h.name, case when h.hold_interval is null then (q.slot::date+1)+time '09:20'
                          else q.slot+h.hold_interval end as exit_slot
 from q cross join (values ('5m',interval '5 minutes'), ('10m',interval '10 minutes'),
                           ('next session 09:20',null::interval)) h(name,hold_interval)
 where q.slot::time >= time '15:30' and (h.hold_interval is not null or q.session_date<'2026-12-11')
)
select a.name,count(*) filter(where a.entry_ok) entry_books,count(*) filter(where a.entry_ok and b.exit_ok) paired_books,
       count(distinct a.session_date) filter(where a.entry_ok and b.exit_ok) independent_days,
       min(a.slot::time) filter(where a.entry_ok and b.exit_ok) first_entry_slot,
       max(a.slot::time) filter(where a.entry_ok and b.exit_ok) last_entry_slot
from targets a left join q b on b.slot=a.exit_slot and b.instrument_key=a.instrument_key
 and b.expiry=a.expiry and b.strike=a.strike and b.option_type=a.option_type
group by a.name order by a.name;
