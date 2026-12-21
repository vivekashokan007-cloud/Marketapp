-- bnf_legacy_panel_20261205 : SELECT-ONLY extraction of the legacy nested BNF chain -- v2 (2026-12-06).
-- Source: public.ml_brain_snapshots.context_json.bnfChain (pre-raw-capture producer).
--
-- v2 addresses the Gemini review of commit e29d1d96:
--   F6.1  Usable nested-chain polls are selected BEFORE nearest-slot ranking. v1 ranked across every
--         ml_brain_snapshots row and only then required bnfChain to be present, so a slot whose closest poll
--         happened to lack bnfChain was dropped even when an adjacent poll inside the window carried one.
--         Measured effect over the 27-session target set: 304 usable slots vs 303, i.e. ONE recovered slot
--         (2026-07-01). The defect is real; the hypothesis that it explained the missing 09:45 slots on
--         2026-06-02 / 07-02 / 07-03 is NOT supported -- those are genuine absences.
--   F6.2  bad_prefix / key_alias_conflict are NULL-safe. `NOT LIKE` yields NULL (not TRUE) on a NULL key, so a
--         missing instrument_key was silently uncounted. Both now use coalesce + IS DISTINCT FROM.
--   F3    The strike band is centred on the OBSERVED PARITY FORWARD, not on bnfChain.atm (which tracks spot).
--         The monthly parity forward sits ~350-500 points above spot, so a spot-centred +-400 band produced
--         ln(K/F) in roughly [-0.017, +0.006] and the engine's surface gate then refused every call wing beyond
--         about +57bp. The forward is computed here with exactly the adapter's convention -- median of
--         K + C_mid - P_mid over the 3 two-sided strikes with the smallest |C_mid - P_mid| -- so the SQL band and
--         the adapter's own forward agree, and the harness cross-checks them.
--   Also: degraded captures (bnfChain.strikes present but empty, expiry '') are still emitted so the adapter's
--         refusal path is exercised rather than hidden by the query.
--
-- Rounding: prices and the vendor iv field are round(...,2). This is LOSSLESS for this source -- a direct scan of
-- the target sessions shows max 2 decimal places on both -- so v2 keeps it. (Gemini's F2 flagged SQL rounding as a
-- precision loss; it is not one here.) The vendor iv is retained for unit verification only: the adapter emits a
-- re-solved trading-time IV (F2).
--
-- :DATES is an IN-list of session dates; :BAND is the strike half-width in points around the parity forward.
-- Panel v2 was extracted with :BAND = 700 (15 strikes at BNF's 100-pt spacing) over the 27 session dates whose
-- entry DTE falls in 18-32 across the three legacy monthly expiries, in 9 batches of 3 dates each.
-- Entry-slot grid: six hourly slots 09:45..14:45 IST. On an hourly grid every adjacent slot pair is a clean 60m
-- pair (5 per contract per session) and every second pair a clean 120m pair (4 per contract per session), while
-- 09:45 doubles as the next_session exit time. v1 used a 30-minute grid; the hourly grid buys full 27-session and
-- forward-centred strike coverage for ~40% of the extracted volume, and 120m entries past 12:45 are refused by the
-- engine's close guard anyway (13:45 + 120m is past the 15:30 close).
WITH slots AS (
  SELECT h, m FROM (VALUES (9,45),(10,45),(11,45),(12,45),(13,45),(14,45)) AS s(h, m)
), usable AS (
  -- F6.1: the candidate set is restricted to polls that actually carry a nested chain, BEFORE any ranking.
  -- A chain whose strike map is an empty object is kept: it is a real degraded capture and the adapter must
  -- refuse it explicitly (CHAIN_EXPIRY_MISSING), rather than the query pretending the slot was never polled.
  SELECT m.id, m.session_date,
         (extract(epoch from m.poll_ts) * 1000)::bigint   AS poll_ms,
         (extract(epoch from m.created_at) * 1000)::bigint AS db_arrival_ms,
         m.context_json->'bnfChain'  AS ch,
         m.context_json->>'now_ms'   AS saved_now_ms
  FROM public.ml_brain_snapshots m
  WHERE m.session_date IN (:DATES)
    AND jsonb_typeof(m.context_json->'bnfChain'->'strikes') = 'object'
), picked AS (
  SELECT DISTINCT ON (u.session_date, sl.h, sl.m)
         u.*,
         (extract(epoch from ((u.session_date + make_time(sl.h, sl.m, 0)) AT TIME ZONE 'Asia/Kolkata')) * 1000)::bigint AS slot_ms
  FROM slots sl
  JOIN usable u
    ON abs(u.poll_ms - (extract(epoch from ((u.session_date + make_time(sl.h, sl.m, 0)) AT TIME ZONE 'Asia/Kolkata')) * 1000)::bigint) <= 240000
  ORDER BY u.session_date, sl.h, sl.m,
           abs(u.poll_ms - (extract(epoch from ((u.session_date + make_time(sl.h, sl.m, 0)) AT TIME ZONE 'Asia/Kolkata')) * 1000)::bigint),
           u.id
), leg AS (
  SELECT p.id, (k.s)::numeric AS strike,
         round((k.v->'CE'->>'bid')::numeric, 2) AS cb, round((k.v->'CE'->>'ask')::numeric, 2) AS ca,
         round((k.v->'CE'->>'iv')::numeric, 2)  AS ci,
         (k.v->'CE'->>'instrument_key')         AS ck,
         round((k.v->'PE'->>'bid')::numeric, 2) AS pb, round((k.v->'PE'->>'ask')::numeric, 2) AS pa,
         round((k.v->'PE'->>'iv')::numeric, 2)  AS pi,
         (k.v->'PE'->>'instrument_key')         AS pk
  FROM picked p, jsonb_each(p.ch->'strikes') AS k(s, v)
), fwd AS (
  -- F3: the adapter's own forward convention, reproduced in SQL so the band is forward-centred and the two
  -- forwards can be compared row by row.
  SELECT id, percentile_cont(0.5) WITHIN GROUP (ORDER BY f) AS forward, count(*) AS parity_strikes
  FROM (
    SELECT id, strike + (cb + ca) / 2 - (pb + pa) / 2 AS f,
           row_number() OVER (PARTITION BY id
                              ORDER BY abs((cb + ca) / 2 - (pb + pa) / 2), strike) AS rn
    FROM leg
    WHERE cb > 0 AND ca > cb AND pb > 0 AND pa > pb
  ) t
  WHERE rn <= 3
  GROUP BY id
  HAVING count(*) = 3
)
SELECT (SELECT jsonb_agg(jsonb_build_object(
          'snapshot_id', p.id, 'session_date', p.session_date::text, 'poll_ms', p.poll_ms,
          'slot_ms', p.slot_ms, 'slot_offset_ms', (p.poll_ms - p.slot_ms),
          'db_arrival_ms', p.db_arrival_ms, 'saved_now_ms', (p.saved_now_ms)::bigint,
          'expiry', p.ch->>'expiry', 'atm', (p.ch->>'atm'), 'spot', (p.ch->>'bnf_spot'),
          'atm_iv', (p.ch->>'atmIv'),
          'sql_forward', round(f.forward::numeric, 4),
          'n_strikes_total', (SELECT count(*) FROM jsonb_object_keys(p.ch->'strikes')),
          -- F6.2: NULL-safe identity diagnostics.
          'bad_prefix', (SELECT count(*) FROM jsonb_each(p.ch->'strikes') AS k(s, v)
                         WHERE coalesce(v->'CE'->>'instrument_key', '') NOT LIKE 'NSE\_FO|%'
                            OR coalesce(v->'PE'->>'instrument_key', '') NOT LIKE 'NSE\_FO|%'),
          'key_alias_conflict', (SELECT count(*) FROM jsonb_each(p.ch->'strikes') AS k(s, v)
                         WHERE (v->'CE'->>'instrument_key') IS DISTINCT FROM (v->'CE'->>'instrumentKey')
                            OR (v->'PE'->>'instrument_key') IS DISTINCT FROM (v->'PE'->>'instrumentKey')),
          'key_null', (SELECT count(*) FROM jsonb_each(p.ch->'strikes') AS k(s, v)
                         WHERE (v->'CE'->>'instrument_key') IS NULL OR (v->'PE'->>'instrument_key') IS NULL),
          'symbol_nonempty', (SELECT count(*) FROM jsonb_each(p.ch->'strikes') AS k(s, v)
                         WHERE coalesce(v->'CE'->>'symbol','') <> '' OR coalesce(v->'PE'->>'symbol','') <> ''),
          'legs', (SELECT jsonb_agg(jsonb_build_array(
                           g.strike, g.cb, g.ca, g.ci,
                           replace(g.ck, 'NSE_FO|', '')::bigint,
                           g.pb, g.pa, g.pi,
                           replace(g.pk, 'NSE_FO|', '')::bigint) ORDER BY g.strike)
                   FROM leg g
                   WHERE g.id = p.id AND abs(g.strike - f.forward) <= :BAND)
        ) ORDER BY p.session_date, p.poll_ms) FROM picked p LEFT JOIN fwd f ON f.id = p.id) AS batch,
       (SELECT count(*) FROM picked)                                 AS n_snapshots,
       (SELECT count(*) FROM leg g JOIN fwd f ON f.id = g.id
         WHERE abs(g.strike - f.forward) <= :BAND)                   AS n_legrows,
       (SELECT sum(id) FROM picked)                                  AS sum_snapshot_id,
       (SELECT sum(poll_ms) FROM picked)                             AS sum_poll_ms,
       (SELECT sum(g.strike) FROM leg g JOIN fwd f ON f.id = g.id
         WHERE abs(g.strike - f.forward) <= :BAND)                   AS sum_strike,
       (SELECT round(sum(g.cb + g.ca + g.pb + g.pa), 2) FROM leg g JOIN fwd f ON f.id = g.id
         WHERE abs(g.strike - f.forward) <= :BAND)                   AS sum_prices,
       (SELECT round(sum(g.ci + g.pi), 2) FROM leg g JOIN fwd f ON f.id = g.id
         WHERE abs(g.strike - f.forward) <= :BAND)                   AS sum_iv,
       (SELECT sum(replace(g.ck,'NSE_FO|','')::bigint + replace(g.pk,'NSE_FO|','')::bigint)
          FROM leg g JOIN fwd f ON f.id = g.id
         WHERE abs(g.strike - f.forward) <= :BAND)                   AS sum_tokens;
