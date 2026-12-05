-- bnf_legacy_panel_20261205 : SELECT-ONLY extraction of the legacy nested BNF chain.
-- Source: public.ml_brain_snapshots.context_json.bnfChain (pre-raw-capture producer).
-- Bounded by: one session-date batch per call, a 30-minute entry-slot grid, and a strike band around ATM.
-- Clocks: poll_ts = DEVICE_POLL_CLOCK (equals context_json.now_ms); created_at = DB_ARRIVAL (lag diagnostic only).
-- Emits one row per picked snapshot; `legs` is [[strike, ce_bid, ce_ask, ce_iv, ce_token,
--                                               pe_bid, pe_ask, pe_iv, pe_token], ...] (token = NSE_FO|<token>).
-- :DATES is an IN-list of session dates; :BAND is the ATM strike half-width in points.
-- Panel bnf_legacy_panel_20261205 was extracted with :BAND = 400 (9 strikes at BNF's 100-pt spacing --
-- comfortably above PARITY_MIN_STRIKES = 3) over 27 session dates in 9 batches of 3 dates each.
-- Slot cap is 240000 ms (wider than the engine's 150000 ms pair tolerance) so that near-misses are
-- extracted and counted rather than silently absent; `slot_offset_ms` records the realised distance and
-- the engine, not the extraction, decides which pairs are admissible.
WITH slots AS (
  SELECT h, m FROM (VALUES (9,45),(10,15),(10,45),(11,15),(11,45),(12,15),
                           (12,45),(13,15),(13,45),(14,15),(14,45),(15,15)) AS s(h, m)
), snaps AS (
  SELECT id, session_date,
         (extract(epoch from poll_ts) * 1000)::bigint   AS poll_ms,
         (extract(epoch from created_at) * 1000)::bigint AS db_arrival_ms
  FROM public.ml_brain_snapshots
  WHERE session_date IN (:DATES)
), picked AS (
  SELECT DISTINCT ON (sn.session_date, sl.h, sl.m)
         sn.id, sn.session_date, sn.poll_ms, sn.db_arrival_ms,
         (extract(epoch from ((sn.session_date + make_time(sl.h, sl.m, 0)) AT TIME ZONE 'Asia/Kolkata')) * 1000)::bigint AS slot_ms
  FROM slots sl
  JOIN snaps sn
    ON abs(sn.poll_ms - (extract(epoch from ((sn.session_date + make_time(sl.h, sl.m, 0)) AT TIME ZONE 'Asia/Kolkata')) * 1000)::bigint) <= 240000
  ORDER BY sn.session_date, sl.h, sl.m,
           abs(sn.poll_ms - (extract(epoch from ((sn.session_date + make_time(sl.h, sl.m, 0)) AT TIME ZONE 'Asia/Kolkata')) * 1000)::bigint),
           sn.id
), body AS (
  SELECT id, context_json->'bnfChain' AS ch, context_json->>'now_ms' AS saved_now_ms
  FROM public.ml_brain_snapshots
  WHERE id IN (SELECT id FROM picked)
    AND jsonb_typeof(context_json->'bnfChain'->'strikes') = 'object'
)
SELECT jsonb_agg(jsonb_build_object(
         'snapshot_id', p.id, 'session_date', p.session_date::text, 'poll_ms', p.poll_ms,
         'slot_ms', p.slot_ms, 'slot_offset_ms', (p.poll_ms - p.slot_ms),
         'db_arrival_ms', p.db_arrival_ms,
         'saved_now_ms', (b.saved_now_ms)::bigint,
         'expiry', b.ch->>'expiry', 'atm', (b.ch->>'atm'), 'spot', (b.ch->>'bnf_spot'),
         'atm_iv', (b.ch->>'atmIv'),
         'n_strikes_total', (SELECT count(*) FROM jsonb_object_keys(b.ch->'strikes')),
         'bad_prefix', (SELECT count(*) FROM jsonb_each(b.ch->'strikes') AS k(s, v)
                        WHERE (v->'CE'->>'instrument_key') NOT LIKE 'NSE\_FO|%'
                           OR (v->'PE'->>'instrument_key') NOT LIKE 'NSE\_FO|%'),
         'key_alias_conflict', (SELECT count(*) FROM jsonb_each(b.ch->'strikes') AS k(s, v)
                        WHERE (v->'CE'->>'instrument_key') IS DISTINCT FROM (v->'CE'->>'instrumentKey')
                           OR (v->'PE'->>'instrument_key') IS DISTINCT FROM (v->'PE'->>'instrumentKey')),
         'symbol_nonempty', (SELECT count(*) FROM jsonb_each(b.ch->'strikes') AS k(s, v)
                        WHERE coalesce(v->'CE'->>'symbol','') <> '' OR coalesce(v->'PE'->>'symbol','') <> ''),
         'legs', (SELECT jsonb_agg(jsonb_build_array(
                           (k.s)::numeric,
                           round((k.v->'CE'->>'bid')::numeric, 2), round((k.v->'CE'->>'ask')::numeric, 2),
                           round((k.v->'CE'->>'iv')::numeric, 2),
                           replace(k.v->'CE'->>'instrument_key', 'NSE_FO|', '')::bigint,
                           round((k.v->'PE'->>'bid')::numeric, 2), round((k.v->'PE'->>'ask')::numeric, 2),
                           round((k.v->'PE'->>'iv')::numeric, 2),
                           replace(k.v->'PE'->>'instrument_key', 'NSE_FO|', '')::bigint)
                           ORDER BY (k.s)::numeric)
                  FROM jsonb_each(b.ch->'strikes') AS k(s, v)
                  WHERE abs((k.s)::numeric - (b.ch->>'atm')::numeric) <= :BAND)
       ) ORDER BY p.session_date, p.poll_ms) AS batch
FROM picked p JOIN body b ON b.id = p.id;
