-- Capture insertion boundary test: JSON string -> text -> PostgreSQL bytea.
--
-- Purpose: prove that the row `BnfSourceUploader.captureRow` builds stores the exact gzip
-- bytes, and that the pre-fix representation (one extra backslash) could not. The defect was
-- invisible to every Kotlin-only assertion because both forms are "valid strings"; it only
-- appears once the bytea input function parses them.
--
-- Everything runs inside ONE transaction and ends with ROLLBACK. It creates nothing outside a
-- scratch schema plus one scratch role, and never touches production. Run it against a LOCAL
-- PostgreSQL only, via tools/storage_capture_bytea_boundary_test.sh.
--
-- The table DDL is copied from the committed migrations (20261126110000 / 20261126111000 /
-- 20261126163000 / 20261126180000 / 20261126181000), so the real CHECK constraints are under test.
--
-- The BEFORE INSERT legacy-compat trigger is a LOCAL RECONSTRUCTION of the already-applied live
-- migration 20261130040538, whose source file is not in this clone. It is reconstructed from the
-- handoff's written specification so installed-b546 pending files keep a covering test. It is
-- NOT the authoritative migration text and must never be applied to production from here.

\set ON_ERROR_STOP on
begin;

create role mr_authenticated nologin;
create schema mr_bytea_boundary;
create schema mr_auth;
set local search_path = mr_bytea_boundary, public;

-- Supabase's auth.uid() reconstructed from a request setting, the same shape PostgREST sets.
create function mr_auth.uid() returns uuid language sql stable as
  $$ select nullif(current_setting('request.jwt.claim.sub', true), '')::uuid $$;

create table mr_market_source_captures (
  capture_id text primary key,
  source text not null,
  endpoint text not null,
  request_params jsonb not null default '{}'::jsonb,
  session_date date,
  instrument_key text,
  contract_expiry date,
  request_started_at timestamptz,
  response_received_at timestamptz not null,
  first_seen_at timestamptz not null default clock_timestamp(),
  http_status integer not null check (http_status between 0 and 599),
  result text not null check (result in ('RECEIVED','HTTP_ERROR','NETWORK_ERROR','INVALID_BODY')),
  record_count integer check (record_count >= 0),
  original_bytes integer check (original_bytes >= 0),
  original_sha256 text check (original_sha256 ~ '^[a-f0-9]{64}$'),
  original_body bytea,
  storage_bucket text,
  storage_object text,
  storage_sha256 text check (storage_sha256 ~ '^[a-f0-9]{64}$'),
  source_time timestamptz,
  notes jsonb not null default '{}'::jsonb,
  body_encoding text not null default 'identity' check (body_encoding in ('identity','gzip')),
  stored_bytes integer check (stored_bytes >= 0),
  owner_id uuid default mr_auth.uid(),
  check (result <> 'RECEIVED' or (http_status = 200 and original_sha256 is not null
    and (original_body is not null or (storage_bucket is not null and storage_object is not null
      and storage_sha256 is not null)))),
  check (storage_bucket is null or storage_bucket = 'mr-private-state'),
  constraint mr_market_capture_body_length_check
    check (original_body is null or
      (stored_bytes = octet_length(original_body) and
        (body_encoding = 'gzip' or original_bytes = stored_bytes))),
  constraint mr_live_capture_compressed_limit
    check (owner_id is null or
      (original_body is null and result <> 'RECEIVED') or
      (original_body is not null and stored_bytes is not null and
       stored_bytes = octet_length(original_body) and stored_bytes between 1 and 4194304))
);

alter table mr_market_source_captures enable row level security;
create policy owner_insert on mr_market_source_captures
  for insert to mr_authenticated with check (owner_id = (select mr_auth.uid()));
create policy owner_verify on mr_market_source_captures
  for select to mr_authenticated using (owner_id = (select mr_auth.uid()));
grant insert, select on mr_market_source_captures to mr_authenticated;
grant usage on schema mr_bytea_boundary, mr_auth to mr_authenticated;

-- LOCAL RECONSTRUCTION of live migration 20261130040538 (see header).
create function mr_capture_legacy_hex_compat() returns trigger
  language plpgsql security invoker set search_path = pg_catalog, pg_temp as $$
declare
  n integer := new.stored_bytes;
  body bytea := new.original_body;
  text_form text;
  decoded bytea;
begin
  if body is null or n is null then return new; end if;
  if n < 20 or n > 4194304 then return new; end if;
  if octet_length(body) <> 2 * n + 2 then return new; end if;
  if substring(body from 1 for 2) <> '\x5c78'::bytea then return new; end if;  -- ASCII "\x"
  text_form := convert_from(substring(body from 3), 'SQL_ASCII');
  if text_form !~ '^[0-9a-f]+$' then return new; end if;
  decoded := decode(text_form, 'hex');
  if octet_length(decoded) <> n then return new; end if;
  if substring(decoded from 1 for 3) <> '\x1f8b08'::bytea then return new; end if;
  new.original_body := decoded;
  return new;
