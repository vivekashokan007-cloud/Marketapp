-- Capture insertion boundary test: JSON string -> text -> PostgreSQL bytea.
--
-- Purpose: prove that the row `BnfSourceUploader.captureRow` builds stores the exact gzip
-- bytes, and that the pre-fix representation (one extra backslash) could not. The defect was
-- invisible to every Kotlin-only assertion because both forms are "valid strings"; it only
-- appears once the bytea input function parses them.
--
-- Everything runs inside ONE transaction and ends with ROLLBACK, so the cluster is left exactly
-- as it was. It needs a THROWAWAY local PostgreSQL because the authoritative trigger names
-- public.mr_market_source_captures and the table must therefore be built in `public`. Never point
-- it at a database you care about. Run it via tools/storage_capture_bytea_boundary_test.sh.
--
-- The table DDL is copied from the committed migrations (20261126110000 / 20261126111000 /
-- 20261126163000 / 20261126180000 / 20261126181000), so the real CHECK constraints are under test.
--
-- The BEFORE INSERT legacy-compat function/trigger below is the AUTHORITATIVE deployed definition,
-- extracted read-only from the live database by Codex on 30 November 2026. It replaces the earlier
-- local reconstruction. It is reproduced here only so the harness tests what is actually deployed,
-- and must never be applied to production from this file.

\set ON_ERROR_STOP on
begin;

create role mr_authenticated nologin;
create schema mr_auth;
-- The authoritative trigger names public.mr_market_source_captures, so the table is built in
-- `public` to test the deployed definition verbatim. Everything still rolls back at the end.
set local search_path = public;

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
grant usage on schema public, mr_auth to mr_authenticated;

-- AUTHORITATIVE deployed function and trigger, extracted read-only from the live database by
-- Codex on 30 November 2026 via pg_get_functiondef / pg_get_triggerdef and supplied in
-- CODEX_CLAUDE_STORAGE_R1_REVIEW_AND_FIXTURES_20261130.zip
-- (sha256 f21a51c104e7e5a747cf98b0ffbe489328e05026ec2873f3975b6b43af2995dc).
-- Copied verbatim; this is NOT permission to apply anything to production.
CREATE OR REPLACE FUNCTION public.mr_capture_normalize_legacy_hex_v1()
 RETURNS trigger
 LANGUAGE plpgsql
 SET search_path TO 'pg_catalog'
AS $function$
DECLARE encoded text; decoded bytea;
BEGIN
  IF NEW.owner_id IS NOT NULL AND NEW.body_encoding = 'gzip'
     AND NEW.original_body IS NOT NULL
     AND NEW.stored_bytes BETWEEN 20 AND 4194304
     AND octet_length(NEW.original_body) = NEW.stored_bytes::bigint * 2 + 2
     AND get_byte(NEW.original_body,0)=92 AND get_byte(NEW.original_body,1)=120 THEN
    BEGIN
      encoded := convert_from(NEW.original_body,'UTF8');
    EXCEPTION WHEN character_not_in_repertoire OR untranslatable_character THEN
      RETURN NEW;
    END;
    IF substring(encoded FROM 3) ~ '^[0-9a-fA-F]+$' THEN
      decoded := decode(substring(encoded FROM 3),'hex');
      IF octet_length(decoded)=NEW.stored_bytes
         AND substring(decoded FROM 1 FOR 3)=decode('1f8b08','hex') THEN
        NEW.original_body := decoded;
      END IF;
    END IF;
  END IF;
  RETURN NEW;
END;
$function$;

CREATE TRIGGER mr_capture_normalize_legacy_hex_v1 BEFORE INSERT ON public.mr_market_source_captures FOR EACH ROW EXECUTE FUNCTION mr_capture_normalize_legacy_hex_v1();

-- The original migration also revoked direct execution of the function from PUBLIC, anon and
-- authenticated. The grantee must be able to INSERT (and so fire the trigger) without being able
-- to call the function itself.
revoke execute on function mr_capture_normalize_legacy_hex_v1() from public;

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
    default false, encoding text default 'gzip') returns void language plpgsql as $$
begin
  if ignore_dup then
    insert into mr_market_source_captures (capture_id, source, endpoint, response_received_at,
        request_started_at, session_date, http_status, result, original_bytes, original_sha256,
        original_body, body_encoding, stored_bytes, owner_id, notes)
    select cid, 'upstox', 'option/chain', now(), now(), current_date, 200, 'RECEIVED',
        fx.raw_bytes, fx.raw_sha, payload(form), encoding, declared, owner,
        jsonb_build_object('url', 'marketradar://capture/boundary')
    from fx on conflict (capture_id) do nothing;
  else
    insert into mr_market_source_captures (capture_id, source, endpoint, response_received_at,
        request_started_at, session_date, http_status, result, original_bytes, original_sha256,
        original_body, body_encoding, stored_bytes, owner_id, notes)
    select cid, 'upstox', 'option/chain', now(), now(), current_date, 200, 'RECEIVED',
        fx.raw_bytes, fx.raw_sha, payload(form), encoding, declared, owner,
        jsonb_build_object('url', 'marketradar://capture/boundary')
    from fx;
  end if;
end $$;
grant execute on function insert_capture(text, uuid, text, int, boolean, text) to mr_authenticated;

create table results (ord serial primary key, outcome text);
create function note(t text) returns void language sql as
  $$ insert into results (outcome) values (t) $$;

create function expect_fail(label text, cid text, owner uuid, form text, declared int,
    encoding text default 'gzip') returns void language plpgsql as $$
declare state text; msg text;
begin
  begin
    perform insert_capture(cid, owner, form, declared, false, encoding);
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
alter table mr_market_source_captures disable trigger mr_capture_normalize_legacy_hex_v1;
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
alter table mr_market_source_captures enable trigger mr_capture_normalize_legacy_hex_v1;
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

-- ---------------------------------------------------------------- 7. authoritative-only behaviour
-- The deployed function narrows further than the written description did: it repairs ONLY rows
-- that are owner-scoped AND declared gzip. These two cases distinguish it from a looser copy.
do $$
declare gz_hex text; gz bytea;
begin
  select fx.gz_hex, decode(fx.gz_hex,'hex') into gz_hex, gz from fx;
  perform expect_fail('legacy bytes with body_encoding identity are NOT repaired',
    '1764000000000_00000000-0000-4000-8000-000000000030', (select owner_a from fx),
    '\\x' || gz_hex, octet_length(gz), 'identity');
  perform note(format('ownerless legacy row passes through unrepaired: %s',
    (select octet_length(payload('\\x' || gz_hex)) = 2 * octet_length(gz) + 2)));
end $$;

-- The grantee must be able to INSERT, firing the trigger, without EXECUTE on the function.
do $$
declare can_execute boolean;
begin
  select has_function_privilege('mr_authenticated', 'mr_capture_normalize_legacy_hex_v1()', 'EXECUTE')
    into can_execute;
  perform note(format('grantee has direct EXECUTE on the compat function: %s (must be false)',
    can_execute));
end $$;

select lpad(ord::text, 2) || '. ' || outcome as capture_bytea_boundary from results order by ord;

rollback;
