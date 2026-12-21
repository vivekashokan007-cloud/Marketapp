-- BNF Paper: atomic, cross-device admission + commit-safe sync (review 2026-12-07 "finish" assignment). DRAFT: NOT applied to production.
-- Depends on 20261206120000_bnf_paper_events.sql. All objects are owner-scoped (auth.uid()).
--
--  1. Commit-safe sync cursor. `txid` records the writing transaction; bnf_sync_cursor() returns the snapshot xmin: every transaction with a
--     smaller id has finished, so a reader that stores that value and next time reads `txid >= cursor` can NEVER skip a row whose
--     transaction began earlier but committed later (the failure of a "last seen sequence/created_at" watermark). Re-reading rows is
--     harmless: events are immutable and applying them is idempotent.
--  2. bnf_paper_account (owner funds + optional portfolio worst-case limit) and bnf_paper_reservations (capital held by an admitted,
--     not-yet-closed position). bnf_admit() takes a per-owner advisory lock, checks capital/exposure against ALL of the owner's
--     reservations from every device, and inserts the admission event + reservation in ONE transaction: two devices can never spend the same
--     free capital, whatever order their transactions commit in.
--  3. Idempotent operation ids: the admission operation id is the sealed admission_id. Replays return ALREADY_ADMITTED; the same decision with
--     a different operation is an explicit CONFLICT; lost responses are resolved by reading bnf_paper_reservations by operation_id.
--  4. Event ordering is enforced: an admission requires its decision event, and exit_intent/settlement/close require the admission.
--     A close releases the reservation exactly once.
-- Rollback: see supabase/migrations/rollback/20261208090000_bnf_paper_atomic_admission_down.sql (drops only what this file adds).

alter table public.bnf_paper_events add column if not exists txid bigint not null default txid_current();
create index if not exists bnf_paper_events_owner_txid on public.bnf_paper_events (owner_id, txid);

create or replace function public.bnf_sync_cursor() returns bigint
language sql stable security invoker set search_path = '' as $$
  select txid_snapshot_xmin(txid_current_snapshot())
$$;
revoke all on function public.bnf_sync_cursor() from public, anon;
grant execute on function public.bnf_sync_cursor() to authenticated;

-- ------------------------------------------------------------------------------------------------------------------ account
create table if not exists public.bnf_paper_account (
  owner_id                   uuid        primary key default auth.uid() references auth.users(id) on delete cascade,
  balance_rupees             numeric     not null check (balance_rupees >= 0),   -- the owner's stated balance AT as_of_ms (same meaning as the phone's paper_account)
  as_of_ms                   bigint      not null check (as_of_ms >= 0),         -- realized P&L of closes strictly AFTER this is added server-side
  max_open_worst_case_rupees numeric     check (max_open_worst_case_rupees is null or max_open_worst_case_rupees >= 0),
  source                     text        not null default 'OWNER_CONFIGURED_PAPER_ACCOUNT' check (char_length(source) <= 80),
  updated_ms                 bigint      not null check (updated_ms > 0),
  received_at                timestamptz not null default now()
);
alter table public.bnf_paper_account enable row level security;
revoke all on public.bnf_paper_account from public, anon, authenticated;
grant select on public.bnf_paper_account to authenticated;
create policy bnf_paper_account_owner_select on public.bnf_paper_account for select to authenticated
  using (owner_id = (select auth.uid()));

create or replace function public.bnf_set_account(p_balance numeric, p_as_of_ms bigint, p_max_worst_case numeric, p_updated_ms bigint, p_source text default null)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare v_owner uuid := auth.uid(); v_old public.bnf_paper_account;
begin
  if v_owner is null then raise exception 'BNF_AUTH_REQUIRED'; end if;
  perform pg_advisory_xact_lock(hashtextextended('bnf_paper:' || v_owner::text, 0));
  select * into v_old from public.bnf_paper_account where owner_id = v_owner;
  if found and p_updated_ms < v_old.updated_ms then
    return jsonb_build_object('status', 'STALE_IGNORED', 'updated_ms', v_old.updated_ms);   -- an older device cannot overwrite a newer save
  end if;
  insert into public.bnf_paper_account(owner_id, balance_rupees, as_of_ms, max_open_worst_case_rupees, source, updated_ms)
  values (v_owner, p_balance, p_as_of_ms, p_max_worst_case, coalesce(p_source, 'OWNER_CONFIGURED_PAPER_ACCOUNT'), p_updated_ms)
  on conflict (owner_id) do update set balance_rupees = excluded.balance_rupees, as_of_ms = excluded.as_of_ms,
        max_open_worst_case_rupees = excluded.max_open_worst_case_rupees, source = excluded.source, updated_ms = excluded.updated_ms, received_at = now();
  return jsonb_build_object('status', 'OK', 'updated_ms', p_updated_ms);
