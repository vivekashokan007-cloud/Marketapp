-- Minimal Supabase surface the migration relies on, matching its CONTRACT (not the hosted project).
do $$ begin
  if not exists (select 1 from pg_roles where rolname='anon') then create role anon nologin; end if;
  if not exists (select 1 from pg_roles where rolname='authenticated') then create role authenticated nologin; end if;
  if not exists (select 1 from pg_roles where rolname='authenticator') then create role authenticator noinherit login; end if;
end $$;
grant anon, authenticated to authenticator;
create schema auth;
create table auth.users(id uuid primary key);
-- Supabase's auth.uid(): the JWT 'sub' claim, from the per-request settings PostgREST sets after `set role`.
create function auth.uid() returns uuid language sql stable as $$
  select coalesce(nullif(current_setting('request.jwt.claim.sub', true), ''),
                  nullif((nullif(current_setting('request.jwt.claims', true), '')::jsonb) ->> 'sub', ''))::uuid
$$;
grant usage on schema auth, public to anon, authenticated;
grant execute on function auth.uid() to anon, authenticated;
