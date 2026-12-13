-- Read-only inventory of exposed tables, policies, sequences, views and RPCs.
-- No user data, token or table contents are read.
select c.relname as table_name, c.relrowsecurity as rls,
       has_table_privilege('anon',c.oid,'INSERT') as anon_insert,
       has_table_privilege('anon',c.oid,'UPDATE') as anon_update,
       has_table_privilege('anon',c.oid,'DELETE') as anon_delete,
       has_table_privilege('authenticated',c.oid,'INSERT') as auth_insert
from pg_class c where c.relnamespace='public'::regnamespace and c.relkind in ('r','p')
order by 1;
select tablename, policyname, permissive, roles, cmd, qual, with_check
from pg_policies where schemaname='public' order by 1,2;
select c.relname, a.attname, s.seq,
       has_sequence_privilege('authenticated',s.seq,'USAGE') as authenticated_usage
from pg_class c join pg_attribute a on a.attrelid=c.oid and a.attnum>0 and not a.attisdropped
cross join lateral (select pg_get_serial_sequence(format('public.%I',c.relname),a.attname) seq) s
where c.relnamespace='public'::regnamespace and c.relkind in ('r','p') and s.seq is not null;
select p.oid::regprocedure as routine,p.prosecdef,p.proconfig,
       has_function_privilege('anon',p.oid,'EXECUTE') as anon_execute,
       has_function_privilege('authenticated',p.oid,'EXECUTE') as auth_execute
from pg_proc p where p.pronamespace='public'::regnamespace order by 1;
select relname,relkind,reloptions from pg_class
where relnamespace='public'::regnamespace and relkind in ('v','m') order by 1;
