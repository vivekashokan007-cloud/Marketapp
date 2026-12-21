-- Trusted gross extrema can contain fractional rupees, as peak_pnl already does.
-- Preserve existing integer values exactly and allow durable pending closes to retry.
set lock_timeout = '5s';
alter table public.trades_v2
    alter column trough_pnl type numeric using trough_pnl::numeric;
