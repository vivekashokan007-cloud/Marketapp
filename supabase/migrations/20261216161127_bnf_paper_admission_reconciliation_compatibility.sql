set local lock_timeout = '8s';
-- REVIEW DRAFT ONLY. Do not deploy until an isolated PostgreSQL/PostgREST
-- concurrency, upgrade, owner-isolation and rollback suite passes. Requires
-- the existing BNF Paper events and atomic-admission migrations.
-- ABSENT_EXPIRED must create a durable tombstone under the admission lock:
-- a matching request delayed in transport must not commit after the lookup.
create table if not exists public.bnf_paper_admission_tombstones (
    owner_id uuid not null references auth.users(id) on delete cascade,
    operation_id text not null check (char_length(operation_id) between 8 and 80),
    decision_id text not null check (decision_id ~ '^bnfd1_[0-9a-f]{24}$'),
    created_at timestamptz not null default now(),
    primary key (owner_id, operation_id)
);
alter table public.bnf_paper_admission_tombstones enable row level security;
revoke all on public.bnf_paper_admission_tombstones from public, anon, authenticated;

create or replace function public.bnf_reconcile_admission(p_decision_id text, p_operation_id text, p_event jsonb)
returns jsonb language plpgsql volatile security definer set search_path = '' as $$
declare
  v_owner uuid := auth.uid();
  v_res public.bnf_paper_reservations;
  v_tomb public.bnf_paper_admission_tombstones;
  v_stored jsonb;
  v_close jsonb;
  v_exp bigint;
begin
  if v_owner is null then raise exception 'BNF_AUTH_REQUIRED'; end if;
  if p_decision_id is null or p_decision_id !~ '^bnfd1_[0-9a-f]{24}$' then raise exception 'BNF_DECISION_ID_INVALID'; end if;
  if p_operation_id is null or char_length(p_operation_id) not between 8 and 80 then raise exception 'BNF_OPERATION_ID_INVALID'; end if;
  if jsonb_typeof(p_event) is distinct from 'object' or octet_length(p_event::text) > 262144
     or p_event -> 'admission' ->> 'admission_id' is distinct from p_operation_id
     or p_event -> 'admission' ->> 'entry_decision_id' is distinct from p_decision_id then
    raise exception 'BNF_RECOVERY_EVENT_INVALID';
  end if;
  begin
    if (p_event -> 'admission' -> 'request' ->> 'expires_ms') !~ '^[0-9]{1,18}$' then raise exception 'invalid expiry'; end if;
    v_exp := (p_event -> 'admission' -> 'request' ->> 'expires_ms')::bigint;
  exception when others then
    raise exception 'BNF_RECOVERY_EXPIRY_INVALID';
  end;
  if v_exp is null or v_exp <= 0 then raise exception 'BNF_RECOVERY_EXPIRY_INVALID'; end if;
  -- PostgREST uses READ COMMITTED: statements following a waited lock must see
  -- the transaction that committed while waiting. Reject other isolation modes.
  if current_setting('transaction_isolation') <> 'read committed' then raise exception 'BNF_RECOVERY_ISOLATION_UNSUPPORTED'; end if;
  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('bnf_paper:' || v_owner::text, 0));
  select * into v_res from public.bnf_paper_reservations where owner_id = v_owner and operation_id = p_operation_id;
  if found then
    if v_res.decision_id <> p_decision_id then
      return jsonb_build_object('status','CONFLICT','decision_id',p_decision_id,'operation_id',p_operation_id);
    end if;
    select e.payload into v_stored from public.bnf_paper_events e
      where e.owner_id = v_owner and e.decision_id = p_decision_id and e.kind = 'admission';
    if v_stored is distinct from p_event then
      return jsonb_build_object('status','CONFLICT','decision_id',p_decision_id,'operation_id',p_operation_id);
    end if;
    if v_res.status = 'RELEASED' then
      select e.payload into v_close from public.bnf_paper_events e
       where e.owner_id = v_owner and e.decision_id = p_decision_id and e.kind = 'close';
      if v_close is null or v_close -> 'close' ->> 'close_id' is distinct from v_res.close_id then
        return jsonb_build_object('status','CONFLICT','decision_id',p_decision_id,'operation_id',p_operation_id);
      end if;
      return jsonb_build_object('status','RELEASED_IDENTICAL','decision_id',p_decision_id,'operation_id',p_operation_id,'close',v_close);
    end if;
    return jsonb_build_object('status','RESERVED_IDENTICAL','decision_id',p_decision_id,'operation_id',p_operation_id);
  end if;
  if exists (select 1 from public.bnf_paper_reservations where owner_id = v_owner and decision_id = p_decision_id) then
    return jsonb_build_object('status','CONFLICT','decision_id',p_decision_id,'operation_id',p_operation_id);
  end if;
  select * into v_tomb from public.bnf_paper_admission_tombstones where owner_id = v_owner and operation_id = p_operation_id;
  if found then
    return jsonb_build_object('status',case when v_tomb.decision_id = p_decision_id then 'ABSENT_EXPIRED' else 'CONFLICT' end,
                              'decision_id',p_decision_id,'operation_id',p_operation_id);
  end if;
  if floor(extract(epoch from clock_timestamp()) * 1000) <= v_exp then
    return jsonb_build_object('status','NOT_EXPIRED','decision_id',p_decision_id,'operation_id',p_operation_id);
  end if;
  insert into public.bnf_paper_admission_tombstones(owner_id, operation_id, decision_id) values (v_owner, p_operation_id, p_decision_id);
  return jsonb_build_object('status','ABSENT_EXPIRED','decision_id',p_decision_id,'operation_id',p_operation_id);
