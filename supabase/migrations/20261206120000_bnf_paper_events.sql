-- BNF Paper events (decision | admission | exit_intent | close). DRAFT FOR OWNER REVIEW: NOT APPLIED to any database.
-- Idempotent sink for the on-device outbox: one row per (decision_id, kind); a retried upload upserts the same row.
create table if not exists public.bnf_paper_events (
  decision_id        text        not null,
  kind               text        not null check (kind in ('decision','admission','exit_intent','close')),
  payload            jsonb       not null,
  client_enqueued_ms bigint,
  received_at        timestamptz not null default now(),
  primary key (decision_id, kind)
);
alter table public.bnf_paper_events enable row level security;
-- Mirror the access pattern of the existing paper tables (anon key from the app). Review before applying.
create policy bnf_paper_events_anon_rw on public.bnf_paper_events for all to anon using (true) with check (true);
