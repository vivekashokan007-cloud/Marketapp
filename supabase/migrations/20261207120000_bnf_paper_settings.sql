-- BNF Paper owner SETTINGS + Paper account -- OWNER-SCOPED, latest-wins, never rolled back. DRAFT FOR OWNER REVIEW; NOT APPLIED.
-- The phone keeps a cache; this row is the owner's current record, so a reinstall restores limits and the Paper account.
--   * exactly one row per authenticated account (owner_id = auth.uid(), defaulted server-side);
--   * an account reads/inserts/updates only its own row; anon has no access; nobody can delete;
--   * `updated_ms` is the owner's own save time: an UPDATE with an OLDER updated_ms is refused (BNF_SETTINGS_STALE), so a stale device
--     or a replayed request can never roll the owner's current limits back;
--   * bounded: payload is a JSON object <= 64 KiB. The app uploads a WHITELIST of keys (no tokens, no broker credentials, no URLs).
create table if not exists public.bnf_paper_settings (
  owner_id    uuid        primary key default auth.uid() references auth.users(id) on delete cascade,
  payload     jsonb       not null check (jsonb_typeof(payload) = 'object' and octet_length(payload::text) <= 65536),
  updated_ms  bigint      not null check (updated_ms > 0),
  received_at timestamptz not null default now()
);
alter table public.bnf_paper_settings enable row level security;
alter table public.bnf_paper_settings force row level security;
revoke all on public.bnf_paper_settings from public, anon, authenticated;
grant select, insert, update on public.bnf_paper_settings to authenticated;

create policy bnf_paper_settings_owner_select on public.bnf_paper_settings for select to authenticated
  using (owner_id = (select auth.uid()));
create policy bnf_paper_settings_owner_insert on public.bnf_paper_settings for insert to authenticated
  with check (owner_id = (select auth.uid()));
create policy bnf_paper_settings_owner_update on public.bnf_paper_settings for update to authenticated
  using (owner_id = (select auth.uid())) with check (owner_id = (select auth.uid()));

create or replace function public.bnf_paper_settings_monotonic() returns trigger
language plpgsql set search_path = '' as $$
begin
  if new.owner_id is distinct from old.owner_id then
    raise exception 'BNF_SETTINGS_OWNER_IMMUTABLE';
  end if;
  if new.updated_ms < old.updated_ms then
    raise exception 'BNF_SETTINGS_STALE';
  end if;
  if new.updated_ms = old.updated_ms and new.payload is distinct from old.payload then
    raise exception 'BNF_SETTINGS_SAME_TIME_DIFFERENT_PAYLOAD';
  end if;
  new.received_at := now();
  return new;
end $$;
create trigger bnf_paper_settings_monotonic before update on public.bnf_paper_settings
  for each row execute function public.bnf_paper_settings_monotonic();