end $$;
revoke all on function public.bnf_reconcile_admission(text, text, jsonb) from public, anon, authenticated;
grant execute on function public.bnf_reconcile_admission(text, text, jsonb) to authenticated;

-- A close already in progress must serialize with reconciliation as well as
-- admission. The event insert and reservation release remain one transaction.
-- Preserve the existing trigger and its ACL; CREATE OR REPLACE retains grants.
create or replace function public.bnf_paper_release_on_close() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
  if new.kind = 'close' then
    perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('bnf_paper:' || new.owner_id::text, 0));
    update public.bnf_paper_reservations
       set status = 'RELEASED', released_at = now(), close_id = new.payload -> 'close' ->> 'close_id'
     where owner_id = new.owner_id and decision_id = new.decision_id and status = 'RESERVED';
  end if;
  return null;
end $$;

-- Additive upgrade: both current and reconciled clients may create valid
-- reservations. Both share expiry, owner, capital and tombstone checks.
-- The existing argument p_allow_new is retained for CREATE OR REPLACE
-- compatibility: FALSE identifies a legacy caller, not a creation ban.
-- A legacy client cannot interpret RELEASED as safe to reopen. Its existing
-- restore protocol is still needed; complete migration to reconciled recovery
-- requires the reviewed phone build. The helper is private.
create or replace function public.bnf_admit_protocol(p_decision_id text, p_operation_id text, p_event jsonb, p_allow_new boolean)
returns jsonb language plpgsql security definer set search_path = '' as $$
declare
  v_owner uuid := auth.uid();
  v_acct public.bnf_paper_account;
  v_res public.bnf_paper_reservations;
  v_need numeric; v_worst numeric; v_held numeric; v_worst_open numeric; v_adm jsonb; v_pnl numeric; v_avail numeric; v_stored jsonb; v_exp bigint;