end $$;
create trigger mr_capture_legacy_hex_compat_t before insert on mr_market_source_captures
  for each row execute function mr_capture_legacy_hex_compat();

-- ---------------------------------------------------------------- fixtures
-- One real 60-byte gzip stream of {"status":"success","data":{"pcr":0.87}} (mtime 0).
create view fx as select
  '1f8b08000000000002ffab562a2e492c292d56b2522a2e4d4e4e2d2e56d2514a492c4954b2aa562a482e52b232d0b330afad0500b1512ab728000000'::text as gz_hex,
  '492f0227bd5357177432448fce3d0475b3e4b4f5e9a5f5e4d8868de9f2aa78ce'::text as raw_sha,
  40::int as raw_bytes,
  '11111111-1111-4111-8111-111111111111'::uuid as owner_a,
  '22222222-2222-4222-8222-222222222222'::uuid as owner_b;
grant select on fx to mr_authenticated;

-- `payload(form)` reproduces the ACTUAL wire boundary: a JSON document is serialized, parsed
-- back, the string value read out with ->>, then handed to the bytea input function. jsonb's
-- escaping of a lone backslash is byte-identical to org.json's, which the Kotlin test pins.
create function payload(form text) returns bytea language sql as $$
  select ((jsonb_build_object('original_body', form)::text)::jsonb ->> 'original_body')::bytea
$$;
grant execute on function payload(text) to mr_authenticated;

create function insert_capture(cid text, owner uuid, form text, declared int, ignore_dup boolean
    default false) returns void language plpgsql as $$
begin
  if ignore_dup then
    insert into mr_market_source_captures (capture_id, source, endpoint, response_received_at,
        request_started_at, session_date, http_status, result, original_bytes, original_sha256,
        original_body, body_encoding, stored_bytes, owner_id, notes)
    select cid, 'upstox', 'option/chain', now(), now(), current_date, 200, 'RECEIVED',
        fx.raw_bytes, fx.raw_sha, payload(form), 'gzip', declared, owner,
        jsonb_build_object('url', 'marketradar://capture/boundary')
    from fx on conflict (capture_id) do nothing;
  else
    insert into mr_market_source_captures (capture_id, source, endpoint, response_received_at,
        request_started_at, session_date, http_status, result, original_bytes, original_sha256,
        original_body, body_encoding, stored_bytes, owner_id, notes)
    select cid, 'upstox', 'option/chain', now(), now(), current_date, 200, 'RECEIVED',
        fx.raw_bytes, fx.raw_sha, payload(form), 'gzip', declared, owner,
        jsonb_build_object('url', 'marketradar://capture/boundary')
    from fx;
  end if;
end $$;
grant execute on function insert_capture(text, uuid, text, int, boolean) to mr_authenticated;

create table results (ord serial primary key, outcome text);
create function note(t text) returns void language sql as
  $$ insert into results (outcome) values (t) $$;

create function expect_fail(label text, cid text, owner uuid, form text, declared int)
  returns void language plpgsql as $$
declare state text; msg text;
begin
  begin
    perform insert_capture(cid, owner, form, declared);
  exception when others then
    get stacked diagnostics state = returned_sqlstate, msg = message_text;
    perform note(format('%s -> REJECTED sqlstate=%s (%s)', label, state,
      left(regexp_replace(msg, '\s+', ' ', 'g'), 80)));
    return;
  end;
  raise exception 'EXPECTED FAILURE DID NOT HAPPEN: %', label;
end $$;

-- ---------------------------------------------------------------- 1. canonical (the fix)
do $$
declare gz bytea; stored bytea; n int;
begin
  select decode(gz_hex, 'hex') into gz from fx;
  perform insert_capture('1764000000000_00000000-0000-4000-8000-000000000001',
    (select owner_a from fx), '\x' || (select gz_hex from fx), octet_length(gz));
  select original_body, stored_bytes into stored, n from mr_market_source_captures
    where capture_id like '%000000000001';
  perform note(format('canonical insert: stored=%s declared=%s equals_original_gzip=%s magic_1f8b08=%s',
    octet_length(stored), n, stored = gz, substring(stored from 1 for 3) = '\x1f8b08'::bytea));
  if stored <> gz then raise exception 'canonical bytes differ from the original gzip stream'; end if;
end $$;

-- ---------------------------------------------------------------- 2. pre-fix, trigger absent
-- This is the HTTP 400 observed in the field, and the regression this task fixes.
alter table mr_market_source_captures disable trigger mr_capture_legacy_hex_compat_t;
do $$
declare gz bytea; wire bytea;
begin
  select decode(gz_hex, 'hex') into gz from fx;
  perform expect_fail('pre-fix extra backslash, compat trigger absent',
    '1764000000000_00000000-0000-4000-8000-000000000002', (select owner_a from fx),
    '\\x' || (select gz_hex from fx), octet_length(gz));
  select payload('\\x' || gz_hex) into wire from fx;
  -- `\\x` collapses to one 0x5c byte, then the literal 'x' and 2N hex characters survive as
  -- ASCII, so the stored body is 2N+2 bytes instead of N -- exactly what the length CHECK caught.
  perform note(format('pre-fix escape-format decode: first_byte=%s length=%s expected_2N+2=%s',
    encode(substring(wire from 1 for 1), 'hex'), octet_length(wire), 2 * octet_length(gz) + 2));
