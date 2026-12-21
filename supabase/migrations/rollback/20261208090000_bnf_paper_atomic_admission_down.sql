-- Rollback for 20261208090000_bnf_paper_atomic_admission.sql. Drops ONLY what that migration added and restores the previous event policies.
-- bnf_paper_events rows are never deleted or altered (the immutable event log is the source of truth). Reservations/account are derived state
-- and are dropped; after a rollback admissions are written by the app directly again, as before.
-- Take a readback first:  select count(*) from public.bnf_paper_events;  select count(*) from public.bnf_paper_reservations;
drop trigger if exists bnf_paper_release_on_close on public.bnf_paper_events;
drop trigger if exists bnf_paper_events_order on public.bnf_paper_events;
drop function if exists public.bnf_paper_release_on_close();
drop function if exists public.bnf_paper_events_order();
drop function if exists public.bnf_admit(text, text, jsonb);
drop function if exists public.bnf_set_account(numeric, bigint, numeric, bigint, text);
drop function if exists public.bnf_sync_cursor();
drop table if exists public.bnf_paper_reservations;
drop table if exists public.bnf_paper_account;
drop policy if exists bnf_paper_events_owner_insert on public.bnf_paper_events;
drop policy if exists bnf_paper_events_owner_update on public.bnf_paper_events;
create policy bnf_paper_events_owner_insert on public.bnf_paper_events for insert to authenticated with check (owner_id = (select auth.uid()));
create policy bnf_paper_events_owner_update on public.bnf_paper_events for update to authenticated
  using (owner_id = (select auth.uid())) with check (owner_id = (select auth.uid()));
alter table public.bnf_paper_events force row level security;
drop index if exists public.bnf_paper_events_owner_txid;
alter table public.bnf_paper_events drop column if exists txid;
