-- A client-generated entry identifier gives a retry the same database identity.
-- NULL keeps the existing identity and insert behavior for every other trade.
alter table public.trades_v2 add column if not exists manual_entry_uid uuid;

create unique index if not exists trades_v2_manual_entry_uid_uq
    on public.trades_v2 (manual_entry_uid);

notify pgrst, 'reload schema';
