-- SELECT-only aggregate inventory (summarised result pinned in outputs/inventory_20261205.json)
select (response_received_at at time zone 'Asia/Kolkata')::date d, endpoint, count(*) n, count(original_body) n_inline_body,
       sum(original_bytes) original_bytes, sum(octet_length(original_body)) stored_bytes,
       count(distinct contract_expiry) n_expiries, min(contract_expiry) min_expiry, max(contract_expiry) max_expiry
from mr_market_source_captures
where endpoint in ('/v2/option/chain','/v3/market-quote/option-greek') and response_received_at >= '2026-11-26'
group by 1,2 order by 1,2;
