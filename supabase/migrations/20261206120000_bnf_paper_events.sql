-- BNF Paper events (decision | admission | exit_intent | settlement | close) -- OWNER-SCOPED. DRAFT FOR OWNER REVIEW; NOT APPLIED.
-- Replaces the earlier draft that granted anonymous all-row access.
--   * every row belongs to exactly one authenticated account (owner_id = auth.uid(), defaulted server-side);
--   * uniqueness includes the owner:  (owner_id, decision_id, kind)  -> a retried upload upserts the SAME row;
--   * an account can read/insert/update only its own rows; anon has no access at all; nobody can delete;
--   * a stored event is immutable: a retry may re-send identical bytes, but a different payload for the same
--     (decision, kind) is refused, so a replay can never rewrite history;
--   * bounded: decision_id format, kind set and payload size are checked in the database.
-- The app sends the signed-in user's session JWT (AuthAccess); without one the request is anonymous and RLS denies it.
create table if not exists public.bnf_paper_events (
  owner_id           uuid        not null default auth.uid() references auth.users(id) on delete cascade,
  decision_id        text        not null check (decision_id ~ '^bnfd1_[0-9a-f]{24}$'),
  kind               text        not null check (kind in ('decision','admission','exit_intent','settlement','close')),
  payload            jsonb       not null check (octet_length(payload::text) <= 262144),
  client_enqueued_ms bigint      check (client_enqueued_ms is null or client_enqueued_ms > 0),
  received_at        timestamptz not null default now(),
  primary key (owner_id, decision_id, kind)
);
alter table public.bnf_paper_events enable row level security;
alter table public.bnf_paper_events force row level security;
revoke all on public.bnf_paper_events from public, anon, authenticated;
grant select, insert, update on public.bnf_paper_events to authenticated;

create policy bnf_paper_events_owner_select on public.bnf_paper_events for select to authenticated
  using (owner_id = (select auth.uid()));
create policy bnf_paper_events_owner_insert on public.bnf_paper_events for insert to authenticated
  with check (owner_id = (select auth.uid()));
create policy bnf_paper_events_owner_update on public.bnf_paper_events for update to authenticated
  using (owner_id = (select auth.uid())) with check (owner_id = (select auth.uid()));

create or replace function public.bnf_paper_events_immutable() returns trigger
language plpgsql set search_path = '' as $$
begin
  if new.owner_id is distinct from old.owner_id or new.decision_id is distinct from old.decision_id
     or new.kind is distinct from old.kind then
    raise exception 'BNF_EVENT_KEY_IMMUTABLE';
  end if;
  if new.payload is distinct from old.payload then
    raise exception 'BNF_EVENT_PAYLOAD_IMMUTABLE';
  end if;
  return new;                       -- identical replay: harmless
end $$;
create trigger bnf_paper_events_immutable before update on public.bnf_paper_events
  for each row execute function public.bnf_paper_events_immutable();
