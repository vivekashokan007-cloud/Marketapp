-- Read-only audit of the exact stored bytes; no reconstruction or historical timestamp rewrite.
WITH b AS (
 SELECT *,encode(sha256(convert_to(grouped_canonical,'UTF8')),'hex') actual_group_hash,
 encode(sha256(convert_to(grouping_schema_version||'|'||session_date_text||'|'||poll_ts_text||'|'||brain_version||'|'||policy_hash||'|'||policy_version||'|'||authority_diagnostics_version||'|'||decision_digest||'|'||grouped_digest,'UTF8')),'hex') actual_batch_id
 FROM public.ml_pc2_decision_batches WHERE session_date_text='2026-12-21'
)
SELECT now() at time zone 'Asia/Kolkata' observed_ist,count(*) batches,
 count(*) filter(where complete) complete_batches,
 count(*) filter(where actual_group_hash<>grouped_digest) invalid_group_hash,
 count(*) filter(where actual_batch_id<>batch_id) invalid_batch_id,
 count(*) filter(where decision_count<>(grouped_canonical::jsonb->>'ordered_count')::integer OR distinct_decision_count<>jsonb_array_length(grouped_canonical::jsonb->'prototypes')) invalid_counts,
 count(*) filter(where not exists(select 1 from public.ml_pc2_policy_registry p where p.policy_hash=b.policy_hash AND encode(sha256(convert_to(p.canonical_policy,'UTF8')),'hex')=p.policy_hash)) invalid_policy,
 min(poll_ts_text) first_poll,max(poll_ts_text) latest_poll,max(created_at) at time zone 'Asia/Kolkata' latest_arrival,
 count(*) filter(where batch_id in ('b07daf6ed84956526cae0d962f593486a055ff9807e03b7a1c7b538e3eb66641','ca7a0dcb368678b17b09327f77d423e9711eecd41a45b0d7c8466880d9884444','57adbfdde56e7b7d602b7b87ad83077342d253466f600b7e366fb9799bd5ac96')) known_recovered_expect_3
FROM b;