end $$;
revoke all on function public.bnf_set_account(numeric, bigint, numeric, bigint, text) from public, anon;
grant execute on function public.bnf_set_account(numeric, bigint, numeric, bigint, text) to authenticated;

-- ------------------------------------------------------------------------------------------------------------------ reservations
create table if not exists public.bnf_paper_reservations (
  owner_id        uuid        not null default auth.uid() references auth.users(id) on delete cascade,
  decision_id     text        not null check (decision_id ~ '^bnfd1_[0-9a-f]{24}$'),
  operation_id    text        not null check (char_length(operation_id) between 8 and 80),
  reserved_rupees numeric     not null check (reserved_rupees >= 0),
  worst_case_rupees numeric   not null check (worst_case_rupees >= 0),
  status          text        not null default 'RESERVED' check (status in ('RESERVED', 'RELEASED')),
  admitted_at     timestamptz not null default now(),
  released_at     timestamptz,
  close_id        text,
  primary key (owner_id, decision_id),
  unique (owner_id, operation_id)
);
alter table public.bnf_paper_reservations enable row level security;
revoke all on public.bnf_paper_reservations from public, anon, authenticated;
grant select on public.bnf_paper_reservations to authenticated;          -- read-only for the app: only bnf_admit()/the close trigger write
create policy bnf_paper_reservations_owner_select on public.bnf_paper_reservations for select to authenticated
  using (owner_id = (select auth.uid()));

-- ------------------------------------------------------------------------------------------------------------------ event guards
-- An admission may only arrive through bnf_admit(); a direct write is refused by RLS. The table owner (the function owner) is exempt
-- from RLS, which is why FORCE is turned off for this table: end-user roles remain fully bound by the policies.
alter table public.bnf_paper_events no force row level security;
drop policy if exists bnf_paper_events_owner_insert on public.bnf_paper_events;
drop policy if exists bnf_paper_events_owner_update on public.bnf_paper_events;
create policy bnf_paper_events_owner_insert on public.bnf_paper_events for insert to authenticated
  with check (owner_id = (select auth.uid()) and kind <> 'admission');
create policy bnf_paper_events_owner_update on public.bnf_paper_events for update to authenticated
  using (owner_id = (select auth.uid()) and kind <> 'admission') with check (owner_id = (select auth.uid()) and kind <> 'admission');

create or replace function public.bnf_paper_events_order() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
  -- integrity: a lifecycle event names the plan it belongs to, and it must be the decision it is filed under
  if new.kind in ('exit_intent', 'settlement', 'close') and (new.payload ->> 'plan_id') is distinct from new.decision_id then
    raise exception 'BNF_EVENT_PLAN_MISMATCH:%', upper(new.kind);
  end if;
  if new.kind in ('exit_intent', 'settlement', 'close')
     and not exists (select 1 from public.bnf_paper_events e
                     where e.owner_id = new.owner_id and e.decision_id = new.decision_id and e.kind = 'admission') then
    raise exception 'BNF_EVENT_ORDER:ADMISSION_REQUIRED_BEFORE_%', upper(new.kind);
  end if;
  return new;
end $$;
drop trigger if exists bnf_paper_events_order on public.bnf_paper_events;
create trigger bnf_paper_events_order before insert on public.bnf_paper_events for each row execute function public.bnf_paper_events_order();

