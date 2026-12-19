-- REVIEW ONLY: exact version-bound private archive retrieval, not a live migration.
-- No automatic ownership migration. Historical unowned files are quarantined until
-- an operator independently verifies owner, exact object identity/version and bytes.
DO $$ BEGIN
 IF current_setting('market_radar.review_cutover',true) IS DISTINCT FROM 'isolated_fixture' THEN RAISE EXCEPTION 'ISOLATED_FIXTURE_REQUIRED'; END IF;
 IF NOT EXISTS(SELECT 1 FROM storage.buckets WHERE id='EXPORTS') THEN RAISE EXCEPTION 'EXPORTS_BUCKET_MISSING'; END IF;
END $$;
CREATE TABLE IF NOT EXISTS mr_legacy_secure.verified_exports (
 object_id uuid PRIMARY KEY,
 object_name text NOT NULL CHECK(length(object_name) BETWEEN 1 AND 512 AND object_name !~ '(^|/)\.\.?(/|$)|[[:cntrl:]\\]' AND left(object_name,1)<>'/' AND right(object_name,1)<>'/' AND object_name NOT LIKE '%//%'),
 object_version text NOT NULL CHECK(length(object_version)>0),
 original_bytes bigint NOT NULL CHECK(original_bytes BETWEEN 1 AND 134217728),
 original_sha256 text NOT NULL CHECK(original_sha256 ~ '^[0-9a-f]{64}$'),
 owner_id uuid NOT NULL REFERENCES market_radar_access.legacy_writers(owner_id) ON DELETE CASCADE,
 verified_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 active boolean NOT NULL DEFAULT true
);
ALTER TABLE mr_legacy_secure.verified_exports ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON mr_legacy_secure.verified_exports FROM PUBLIC,anon,authenticated;
CREATE OR REPLACE FUNCTION mr_legacy_secure.export_readable(p_id uuid,p_name text,p_version text,p_bytes text,p_owner text,p_legacy_owner uuid)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path='' AS $$
 SELECT EXISTS(SELECT 1 FROM mr_legacy_secure.verified_exports v
  WHERE v.object_id=p_id AND v.object_name=p_name AND v.object_version=p_version
    AND p_bytes=v.original_bytes::text AND v.active AND v.owner_id=mr_legacy_secure.current_verified_owner()
    AND (p_owner IS NULL OR p_owner=v.owner_id::text)
    AND (p_legacy_owner IS NULL OR p_legacy_owner=v.owner_id)
    AND EXISTS(SELECT 1 FROM storage.buckets b WHERE b.id='EXPORTS' AND NOT b.public))
$$;
REVOKE ALL ON FUNCTION mr_legacy_secure.export_readable(uuid,text,text,text,text,uuid) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.export_readable(uuid,text,text,text,text,uuid) TO authenticated;
CREATE OR REPLACE FUNCTION mr_legacy_secure.export_index() RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path='' AS $$
DECLARE v_uid uuid := mr_legacy_secure.current_verified_owner();
BEGIN
 IF v_uid IS NULL THEN RAISE EXCEPTION USING ERRCODE='PT403',MESSAGE='LEGACY_EXPORT_OWNER_REQUIRED'; END IF;
 IF NOT EXISTS(SELECT 1 FROM storage.buckets WHERE id='EXPORTS' AND NOT public) THEN RAISE EXCEPTION USING ERRCODE='PT409',MESSAGE='LEGACY_EXPORT_PRIVATE_CUTOVER_REQUIRED'; END IF;
 RETURN coalesce((SELECT jsonb_agg(jsonb_build_object('object_id',v.object_id,'name',v.object_name,'version',v.object_version,'bytes',v.original_bytes,'sha256',v.original_sha256,'owner_id',v.owner_id) ORDER BY v.object_name)
 FROM mr_legacy_secure.verified_exports v JOIN storage.objects o ON o.id=v.object_id
 WHERE o.bucket_id='EXPORTS' AND v.owner_id=v_uid AND mr_legacy_secure.export_readable(o.id,o.name,o.version,o.metadata->>'size',o.owner_id,o.owner)), '[]'::jsonb);
END $$;
REVOKE ALL ON FUNCTION mr_legacy_secure.export_index() FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION mr_legacy_secure.export_index() TO authenticated;
CREATE OR REPLACE FUNCTION public.mr_secure_export_index() RETURNS jsonb LANGUAGE sql STABLE SECURITY INVOKER SET search_path='' AS $$SELECT mr_legacy_secure.export_index()$$;
REVOKE ALL ON FUNCTION public.mr_secure_export_index() FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.mr_secure_export_index() TO authenticated;
-- Restrictive policies preserve all other buckets, block old permissive policies,
-- and keep every unverified/stale EXPORTS object inaccessible even to its uploader.
ALTER TABLE storage.objects ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS mr_legacy_exports_review_deny ON storage.objects;
DROP POLICY IF EXISTS mr_export_anon_guard ON storage.objects;
CREATE POLICY mr_export_anon_guard ON storage.objects AS RESTRICTIVE FOR ALL TO anon USING(bucket_id<>'EXPORTS') WITH CHECK(bucket_id<>'EXPORTS');
DROP POLICY IF EXISTS mr_export_owner_guard ON storage.objects;
CREATE POLICY mr_export_owner_guard ON storage.objects AS RESTRICTIVE FOR SELECT TO authenticated USING(bucket_id<>'EXPORTS' OR mr_legacy_secure.export_readable(id,name,version,metadata->>'size',owner_id,owner));
DROP POLICY IF EXISTS mr_export_owner_read ON storage.objects;
CREATE POLICY mr_export_owner_read ON storage.objects FOR SELECT TO authenticated USING(bucket_id='EXPORTS' AND mr_legacy_secure.export_readable(id,name,version,metadata->>'size',owner_id,owner));
DROP POLICY IF EXISTS mr_export_no_insert ON storage.objects;
CREATE POLICY mr_export_no_insert ON storage.objects AS RESTRICTIVE FOR INSERT TO authenticated WITH CHECK(bucket_id<>'EXPORTS');
DROP POLICY IF EXISTS mr_export_no_update ON storage.objects;
CREATE POLICY mr_export_no_update ON storage.objects AS RESTRICTIVE FOR UPDATE TO authenticated USING(bucket_id<>'EXPORTS') WITH CHECK(bucket_id<>'EXPORTS');
DROP POLICY IF EXISTS mr_export_no_delete ON storage.objects;
CREATE POLICY mr_export_no_delete ON storage.objects AS RESTRICTIVE FOR DELETE TO authenticated USING(bucket_id<>'EXPORTS');
UPDATE storage.buckets SET public=false WHERE id='EXPORTS';