begin
  if v_owner is null then raise exception 'BNF_AUTH_REQUIRED'; end if;
  if p_decision_id is null or p_decision_id !~ '^bnfd1_[0-9a-f]{24}$' then raise exception 'BNF_DECISION_ID_INVALID'; end if;
  if p_operation_id is null or char_length(p_operation_id) not between 8 and 80 then raise exception 'BNF_OPERATION_ID_INVALID'; end if;
  if jsonb_typeof(p_event) is distinct from 'object' or octet_length(p_event::text) > 262144 then raise exception 'BNF_EVENT_INVALID'; end if;
  if current_setting('transaction_isolation') <> 'read committed' then raise exception 'BNF_ADMISSION_ISOLATION_UNSUPPORTED'; end if;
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
      if not p_allow_new and v_res.status = 'RELEASED' then
        -- Legacy clients cannot verify the sealed close through reconciliation.
        -- Do not tell them to reopen it; their normal restore still reads it.
        return jsonb_build_object('status','REJECTED','reason','LEGACY_PROTOCOL_RELEASED_RESTORE_REQUIRED');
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
  -- Tombstones and admission share the owner lock; delayed old requests cannot open a cancelled operation.
  if exists (select 1 from public.bnf_paper_admission_tombstones where owner_id = v_owner and operation_id = p_operation_id) then
    return jsonb_build_object('status', 'REJECTED', 'reason', 'ADMISSION_OPERATION_CANCELLED');
  end if;
  -- Legacy and reconciled admissions both remain available. The installed
  -- client's recovery limitation is tracked separately from creation rights.
  if exists (select 1 from public.bnf_paper_events where owner_id = v_owner and decision_id = p_decision_id and kind = 'admission') then
    return jsonb_build_object('status','CONFLICT','reason','ADMISSION_EVENT_WITHOUT_RESERVATION_REQUIRES_RESTORE');
  end if;
  if not exists (select 1 from public.bnf_paper_events where owner_id = v_owner and decision_id = p_decision_id and kind = 'decision') then
    return jsonb_build_object('status', 'REJECTED', 'reason', 'DECISION_EVENT_NOT_UPLOADED');   -- ordering: the recommendation arrives first
  end if;
  v_adm := p_event -> 'admission';
  if jsonb_typeof(v_adm) is distinct from 'object' then
    return jsonb_build_object('status', 'REJECTED', 'reason', 'ADMISSION_RECORD_NOT_IN_EVENT');
  end if;
  if v_adm ->> 'admission_id' is distinct from p_operation_id
     or v_adm ->> 'entry_decision_id' is distinct from p_decision_id then
    return jsonb_build_object('status','REJECTED','reason','ADMISSION_IDENTITY_INVALID');
  end if;
  begin
    v_need := (v_adm -> 'economics' ->> 'affordability_capital_rupees')::numeric;
    v_worst := abs((v_adm -> 'economics' ->> 'worst_case_loss_rupees')::numeric);      -- the app records a loss as a NEGATIVE number; exposure is its magnitude
  exception when others then
    return jsonb_build_object('status', 'REJECTED', 'reason', 'ADMISSION_ECONOMICS_INVALID');
  end;
  if v_need is null or v_worst is null or v_need < 0 or v_worst < 0
     or v_need::text in ('NaN','Infinity','-Infinity') or v_worst::text in ('NaN','Infinity','-Infinity') then
    return jsonb_build_object('status', 'REJECTED', 'reason', 'ADMISSION_ECONOMICS_MISSING');
  end if;
  -- A request carries its own expiry (sealed in the admission evidence). The SERVER's clock decides: an expired request can never commit, so a
  -- phone that waited out the expiry (plus skew) may safely conclude "not committed". Replays of an already-committed admission are answered
  -- above and are NOT subject to this check (recovery after a lost response may come late).
  begin
    if (v_adm -> 'request' ->> 'expires_ms') !~ '^[0-9]{1,18}$' then raise exception 'invalid expiry'; end if;
    v_exp := (v_adm -> 'request' ->> 'expires_ms')::bigint;
  exception when others then
    return jsonb_build_object('status', 'REJECTED', 'reason', 'ADMISSION_REQUEST_INVALID');
  end;
  if v_exp is null or v_exp <= 0 then
    return jsonb_build_object('status','REJECTED','reason','ADMISSION_REQUEST_INVALID');
  end if;
  if floor(extract(epoch from clock_timestamp()) * 1000) > v_exp then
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
revoke all on function public.bnf_admit_protocol(text, text, jsonb, boolean) from public, anon, authenticated;

create or replace function public.bnf_admit(p_decision_id text, p_operation_id text, p_event jsonb)
returns jsonb language sql volatile security definer set search_path = '' as $$
  select public.bnf_admit_protocol(p_decision_id, p_operation_id, p_event, false)
$$;
revoke all on function public.bnf_admit(text, text, jsonb) from public, anon, authenticated;
grant execute on function public.bnf_admit(text, text, jsonb) to authenticated;

create or replace function public.bnf_admit_reconciled(p_decision_id text, p_operation_id text, p_event jsonb)
returns jsonb language sql volatile security definer set search_path = '' as $$
  select public.bnf_admit_protocol(p_decision_id, p_operation_id, p_event, true)
$$;
revoke all on function public.bnf_admit_reconciled(text, text, jsonb) from public, anon, authenticated;
grant execute on function public.bnf_admit_reconciled(text, text, jsonb) to authenticated;

notify pgrst, 'reload schema';
