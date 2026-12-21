-- OPERATOR STEP (not a migration). Run once, after the additive migration, with the owner's explicit approval.
-- Replace the two placeholders in the DO block (each appears exactly once) with values the operator has verified out of band:
--   device key hash value: the 64-hex hash the owner's own phone logs at service start
--                      ("PAPER_MENU_COLLECTOR: key_hash=..."), computed on the phone from its device key.
--   owner id value       : the owner's Auth user id, confirmed by the owner (signed in on that same phone).
-- Proof standard: the phone-derived hash equals the registered active device, AND the owner confirms in person
-- that the log came from their phone while signed in. A sole device/account is NOT, by itself, evidence.
-- Never print, paste or store the device key itself.
DO $$
DECLARE v_hash text := '<DEVICE_KEY_HASH>'; v_owner text := '<OWNER_ID>'; v_uid uuid;
BEGIN
 IF v_hash LIKE '<%' OR v_owner LIKE '<%' THEN RAISE EXCEPTION 'MAP_PLACEHOLDERS_NOT_REPLACED'; END IF;
 IF v_hash !~ '^[0-9a-f]{64}$' THEN RAISE EXCEPTION 'MAP_BAD_HASH'; END IF;
 v_uid := v_owner::uuid;
 IF NOT EXISTS(SELECT 1 FROM pc2_private.ingest_devices WHERE device_key_hash=v_hash AND active) THEN RAISE EXCEPTION 'MAP_DEVICE_NOT_REGISTERED_ACTIVE'; END IF;
 IF NOT EXISTS(SELECT 1 FROM market_radar_access.legacy_writers WHERE owner_id=v_uid) THEN RAISE EXCEPTION 'MAP_OWNER_NOT_LEGACY_WRITER'; END IF;
 IF EXISTS(SELECT 1 FROM auth.users WHERE id=v_uid AND coalesce(is_anonymous,false)) THEN RAISE EXCEPTION 'MAP_OWNER_ANONYMOUS'; END IF;
 IF EXISTS(SELECT 1 FROM mr_legacy_secure.device_owners WHERE device_key_hash=v_hash AND owner_id<>v_uid) THEN RAISE EXCEPTION 'MAP_DEVICE_ALREADY_MAPPED_TO_OTHER_OWNER'; END IF;
 INSERT INTO mr_legacy_secure.device_owners(device_key_hash, owner_id) VALUES (v_hash, v_uid)
   ON CONFLICT (device_key_hash) DO UPDATE SET active=true WHERE mr_legacy_secure.device_owners.owner_id=excluded.owner_id;
 IF (SELECT count(*) FROM mr_legacy_secure.device_owners WHERE device_key_hash=v_hash AND owner_id=v_uid AND active)<>1 THEN RAISE EXCEPTION 'MAP_NOT_RECORDED'; END IF;
END $$;
