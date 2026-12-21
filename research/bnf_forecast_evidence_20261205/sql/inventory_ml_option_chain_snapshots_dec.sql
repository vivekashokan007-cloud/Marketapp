-- SELECT-only (summarised result pinned in outputs/ml_option_chain_snapshots_dec_inventory.json)
select session_date::text sd, index_key, expiry, count(*) n, count(distinct poll_ts) polls, count(distinct instrument_key) contracts,
       min(strike) kmin, max(strike) kmax, count(*) filter (where coalesce((option_greeks_json->>'iv')::float,0)>0) iv_pos,
       count(*) filter (where bid>0 and ask>0) two_sided, count(source_received_at) has_recv,
       min(poll_ts)::text first_poll, max(poll_ts)::text last_poll
from ml_option_chain_snapshots
where session_date between '2026-11-25' and '2026-12-04' and expiry like '2026-12%'
group by 1,2,3 order by 1,2,3;