-- A confirmed close releases the reservation exactly once (the WHERE makes the second delivery a no-op).
create or replace function public.bnf_paper_release_on_close() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
  if new.kind = 'close' then
    update public.bnf_paper_reservations
       set status = 'RELEASED', released_at = now(), close_id = new.payload -> 'close' ->> 'close_id'
     where owner_id = new.owner_id and decision_id = new.decision_id and status = 'RESERVED';
  end if;
  return null;
end $$;
drop trigger if exists bnf_paper_release_on_close on public.bnf_paper_events;
create trigger bnf_paper_release_on_close after insert on public.bnf_paper_events for each row execute function public.bnf_paper_release_on_close();

-- ------------------------------------------------------------------------------------------------------------------ the atomic admission
create or replace function public.bnf_admit(p_decision_id text, p_operation_id text, p_event jsonb)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare
  v_owner uuid := auth.uid();
  v_acct public.bnf_paper_account;
  v_res public.bnf_paper_reservations;
  v_need numeric; v_worst numeric; v_held numeric; v_worst_open numeric; v_adm jsonb; v_pnl numeric; v_avail numeric; v_stored jsonb; v_exp bigint;
begin
  if v_owner is null then raise exception 'BNF_AUTH_REQUIRED'; end if;
  if p_decision_id !~ '^bnfd1_[0-9a-f]{24}$' then raise exception 'BNF_DECISION_ID_INVALID'; end if;
  if p_operation_id is null or char_length(p_operation_id) not between 8 and 80 then raise exception 'BNF_OPERATION_ID_INVALID'; end if;
  if jsonb_typeof(p_event) is distinct from 'object' or octet_length(p_event::text) > 262144 then raise exception 'BNF_EVENT_INVALID'; end if;
  perform pg_advisory_xact_lock(hashtextextended('bnf_paper:' || v_owner::text, 0));     -- serialises every admission/close of this owner

  select * into v_res from public.bnf_paper_reservations where owner_id = v_owner and operation_id = p_operation_id;
  if found then
    if v_res.decision_id = p_decision_id then
      -- A replay is idempotent ONLY for the SAME immutable evidence. Same ids with a changed fill, quantity, fee or any other field is not a
      -- retry: it is refused as a visible conflict and the original reservation and admission event are left exactly as they were.
      select e.payload into v_stored from public.bnf_paper_events e
       where e.owner_id = v_owner and e.decision_id = p_decision_id and e.kind = 'admission';
      if v_stored is distinct from p_event then
        return jsonb_build_object('status', 'CONFLICT', 'reason', 'ADMISSION_EVIDENCE_CHANGED_UNDER_SAME_OPERATION',
                                  'decision_id', v_res.decision_id, 'operation_id', v_res.operation_id);
      end if;
      return jsonb_build_object('status', 'ALREADY_ADMITTED', 'decision_id', v_res.decision_id, 'operation_id', v_res.operation_id,
                                'reservation_status', v_res.status);
    end if;
    return jsonb_build_object('status', 'CONFLICT', 'reason', 'OPERATION_ID_REUSED_FOR_ANOTHER_DECISION');
  end if;
  select * into v_res from public.bnf_paper_reservations where owner_id = v_owner and decision_id = p_decision_id;
  if found then
    return jsonb_build_object('status', 'CONFLICT', 'reason', 'DECISION_ALREADY_ADMITTED_BY_ANOTHER_OPERATION', 'operation_id', v_res.operation_id);
  end if;
  if not exists (select 1 from public.bnf_paper_events where owner_id = v_owner and decision_id = p_decision_id and kind = 'decision') then
    return jsonb_build_object('status', 'REJECTED', 'reason', 'DECISION_EVENT_NOT_UPLOADED');   -- ordering: the recommendation arrives first
  end if;
  v_adm := p_event -> 'admission';
  if jsonb_typeof(v_adm) is distinct from 'object' then
    return jsonb_build_object('status', 'REJECTED', 'reason', 'ADMISSION_RECORD_NOT_IN_EVENT');
  end if;
  begin
    v_need := (v_adm -> 'economics' ->> 'affordability_capital_rupees')::numeric;
    v_worst := abs((v_adm -> 'economics' ->> 'worst_case_loss_rupees')::numeric);      -- the app records a loss as a NEGATIVE number; exposure is its magnitude
  exception when others then
    return jsonb_build_object('status', 'REJECTED', 'reason', 'ADMISSION_ECONOMICS_INVALID');
  end;
  if v_need is null or v_worst is null or v_need < 0 or v_worst < 0 then
    return jsonb_build_object('status', 'REJECTED', 'reason', 'ADMISSION_ECONOMICS_MISSING');
  end if;
  -- A request carries its own expiry (sealed in the admission evidence). The SERVER's clock decides: an expired request can never commit, so a
  -- phone that waited out the expiry (plus skew) may safely conclude "not committed". Replays of an already-committed admission are answered
  -- above and are NOT subject to this check (recovery after a lost response may come late).
  begin
    v_exp := (v_adm -> 'request' ->> 'expires_ms')::bigint;
  exception when others then
    return jsonb_build_object('status', 'REJECTED', 'reason', 'ADMISSION_REQUEST_INVALID');
  end;
  if v_exp is not null and floor(extract(epoch from clock_timestamp()) * 1000) > v_exp then
    return jsonb_build_object('status', 'REJECTED', 'reason', 'ADMISSION_REQUEST_EXPIRED', 'expires_ms', v_exp);
  end if;
  select * into v_acct from public.bnf_paper_account where owner_id = v_owner;
  if not found then
    return jsonb_build_object('status', 'REJECTED', 'reason', 'PAPER_ACCOUNT_NOT_SET');
  end if;
  select coalesce(sum(reserved_rupees), 0), coalesce(sum(worst_case_rupees), 0) into v_held, v_worst_open
    from public.bnf_paper_reservations where owner_id = v_owner and status = 'RESERVED';
  -- available = stated balance + realized net P&L of every close after as_of_ms (unknown/absent net adds nothing), exactly as on the phone
  select coalesce(sum((e.payload -> 'close' ->> 'net_rupees')::numeric), 0) into v_pnl
    from public.bnf_paper_events e
   where e.owner_id = v_owner and e.kind = 'close'
     and (e.payload -> 'close' ->> 'net_rupees') ~ '^-?[0-9]+(\.[0-9]+)?([eE][-+]?[0-9]+)?$'
     and (e.payload -> 'close' ->> 'closed_ms') ~ '^[0-9]+$' and (e.payload -> 'close' ->> 'closed_ms')::bigint > v_acct.as_of_ms;
  v_avail := v_acct.balance_rupees + v_pnl;
  if v_need > v_avail - v_held + 1e-9 then
    return jsonb_build_object('status', 'REJECTED', 'reason', 'INSUFFICIENT_AVAILABLE_CAPITAL', 'need_rupees', v_need,
                              'available_rupees', v_avail, 'reserved_rupees', v_held);
  end if;
  if v_acct.max_open_worst_case_rupees is not null and v_worst_open + v_worst > v_acct.max_open_worst_case_rupees + 1e-9 then
    return jsonb_build_object('status', 'REJECTED', 'reason', 'PORTFOLIO_WORST_CASE_EXCEEDED', 'worst_case_rupees', v_worst,
                              'open_worst_case_rupees', v_worst_open, 'limit_rupees', v_acct.max_open_worst_case_rupees);
  end if;
  insert into public.bnf_paper_reservations(owner_id, decision_id, operation_id, reserved_rupees, worst_case_rupees)
  values (v_owner, p_decision_id, p_operation_id, v_need, v_worst);
  insert into public.bnf_paper_events(owner_id, decision_id, kind, payload)
  values (v_owner, p_decision_id, 'admission', p_event)
  on conflict (owner_id, decision_id, kind) do nothing;                              -- a pre-existing identical admission row is kept
  return jsonb_build_object('status', 'ADMITTED', 'decision_id', p_decision_id, 'operation_id', p_operation_id,
                            'reserved_rupees', v_need, 'free_rupees_after', v_avail - v_held - v_need);
end $$;
revoke all on function public.bnf_admit(text, text, jsonb) from public, anon;
grant execute on function public.bnf_admit(text, text, jsonb) to authenticated;
