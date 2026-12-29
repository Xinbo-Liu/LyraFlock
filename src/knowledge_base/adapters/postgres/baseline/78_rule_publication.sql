-- 仅对工作台原始上传签发一次空间规则发布。自动流程没有账户身份，不能直接提交管理命令。
SET LOCAL ROLE kb_catalog_owner;
CREATE FUNCTION kb_catalog.rule_upload_versions_v1(p_space uuid,p_digests bytea[])
RETURNS TABLE(operation_ref uuid,source_version_ref uuid,producer_ref text,manifest_digest bytea,
              uploaded_at timestamptz,confirmation_ref uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT package.terminal_operation_ref,version.source_version_ref,package.producer_ref,package.manifest_digest,
           (document->>'produced_at')::timestamptz,version.rights_confirmation_operation_ref
      FROM kb_catalog.import_package package
      JOIN kb_catalog.source_version version USING(space_ref,import_package_ref)
      JOIN kb_catalog.source source USING(space_ref,source_ref)
      CROSS JOIN LATERAL (SELECT convert_from(package.manifest_canonical_bytes,'UTF8')::jsonb AS document) manifest
     WHERE package.space_ref=p_space AND package.manifest_digest=ANY(p_digests) AND package.state='accepted'
       AND package.object_count=1 AND package.producer_identity_source='workbench'
       AND (source.owner_identity_source,source.owner_ref)=('workbench',package.producer_ref)
       AND source.access_state='readable' AND document->'rights_bases'='[]'::jsonb
       AND document->'rights_declarations'='[]'::jsonb AND jsonb_array_length(document->'lineage_declarations')=1
       AND document#>>'{lineage_declarations,0,relation_kind}'='initial'
       AND document#>'{lineage_declarations,0,previous_source_version_ref}'='null'::jsonb
       AND document#>>'{objects,0,source_version_ref}'=version.source_version_ref::text
       AND NOT EXISTS(SELECT 1 FROM kb_catalog.source_version other WHERE other.space_ref=p_space
                       AND other.source_ref=source.source_ref AND other.source_version_ref<>version.source_version_ref);
$$;
REVOKE ALL ON FUNCTION kb_catalog.rule_upload_versions_v1(uuid,bytea[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.rule_upload_versions_v1(uuid,bytea[]) TO kb_control_owner;

SET LOCAL ROLE kb_control_owner;
CREATE FUNCTION kb_control.rule_publication_versions_v1(p_space uuid,p_rule uuid,p_operations uuid[],p_parent uuid)
RETURNS TABLE(upload_ref uuid,version_ref uuid) LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE registry kb_control.space_registry%ROWTYPE;
BEGIN
    SELECT * INTO STRICT registry FROM kb_control.space_registry WHERE space_ref=p_space;
    IF registry.state<>'active' OR registry.audience_kind<>'organization_private'
       OR registry.usage_rule->>'operation_ref' IS DISTINCT FROM p_rule::text
       OR registry.usage_rule->'auto_publish_new_sources' IS DISTINCT FROM 'true'::jsonb
       OR registry.usage_rule#>>'{terms,coverage}' IS DISTINCT FROM '本空间全部独立新来源'
       OR (registry.usage_rule#>>'{terms,valid_from}')::timestamptz>statement_timestamp()
       OR (registry.usage_rule#>>'{terms,expires_at}')::timestamptz<=statement_timestamp()
       OR cardinality(p_operations) NOT BETWEEN 1 AND 1000 THEN RETURN; END IF;
    RETURN QUERY WITH uploads AS MATERIALIZED (
        SELECT operation_ref,import_manifest_digest AS digest,accepted_at,
               accepted_authority#>>'{actor,user_account_ref}' AS owner_ref
          FROM kb_control.operation WHERE operation_ref=ANY(p_operations) AND space_ref=p_space
           AND command_type='import_package.accept.v1' AND state='succeeded'
           AND accepted_authority#>>'{actor,identity_source}'='workbench'
           AND accepted_authority#>>'{actor,organization_context_ref}'=registry.organization_context_ref
    ) SELECT v.operation_ref,v.source_version_ref
      FROM kb_catalog.rule_upload_versions_v1(p_space,ARRAY(SELECT digest FROM uploads)) v
      JOIN uploads ON (uploads.operation_ref,uploads.digest,uploads.owner_ref)=(v.operation_ref,v.manifest_digest,v.producer_ref)
     WHERE v.uploaded_at >= (registry.usage_rule->>'confirmed_at')::timestamptz
       AND v.uploaded_at >= (registry.usage_rule#>>'{terms,valid_from}')::timestamptz
       AND v.uploaded_at <= uploads.accepted_at
       AND (v.confirmation_ref IS NULL OR EXISTS(SELECT 1 FROM kb_control.publication_step
            WHERE publication_ref=p_parent AND kind='usage' AND operation_ref=v.confirmation_ref))
       AND NOT COALESCE((SELECT require_second_confirmation FROM kb_control.publication_policy WHERE space_ref=p_space
                         AND changed_at<=v.uploaded_at ORDER BY revision DESC LIMIT 1),false)
       AND NOT EXISTS(SELECT 1 FROM kb_control.publication_policy WHERE space_ref=p_space
                         AND changed_at>=v.uploaded_at AND require_second_confirmation)
       AND NOT EXISTS(SELECT 1 FROM kb_control.publication_draft_exception
                         WHERE space_ref=p_space AND source_version_ref=v.source_version_ref)
       AND NOT EXISTS(SELECT 1 FROM kb_control.publication_draft d WHERE d.space_ref=p_space AND
               (d.selection->'excluded_version_refs' ? v.source_version_ref::text OR EXISTS(
                  SELECT 1 FROM jsonb_array_elements(d.selection->'conflicts') c
                   WHERE c->>'source_version_ref'=v.source_version_ref::text)));
END;
$$;
REVOKE ALL ON FUNCTION kb_control.rule_publication_versions_v1(uuid,uuid,uuid[],uuid) FROM PUBLIC;

CREATE FUNCTION kb_control.offer_rule_uploads_v1(p_ref uuid,p_space uuid,p_rule uuid,p_operations uuid[],p_caller bigint) RETURNS uuid[]
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE registry kb_control.space_registry%ROWTYPE; versions uuid[]; included uuid[]; policy jsonb;
    selection jsonb; snapshot jsonb; origin jsonb; eligible uuid[]; existing record; digest bytea; members jsonb;
BEGIN
    IF p_caller IS NULL OR p_caller NOT BETWEEN 0 AND 4294967294 OR p_ref IS NULL OR p_rule IS NULL OR p_operations IS NULL OR cardinality(p_operations) NOT BETWEEN 1 AND 1000
       OR cardinality(p_operations)<>(SELECT count(DISTINCT op) FROM unnest(p_operations) op) THEN RAISE EXCEPTION USING MESSAGE='publication_step_invalid'; END IF;
    PERFORM pg_advisory_xact_lock_shared(1230263115,1112944691);
    PERFORM pg_advisory_xact_lock(hashtextextended('administrative_operation:'||p_ref::text,0));
    SELECT * INTO STRICT registry FROM kb_control.space_registry WHERE space_ref=p_space FOR UPDATE;
    SELECT op.accepted_authority AS origin,op.request_digest AS digest,run.snapshot->'snapshot_digest' AS snapshot_digest
      INTO existing FROM kb_control.operation op LEFT JOIN kb_control.space_publication run ON run.publication_ref=op.operation_ref
     WHERE op.operation_ref=p_ref;
    IF FOUND THEN
        IF existing.origin->>'space_ref'=p_space::text AND existing.origin->>'rule_operation_ref'=p_rule::text
           AND existing.digest=sha256(kb_catalog.canonical_json_v1(jsonb_build_object(
                'offered',p_operations,'origin',existing.origin,'snapshot_digest',existing.snapshot_digest)))
        THEN RETURN ARRAY(SELECT jsonb_array_elements_text(existing.origin->'upload_operation_refs')::uuid); END IF;
        RAISE EXCEPTION USING MESSAGE='operation_request_conflict';
    END IF;
    IF registry.usage_rule->>'operation_ref' IS DISTINCT FROM p_rule::text THEN RETURN '{}'; END IF;
    IF registry.pending_access_revision IS NOT NULL OR EXISTS(SELECT 1 FROM kb_control.space_publication
        WHERE space_ref=p_space AND completed_at IS NULL) OR EXISTS(SELECT 1 FROM kb_control.operation
        WHERE space_ref=p_space AND operation_ref=ANY(p_operations) AND command_type='import_package.accept.v1'
          AND state IN ('accepted','running','result_unknown')) THEN RETURN NULL; END IF;
    PERFORM set_config('kb_control.space_ref',p_space::text,true);
    SELECT array_agg(upload_ref ORDER BY upload_ref),array_agg(version_ref ORDER BY version_ref) INTO eligible,versions
      FROM kb_control.rule_publication_versions_v1(p_space,p_rule,p_operations,NULL);
    IF versions IS NULL THEN RETURN '{}'; END IF;
    -- 已回收或永久撤权的来源退出下一版。其他原成员仍须通过完整预检。
    IF registry.active_knowledge_version_ref IS NOT NULL THEN
        SELECT source_items INTO members FROM kb_catalog.freshness_snapshot
         WHERE space_ref=p_space AND knowledge_version_ref=registry.active_knowledge_version_ref;
        IF members IS NULL THEN RETURN '{}'; END IF;
    END IF;
    SELECT array_agg(ref ORDER BY ref) INTO included FROM (
        SELECT unnest(versions) ref UNION SELECT (member->>'source_version_ref')::uuid
        FROM jsonb_array_elements(members) member
        WHERE NOT EXISTS (
            SELECT 1 FROM kb_catalog.query_evidence_metadata_v1 source
             WHERE source.space_ref=p_space AND source.record_kind='source'
               AND source.record_ref=member->>'source_ref'
               AND source.record->>'access_state' IN ('recycled','revoked')
        )) all_members;
    IF cardinality(included)>1000 THEN RETURN '{}'; END IF;
    selection:=jsonb_build_object('mode','selected','included_version_refs',included,'excluded_version_refs','[]'::jsonb,
        'exceptions','[]'::jsonb,'conflicts','[]'::jsonb);
    policy:=jsonb_build_object('space_ref',p_space,'revision',COALESCE((SELECT max(revision)
        FROM kb_control.publication_policy WHERE space_ref=p_space),0)::text,'require_second_confirmation',false);
    origin:=jsonb_build_object('publication_ref',p_ref,'space_ref',p_space,'rule_revision',registry.usage_rule_revision::text,
        'rule_operation_ref',p_rule,'upload_operation_refs',eligible);
    snapshot:=kb_control.publication_preflight_snapshot_v1(p_space,NULL,
        jsonb_build_object('revision','0','selection',selection),policy)->'snapshot';
    IF snapshot->'blockers'<>'[]'::jsonb OR (SELECT array_agg((s->>'source_version_ref')::uuid ORDER BY s->>'source_version_ref')
        FROM jsonb_array_elements(snapshot->'sources') s) IS DISTINCT FROM included
       OR (SELECT array_agg((s->>'source_version_ref')::uuid ORDER BY s->>'source_version_ref')
        FROM jsonb_array_elements(snapshot->'sources') s WHERE (s->>'pending_use')::boolean) IS DISTINCT FROM versions
    THEN RETURN '{}'; END IF;
    digest:=sha256(kb_catalog.canonical_json_v1(jsonb_build_object('offered',p_operations,'origin',origin,'snapshot_digest',snapshot->'snapshot_digest')));
    PERFORM kb_control.freeze_publication_v1(p_ref,p_space,snapshot,digest,origin,p_caller);
    RETURN eligible;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.offer_rule_uploads_v1(uuid,uuid,uuid,uuid[],bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.offer_rule_uploads_v1(uuid,uuid,uuid,uuid[],bigint) TO kb_control_service;
RESET ROLE;
