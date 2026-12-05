-- SELECT-only. Run against the Supabase project holding mr_market_source_captures (read-only role preferred).
-- Credentials: supply via the client's own env/config (e.g. SUPABASE_ACCESS_TOKEN for the MCP/CLI); never commit them.
-- Output rows feed tools/pull_raw.py (expects keys capture_id, endpoint, body_encoding, original_sha256, original_bytes, b64, ...).
select capture_id, endpoint, body_encoding, original_sha256, original_bytes, contract_expiry::text contract_expiry,
       request_started_at::text request_started_at, response_received_at::text response_received_at,
       encode(original_body,'base64') b64
from mr_market_source_captures
where endpoint='/v2/option/chain' and contract_expiry='2026-12-29'
  and (response_received_at at time zone 'Asia/Kolkata')::date='2026-12-02' and original_body is not null
order by response_received_at;