end $$;

-- ---------------------------------------------------------------- 3. pre-fix + live trigger
-- Installed b546 and its pending files must keep succeeding.
alter table mr_market_source_captures enable trigger mr_capture_legacy_hex_compat_t;
do $$
declare gz bytea; stored bytea;
begin
  select decode(gz_hex, 'hex') into gz from fx;
  perform insert_capture('1764000000000_00000000-0000-4000-8000-000000000003',
    (select owner_a from fx), '\\x' || (select gz_hex from fx), octet_length(gz));
  select original_body into stored from mr_market_source_captures where capture_id like '%000000000003';
  perform note(format('legacy bytes repaired by live trigger: equals_gzip=%s stored=%s',
    stored = gz, octet_length(stored)));
  if stored <> gz then raise exception 'legacy compat trigger did not restore the gzip stream'; end if;
end $$;

-- ---------------------------------------------------------------- 4. duplicate retry
do $$
declare gz bytea; rows int; same boolean;
begin
  select decode(gz_hex, 'hex') into gz from fx;
  perform insert_capture('1764000000000_00000000-0000-4000-8000-000000000001',
    (select owner_a from fx), '\x' || (select gz_hex from fx), octet_length(gz), true);
  select count(*), bool_and(original_body = gz) into rows, same from mr_market_source_captures
    where capture_id like '%000000000001';
  perform note(format('duplicate retry with ignore-duplicates: rows=%s unchanged=%s', rows, same));
end $$;

-- ---------------------------------------------------------------- 5. failure cases
-- Each must leave NO row. The failure STAGE is reported rather than asserted to be one
-- universal SQLSTATE: malformed canonical hex fails in the bytea input function (22P02) before
-- any CHECK constraint (23514) can run.
do $$
declare gz_hex text; gz bytea;
begin
  select fx.gz_hex, decode(fx.gz_hex, 'hex') into gz_hex, gz from fx;
  perform expect_fail('odd-length canonical hex',
    '1764000000000_00000000-0000-4000-8000-000000000010', (select owner_a from fx),
    '\x' || substring(gz_hex from 1 for 119), 60);
  perform expect_fail('non-hex digit in canonical hex',
    '1764000000000_00000000-0000-4000-8000-000000000011', (select owner_a from fx),
    '\x' || overlay(gz_hex placing 'zz' from 7), 60);
  perform expect_fail('declared size does not match payload',
    '1764000000000_00000000-0000-4000-8000-000000000012', (select owner_a from fx), '\x' || gz_hex, 59);
  perform expect_fail('declared size above the 4 MiB bound',
    '1764000000000_00000000-0000-4000-8000-000000000013', (select owner_a from fx), '\x' || gz_hex, 4194305);
  perform expect_fail('legacy shape whose decoded body is not gzip',
    '1764000000000_00000000-0000-4000-8000-000000000014', (select owner_a from fx),
    '\\x' || repeat('41', 60), 60);
  perform expect_fail('truncated gzip under the legacy shape (size mismatch)',
    '1764000000000_00000000-0000-4000-8000-000000000015', (select owner_a from fx),
    '\\x' || substring(gz_hex from 1 for 100), 60);
  perform note(format('rows stored for any failure case: %s (must be 0)',
    (select count(*) from mr_market_source_captures where capture_id ~ '0000000000001[0-9]$')));
end $$;

-- ---------------------------------------------------------------- 6. cross-owner RLS
-- Executed as the non-superuser grantee under enforced RLS, not from a privileged session.
do $$
declare outcome text := 'FAIL cross-owner insert was ACCEPTED'; visible int;
begin
  set local role mr_authenticated;
  perform set_config('request.jwt.claim.sub', '11111111-1111-4111-8111-111111111111', true);
  begin
    perform insert_capture('1764000000000_00000000-0000-4000-8000-000000000020',
      '22222222-2222-4222-8222-222222222222', '\x' || (select gz_hex from fx), 60);
  exception when others then
    outcome := format('cross-owner insert REJECTED sqlstate=%s', sqlstate);
  end;
  select count(*) into visible from mr_market_source_captures;
  reset role;
  perform note(outcome);
  perform note(format('owner A rows visible under RLS: %s', visible));
end $$;

do $$
declare visible int;
begin
  set local role mr_authenticated;
  perform set_config('request.jwt.claim.sub', '22222222-2222-4222-8222-222222222222', true);
  select count(*) into visible from mr_market_source_captures;
  reset role;
  perform note(format('owner B rows visible under RLS: %s (must be 0)', visible));
end $$;

select lpad(ord::text, 2) || '. ' || outcome as capture_bytea_boundary from results order by ord;

rollback;
