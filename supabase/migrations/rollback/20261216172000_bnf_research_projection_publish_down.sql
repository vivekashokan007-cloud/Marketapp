drop function if exists public.bnf_research_projection_inputs_v1(bigint);
drop function if exists public.bnf_publish_research_projection_v1(jsonb);
-- Keep restrictive policies so previously published research cannot be forged.
-- Dropping the transport does not alter its existing read-only evidence.
