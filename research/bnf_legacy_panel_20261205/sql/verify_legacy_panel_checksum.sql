-- bnf_legacy_panel_20261205 : SELECT-ONLY integrity checksum for an extracted batch.
-- Purpose: the extraction in extract_legacy_panel.sql returns its rows through an MCP tool result,
-- so the locally-saved raw/batch_NN.json is a *copy*. This query produces order-independent,
-- float-format-independent aggregates over exactly the same picked set; tools/verify_batch_checksum.py
-- recomputes them from the saved file. Equality of all eight fields is the evidence that the saved
-- batch is faithful to the database. A plain md5 over jsonb text is deliberately NOT used: it would
-- depend on jsonb key ordering and numeric rendering, which the local JSON does not reproduce byte-wise.
-- :DATES must be the identical IN-list used for the batch; :BAND the identical strike half-width.
WITH slots AS (
  SELECT h, m FROM (VALUES (9,45),(10,15),(10,45),(11,15),(11,45),(12,15),
                           (12,45),(13,15),(13,45),(14,15),(14,45),(15,15)) AS s(h, m)
), snaps AS (
  SELECT id, session_date, (extract(epoch from poll_ts) * 1000)::bigint AS poll_ms
  FROM public.ml_brain_snapshots
  WHERE session_date IN (:DATES)
), picked AS (
  SELECT DISTINCT ON (sn.session_date, sl.h, sl.m) sn.id, sn.session_date, sn.poll_ms
  FROM slots sl JOIN snaps sn
    ON abs(sn.poll_ms - (extract(epoch from ((sn.session_date + make_time(sl.h, sl.m, 0)) AT TIME ZONE 'Asia/Kolkata')) * 1000)::bigint) <= 240000
  ORDER BY sn.session_date, sl.h, sl.m,
           abs(sn.poll_ms - (extract(epoch from ((sn.session_date + make_time(sl.h, sl.m, 0)) AT TIME ZONE 'Asia/Kolkata')) * 1000)::bigint),
           sn.id
), body AS (
  SELECT p.id, p.poll_ms, context_json->'bnfChain' AS ch
  FROM picked p JOIN public.ml_brain_snapshots m ON m.id = p.id
  WHERE jsonb_typeof(m.context_json->'bnfChain'->'strikes') = 'object'
), legs AS (
  SELECT b.id, b.poll_ms, (k.s)::numeric AS strike,
         round((k.v->'CE'->>'bid')::numeric,2) AS cb, round((k.v->'CE'->>'ask')::numeric,2) AS ca,
         round((k.v->'CE'->>'iv')::numeric,2) AS ci,
         replace(k.v->'CE'->>'instrument_key','NSE_FO|','')::bigint AS ct,
         round((k.v->'PE'->>'bid')::numeric,2) AS pb, round((k.v->'PE'->>'ask')::numeric,2) AS pa,
         round((k.v->'PE'->>'iv')::numeric,2) AS pi,
         replace(k.v->'PE'->>'instrument_key','NSE_FO|','')::bigint AS pt
  FROM body b, jsonb_each(b.ch->'strikes') AS k(s, v)
  WHERE abs((k.s)::numeric - (b.ch->>'atm')::numeric) <= :BAND
)
SELECT (SELECT count(*) FROM body)      AS n_snapshots,
       count(*)                         AS n_legrows,
       (SELECT sum(id) FROM body)       AS sum_snapshot_id,
       (SELECT sum(poll_ms) FROM body)  AS sum_poll_ms,
       sum(strike)                      AS sum_strike,
       round(sum(cb + ca + pb + pa), 2) AS sum_prices,
       round(sum(ci + pi), 2)           AS sum_iv,
       sum(ct + pt)                     AS sum_tokens
FROM legs;
