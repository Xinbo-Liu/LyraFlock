-- 认证入口产生主体，知识核心决定组织、归属、ACL 和管理职责；NULL 只用于受信宿主维护。
SET LOCAL ROLE kb_catalog_owner;
-- 受管宿主只在选定空间内分页读取当前头版本，每次只交付一个需补读的来源。
CREATE FUNCTION kb_catalog.visual_backfill_candidate_v1(p_space uuid,p_after uuid,p_source uuid)
RETURNS TABLE(source_ref uuid,source_version_ref uuid,manifest_bytes bytea,rights_basis jsonb,rights_declaration jsonb)
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    IF SESSION_USER <> 'kb_control_service' OR p_space IS NULL
       OR pg_catalog.current_setting('transaction_read_only') <> 'on'
       OR pg_catalog.current_setting('kb_control.space_ref',true) IS DISTINCT FROM p_space::text THEN
        RAISE EXCEPTION USING MESSAGE='management_read_forbidden';
    END IF;
    RETURN QUERY SELECT s.source_ref,v.source_version_ref,p.manifest_canonical_bytes,v.rights_basis_record,v.rights_declaration_record
      FROM kb_catalog.source s JOIN kb_catalog.source_version v
        ON (v.space_ref,v.source_version_ref)=(s.space_ref,s.current_source_version_ref)
      JOIN kb_catalog.import_package p ON (p.space_ref,p.import_package_ref)=(v.space_ref,v.import_package_ref)
     WHERE s.space_ref=p_space AND s.access_state='readable'
       AND (p_after IS NULL OR s.source_ref>p_after) AND (p_source IS NULL OR s.source_ref=p_source)
       AND (v.rights_expires_at IS NULL OR v.rights_expires_at>pg_catalog.statement_timestamp())
       AND EXISTS(SELECT 1 FROM kb_catalog.source_object o JOIN kb_catalog.document_parse_result r
                   ON (r.space_ref,r.source_object_ref)=(o.space_ref,o.source_object_ref)
                 WHERE (o.space_ref,o.source_version_ref)=(v.space_ref,v.source_version_ref)
                   AND (COALESCE((r.structure_counts#>>'{media_counts,skipped}')::bigint,0)>0
                       OR r.parser_identity->>'coverage_contract' IS DISTINCT FROM 'text_and_media/v2'))
     ORDER BY s.source_ref LIMIT 1;
END $$;
REVOKE ALL ON FUNCTION kb_catalog.visual_backfill_candidate_v1(uuid,uuid,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.visual_backfill_candidate_v1(uuid,uuid,uuid) TO kb_control_owner,kb_control_service;

CREATE FUNCTION kb_catalog.source_policy_bindings_v1(p_space_ref uuid,p_source_ref uuid,p_current_only boolean DEFAULT false)
RETURNS TABLE(acl_policy_ref uuid,acl_policy_version bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT object.directory_acl_policy_ref,object.directory_acl_policy_version
      FROM kb_catalog.source_object object JOIN kb_catalog.source_version version
        ON (version.space_ref,version.source_version_ref)=(object.space_ref,object.source_version_ref)
      JOIN kb_catalog.source source ON (source.space_ref,source.source_ref)=(version.space_ref,version.source_ref)
     WHERE version.space_ref=p_space_ref AND version.source_ref=p_source_ref
       AND (NOT p_current_only OR version.source_version_ref=source.current_source_version_ref)
    UNION
    SELECT binding.acl_policy_ref,binding.acl_policy_version
      FROM kb_catalog.material_acl_binding binding JOIN kb_catalog.material material
        ON (material.space_ref,material.material_ref)=(binding.space_ref,binding.material_ref)
      JOIN kb_catalog.source_version version
        ON (version.space_ref,version.source_version_ref)=(material.space_ref,material.source_version_ref)
      JOIN kb_catalog.source source ON (source.space_ref,source.source_ref)=(version.space_ref,version.source_ref)
     WHERE version.space_ref=p_space_ref AND version.source_ref=p_source_ref
       AND (NOT p_current_only OR version.source_version_ref=source.current_source_version_ref);
$$;
CREATE FUNCTION kb_catalog.assign_source_policy_v1(p_space_ref uuid,p_source_ref uuid,p_policy_ref uuid,
    p_policy_version bigint,p_access_revision bigint,p_operation_ref uuid) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    IF p_access_revision<=0 OR p_operation_ref IS NULL THEN
        RAISE EXCEPTION USING MESSAGE='source_policy_assignment_identity_invalid';
    END IF;
    UPDATE kb_catalog.source SET assigned_acl_policy_ref=p_policy_ref,assigned_acl_policy_version=p_policy_version
     WHERE space_ref=p_space_ref AND source_ref=p_source_ref;
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='source_policy_binding_missing'; END IF;
    UPDATE kb_catalog.source_object object
       SET directory_acl_policy_ref=p_policy_ref,directory_acl_policy_version=p_policy_version
      FROM kb_catalog.source_version version
     WHERE (version.space_ref,version.source_version_ref)=(object.space_ref,object.source_version_ref)
       AND version.space_ref=p_space_ref AND version.source_ref=p_source_ref;
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='source_policy_binding_missing'; END IF;
    UPDATE kb_catalog.material_acl_binding binding
       SET acl_policy_ref=p_policy_ref,acl_policy_version=p_policy_version,
           effective_access_revision=p_access_revision,updated_operation_ref=p_operation_ref,
           updated_at=pg_catalog.clock_timestamp()
      FROM kb_catalog.material material JOIN kb_catalog.source_version version
        ON (version.space_ref,version.source_version_ref)=(material.space_ref,material.source_version_ref)
     WHERE (binding.space_ref,binding.material_ref)=(material.space_ref,material.material_ref)
       AND version.space_ref=p_space_ref AND version.source_ref=p_source_ref;
END;
$$;
REVOKE ALL ON FUNCTION kb_catalog.source_policy_bindings_v1(uuid,uuid,boolean),
    kb_catalog.assign_source_policy_v1(uuid,uuid,uuid,bigint,bigint,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.source_policy_bindings_v1(uuid,uuid,boolean),
    kb_catalog.assign_source_policy_v1(uuid,uuid,uuid,bigint,bigint,uuid) TO kb_control_owner;

CREATE FUNCTION kb_catalog.source_owned_by_actor_v1(p_space_ref uuid,p_source_ref uuid,p_authority jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT EXISTS(SELECT 1 FROM kb_catalog.source source
        WHERE (source.space_ref,source.source_ref)=(p_space_ref,p_source_ref)
          AND (p_authority IS NULL OR (source.owner_identity_source,source.owner_ref)=
              (p_authority#>>'{actor,identity_source}',p_authority#>>'{actor,user_account_ref}')));
$$;
CREATE FUNCTION kb_catalog.source_visible_v1(p_space_ref uuid,p_source_ref uuid,p_authority jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT COALESCE((SELECT kb_catalog.source_version_visible_v1(
        source.space_ref,source.current_source_version_ref,p_authority->'actor') FROM kb_catalog.source source
        WHERE (source.space_ref,source.source_ref)=(p_space_ref,p_source_ref)),false);
$$;
CREATE FUNCTION kb_catalog.material_owned_by_actor_v1(p_space_ref uuid,p_material_ref uuid,p_authority jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT COALESCE((SELECT kb_catalog.source_owned_by_actor_v1(p_space_ref,version.source_ref,p_authority)
        FROM kb_catalog.material material JOIN kb_catalog.source_version version
          ON (version.space_ref,version.source_version_ref)=(material.space_ref,material.source_version_ref)
        WHERE (material.space_ref,material.material_ref)=(p_space_ref,p_material_ref)),false);
$$;
REVOKE ALL ON FUNCTION kb_catalog.source_owned_by_actor_v1(uuid,uuid,jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION kb_catalog.source_visible_v1(uuid,uuid,jsonb) FROM PUBLIC;
REVOKE ALL ON FUNCTION kb_catalog.material_owned_by_actor_v1(uuid,uuid,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.source_owned_by_actor_v1(uuid,uuid,jsonb),
    kb_catalog.source_visible_v1(uuid,uuid,jsonb),
    kb_catalog.material_owned_by_actor_v1(uuid,uuid,jsonb) TO kb_control_owner;

SET LOCAL ROLE kb_control_owner;
CREATE FUNCTION kb_control.require_management_access_context_v1(p_authority jsonb,p_space_ref uuid,
    p_command_type text,p_payload jsonb) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    audience text;
    organization text;
BEGIN
    IF p_authority IS NULL THEN
        IF p_command_type IN ('space.usage_rule.set.v1','source.rights.confirm.v1') THEN
            RAISE EXCEPTION USING MESSAGE='management_access_context_invalid';
        END IF;
        RETURN;
    END IF;
    IF p_authority ? 'rule_operation_ref'
       OR COALESCE(p_authority->>'role' NOT IN ('platform_admin','organization_admin','member'),true)
       OR COALESCE(p_authority#>>'{actor,identity_source}' NOT IN ('workbench'),true)
       OR COALESCE(length(p_authority#>>'{actor,user_account_ref}') NOT BETWEEN 1 AND 256,true)
       OR COALESCE(length(p_authority#>>'{actor,organization_context_ref}') NOT BETWEEN 1 AND 256,true)
       OR pg_catalog.jsonb_typeof(p_authority#>'{actor,department_refs}') IS DISTINCT FROM 'array'
       OR pg_catalog.jsonb_typeof(p_authority#>'{actor,position_refs}') IS DISTINCT FROM 'array'
       OR pg_catalog.jsonb_typeof(p_authority#>'{actor,effective_scope_refs}') IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION USING MESSAGE='management_access_context_invalid';
    END IF;
    IF p_command_type='read_spaces' THEN RETURN; END IF;
    IF p_command_type IN ('space.usage_rule.set.v1','source.rights.confirm.v1')
       AND (p_payload->>'operator_identity_source',p_payload->>'operator_ref') IS DISTINCT FROM
           (p_authority#>>'{actor,identity_source}',p_authority#>>'{actor,user_account_ref}') THEN
        RAISE EXCEPTION USING MESSAGE='management_access_context_invalid';
    END IF;
    IF p_command_type='space.register.v1' THEN
        audience:=p_payload->>'audience_kind';
        organization:=p_payload->>'organization_context_ref';
    ELSE
        SELECT registry.audience_kind,registry.organization_context_ref INTO audience,organization
          FROM kb_control.space_registry registry WHERE registry.space_ref=p_space_ref;
    END IF;
    IF audience IS NULL OR (audience='organization_private'
        AND organization IS DISTINCT FROM p_authority#>>'{actor,organization_context_ref}'
        AND p_authority->>'role'<>'platform_admin')
       OR (audience='platform_public' AND p_command_type<>'read'
           AND p_authority->>'role'<>'platform_admin') THEN
        RAISE EXCEPTION USING MESSAGE='management_access_denied';
    END IF;
    IF p_command_type='read' THEN RETURN; END IF;
    IF p_command_type='import_package.accept.v1' THEN RETURN; END IF;
    IF p_command_type IN ('source.recycle.v1','source.restore.v1','source.revoke.v1','source_access.assign.v1') THEN
        IF audience='platform_public' AND p_command_type<>'source_access.assign.v1' THEN RETURN; END IF;
        IF p_authority->>'role'<>'member' THEN
            RETURN;
        END IF;
        IF NOT kb_catalog.source_owned_by_actor_v1(p_space_ref,(p_payload->>'source_ref')::uuid,p_authority) THEN
            RAISE EXCEPTION USING MESSAGE='management_access_denied';
        END IF;
        RETURN;
    END IF;
    -- 成员只管理本人材料；管理员的目标组织已在空间边界核验。
    IF p_command_type='material_access.assign.v1' THEN
        IF p_authority->>'role'='member'
           AND NOT kb_catalog.material_owned_by_actor_v1(p_space_ref,(p_payload->>'material_ref')::uuid,p_authority) THEN
            RAISE EXCEPTION USING MESSAGE='management_access_denied';
        END IF;
        RETURN;
    END IF;
    IF p_authority->>'role'='member' OR p_command_type NOT IN (
        'space.register.v1','space.close.v1','space.usage_rule.set.v1','source.rights.confirm.v1',
        'evaluation_dataset.prepare.v1','space.publication.v1',
        'knowledge_version.build.v1','knowledge_version.evaluate.v1','knowledge_version.activate.v1',
        'knowledge_version.deactivate.v1','knowledge_version.delete.v1','build_attempt.cancel.v1') THEN
        RAISE EXCEPTION USING MESSAGE='management_access_denied';
    END IF;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.require_management_access_context_v1(jsonb,uuid,text,jsonb) FROM PUBLIC;

CREATE FUNCTION kb_control.management_operation_visible_v1(p_operation_ref uuid,p_authority jsonb) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT p_authority IS NULL OR EXISTS(
        SELECT 1 FROM kb_control.operation operation
        JOIN kb_control.space_registry registry ON registry.space_ref=operation.space_ref
        WHERE operation.operation_ref=p_operation_ref
          AND (registry.organization_context_ref=p_authority#>>'{actor,organization_context_ref}'
               OR registry.audience_kind='platform_public' OR p_authority->>'role'='platform_admin')
          AND ((operation.accepted_authority#>>'{actor,identity_source}',
                operation.accepted_authority#>>'{actor,user_account_ref}',
                operation.accepted_authority#>>'{actor,organization_context_ref}')=
               (p_authority#>>'{actor,identity_source}',p_authority#>>'{actor,user_account_ref}',
                p_authority#>>'{actor,organization_context_ref}')
               OR (p_authority->>'role'<>'member'
                   AND (registry.audience_kind<>'platform_public' OR p_authority->>'role'='platform_admin'))));
$$;
REVOKE ALL ON FUNCTION kb_control.management_operation_visible_v1(uuid,jsonb) FROM PUBLIC;

-- 管理目录只返回字段经过限定的业务状态，不返回任务载荷、凭据或资料正文。
SET LOCAL ROLE kb_catalog_owner;
CREATE INDEX source_object_content_lookup ON kb_catalog.source_object (space_ref, object_digest, source_version_ref);
-- 来源关系按已登记使用依据的版本及其必要前序判定；仅上传未确认版本不改变原集合。
CREATE FUNCTION kb_catalog.pending_source_use_versions_v1(p_space_ref uuid, p_observed_at timestamptz)
RETURNS TABLE(source_ref uuid, source_version_ref uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT item.source_ref,item.source_version_ref
      FROM kb_catalog.project_source_currentness_v1(p_space_ref,p_observed_at,ARRAY[]::uuid[]) item
     WHERE item.pending_use AND (NOT item.governed OR item.currentness IN ('current','future_effective'));
$$;
REVOKE ALL ON FUNCTION kb_catalog.pending_source_use_versions_v1(uuid,timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.pending_source_use_versions_v1(uuid,timestamptz) TO kb_control_owner;

CREATE FUNCTION kb_catalog.read_management_items_v1(p_view text, p_space_ref uuid, p_subject_ref uuid,
    p_after_ref uuid, p_limit integer, p_content_digest text, p_authority jsonb DEFAULT NULL::jsonb)
RETURNS TABLE(record_ref uuid, record jsonb)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' SET "TimeZone" TO 'UTC' AS $$
BEGIN
    IF SESSION_USER <> 'kb_control_service' OR p_space_ref IS NULL OR p_limit NOT BETWEEN 1 AND 51
       OR pg_catalog.current_setting('transaction_read_only') <> 'on'
       OR pg_catalog.current_setting('kb_control.space_ref', true) IS DISTINCT FROM p_space_ref::text THEN
        RAISE EXCEPTION USING MESSAGE = 'management_read_forbidden';
    END IF;
    IF p_view IN ('sources','source','recycle','content_match') THEN
        RETURN QUERY SELECT source.source_ref, pg_catalog.jsonb_build_object(
            'source_ref',source.source_ref,
            'source_label',CASE WHEN access.visible OR access.owned OR access.managed THEN source.source_label ELSE '私密资料' END,
            'classification',source.classification,'owned',access.owned,'content_visible',access.visible,
            'owner',CASE WHEN access.visible OR access.owned OR access.managed THEN pg_catalog.jsonb_build_object(
                'identity_source',source.owner_identity_source,'ref',source.owner_ref) ELSE NULL END,
            'state',source.access_state,'current_source_version_ref',source.current_source_version_ref,
            '_version_created_at',current_version.created_at,
            'version_label',CASE WHEN access.visible OR access.owned OR access.managed THEN current_version.version_label ELSE '' END,
            'rights_expires_at',current_version.rights_expires_at,
            'rights_state',CASE WHEN current_version.rights_basis_ref IS NULL THEN 'pending_confirmation'
                               WHEN current_version.rights_expires_at<=pg_catalog.statement_timestamp() THEN 'expired'
                               ELSE 'confirmed' END,
            'content_retention_state',CASE WHEN EXISTS(
                SELECT 1 FROM kb_catalog.source_object AS object
                 WHERE (object.space_ref,object.source_version_ref)=
                     (p_space_ref,current_version.source_version_ref)) THEN 'retained' ELSE 'unknown' END,
            'recycled_at',source.recycled_at,'purge_after',source.purge_after,'recycle_operation_ref',source.recycle_operation_ref,
            'version_count',(SELECT count(*) FROM kb_catalog.source_version AS version
                            WHERE version.space_ref=p_space_ref AND version.source_ref=source.source_ref),
            'size_bytes',CASE WHEN access.visible OR access.owned OR access.managed THEN COALESCE((
                           SELECT sum(object.size_bytes) FROM kb_catalog.source_object AS object
                           JOIN kb_catalog.source_version AS version ON version.space_ref=object.space_ref
                            AND version.source_version_ref=object.source_version_ref
                           WHERE version.space_ref=p_space_ref AND version.source_ref=source.source_ref),0) ELSE NULL END)
          FROM kb_catalog.source AS source JOIN kb_catalog.source_version AS current_version
            ON (current_version.space_ref,current_version.source_version_ref)=(source.space_ref,source.current_source_version_ref)
          CROSS JOIN LATERAL (SELECT p_authority->>'role'<>'member' AS managed,
              p_authority IS NULL OR (source.owner_identity_source,source.owner_ref)=
                  (p_authority#>>'{actor,identity_source}',p_authority#>>'{actor,user_account_ref}') AS owned,
              kb_catalog.source_version_visible_v1(p_space_ref,source.current_source_version_ref,p_authority->'actor')
                  AS visible) access
         WHERE source.space_ref=p_space_ref
           AND (access.owned OR (p_view<>'content_match' AND access.visible) OR access.managed)
           AND (p_subject_ref IS NULL OR source.source_ref=p_subject_ref)
           AND (p_content_digest IS NULL OR EXISTS(
               SELECT 1 FROM kb_catalog.source_object AS object
                JOIN kb_catalog.source_version AS version
                  ON (version.space_ref,version.source_version_ref)=(object.space_ref,object.source_version_ref)
                WHERE version.space_ref=p_space_ref AND version.source_ref=source.source_ref
                  AND object.object_digest=pg_catalog.decode(pg_catalog.substr(p_content_digest,8),'hex')))
           AND (p_view='content_match' OR source.access_state=CASE WHEN p_view='recycle' THEN 'recycled' ELSE 'readable' END)
           AND (p_after_ref IS NULL OR source.source_ref<p_after_ref)
         ORDER BY source.source_ref DESC LIMIT p_limit;
    ELSIF p_view='evaluation_sources' THEN
        RETURN QUERY SELECT version.source_version_ref,pg_catalog.jsonb_build_object(
            'source_ref',source.source_ref,'source_version_ref',version.source_version_ref,
            'source_label',source.source_label,'version_label',version.version_label)
          FROM kb_catalog.resolve_source_currentness_v1(p_space_ref,pg_catalog.statement_timestamp()) AS resolved
          JOIN kb_catalog.source_version AS version
            ON (version.space_ref,version.source_version_ref)=(p_space_ref,resolved.source_version_ref)
          JOIN kb_catalog.source AS source
            ON (source.space_ref,source.source_ref)=(p_space_ref,resolved.source_ref)
         WHERE resolved.currentness='current' AND resolved.access_state='readable'
           AND kb_catalog.source_version_visible_v1(p_space_ref,version.source_version_ref,p_authority->'actor')
           AND (p_subject_ref IS NULL OR source.source_ref=p_subject_ref)
           AND (p_after_ref IS NULL OR version.source_version_ref<p_after_ref)
         ORDER BY version.source_version_ref DESC LIMIT p_limit;
    ELSIF p_view='pending_use' THEN
        RETURN QUERY SELECT version.source_version_ref,pg_catalog.jsonb_build_object(
            'source_ref',version.source_ref,'source_version_ref',version.source_version_ref,
            'source_label',source.source_label,'version_label',version.version_label,
            'import_package_ref',version.import_package_ref,'created_at',version.created_at)
          FROM kb_catalog.pending_source_use_versions_v1(p_space_ref,pg_catalog.statement_timestamp()) AS pending
          JOIN kb_catalog.source_version AS version
            ON (version.space_ref,version.source_version_ref)=(p_space_ref,pending.source_version_ref)
          JOIN kb_catalog.source AS source
            ON (source.space_ref,source.source_ref)=(p_space_ref,pending.source_ref)
         WHERE (p_subject_ref IS NULL OR version.source_ref=p_subject_ref)
           AND (p_authority IS NULL OR p_authority->>'role'<>'member'
                OR kb_catalog.source_owned_by_actor_v1(p_space_ref,version.source_ref,p_authority))
           AND (p_after_ref IS NULL OR version.source_version_ref<p_after_ref)
         ORDER BY version.source_version_ref DESC LIMIT p_limit;
    ELSIF p_view='source_versions' THEN
        RETURN QUERY SELECT version.source_version_ref, pg_catalog.jsonb_build_object(
            'source_ref',version.source_ref,'source_version_ref',version.source_version_ref,
            'version_label',CASE WHEN access.visible OR access.owned OR access.managed THEN version.version_label ELSE '' END,
            'rights_expires_at',version.rights_expires_at,
            'rights_state',CASE WHEN version.rights_basis_ref IS NULL THEN 'pending_confirmation'
                               WHEN version.rights_expires_at<=pg_catalog.statement_timestamp() THEN 'expired'
                               ELSE 'confirmed' END,
            'content_retention_state',CASE WHEN EXISTS(
                SELECT 1 FROM kb_catalog.source_object AS object
                 WHERE (object.space_ref,object.source_version_ref)=
                     (p_space_ref,version.source_version_ref)) THEN 'retained' ELSE 'unknown' END,
            'import_package_ref',version.import_package_ref,'created_at',version.created_at,
            'rights_confirmation',CASE WHEN access.visible OR access.owned OR access.managed THEN jsonb_build_object('upload_operation_ref',NULL)||version.rights_confirmation_record END)
          FROM kb_catalog.source_version AS version
          CROSS JOIN LATERAL (SELECT p_authority->>'role'<>'member' AS managed,
              kb_catalog.source_owned_by_actor_v1(p_space_ref,version.source_ref,p_authority) AS owned,
              kb_catalog.source_version_visible_v1(p_space_ref,version.source_version_ref,p_authority->'actor')
                  AS visible) access
         WHERE version.space_ref=p_space_ref AND version.source_ref=p_subject_ref
           AND (access.visible OR access.owned OR p_authority->>'role'<>'member')
           AND (p_after_ref IS NULL OR version.source_version_ref<p_after_ref)
         ORDER BY version.source_version_ref DESC LIMIT p_limit;
    ELSIF p_view='imports' THEN
        RETURN QUERY SELECT package.import_package_ref, pg_catalog.jsonb_build_object(
            'import_package_ref',package.import_package_ref,'manifest_digest','sha256:'||pg_catalog.encode(package.manifest_digest,'hex'),
            'state',package.state,'stage',package.processing_stage,'object_count',package.object_count,
            'size_bytes',package.total_size_bytes,'revision',package.processing_revision::text,
            'failure_codes',package.terminal_failure_codes,'finished_at',package.finished_at,
            'operation_ref',COALESCE(package.processing_operation_ref,package.terminal_operation_ref))
          FROM kb_catalog.import_package AS package WHERE package.space_ref=p_space_ref
           AND (p_authority IS NULL OR p_authority->>'role'<>'member' OR (package.producer_identity_source,package.producer_ref)=
               (p_authority#>>'{actor,identity_source}',p_authority#>>'{actor,user_account_ref}'))
           AND (p_after_ref IS NULL OR package.import_package_ref<p_after_ref)
         ORDER BY package.import_package_ref DESC LIMIT p_limit;
    ELSIF p_view='analysis' THEN
        RETURN QUERY SELECT parsed.document_parse_result_ref, pg_catalog.jsonb_build_object(
            'source_ref',version.source_ref,'source_version_ref',version.source_version_ref,'source_object_ref',object.source_object_ref,
            'state',parsed.state,'termination_code',parsed.termination_code,'structure_counts',parsed.structure_counts,
            'locator_rebuild_failure_count',parsed.locator_rebuild_failure_count,'media_type',object.media_type,
            'size_bytes',object.size_bytes,'original_filename',object.original_filename,'created_at',parsed.created_at,
            'coverage_verified',COALESCE(parsed.parser_identity->>'coverage_contract'='text_and_media/v2',false))
          FROM kb_catalog.document_parse_result AS parsed JOIN kb_catalog.source_object AS object
            ON (object.space_ref,object.source_object_ref)=(parsed.space_ref,parsed.source_object_ref)
          JOIN kb_catalog.source_version AS version
            ON (version.space_ref,version.source_version_ref)=(object.space_ref,object.source_version_ref)
         WHERE version.space_ref=p_space_ref AND version.import_package_ref=p_subject_ref
           AND (p_authority->>'role'<>'member' OR kb_catalog.source_owned_by_actor_v1(p_space_ref,version.source_ref,p_authority)
                OR kb_catalog.source_version_visible_v1(p_space_ref,version.source_version_ref,p_authority->'actor'))
           AND (p_after_ref IS NULL OR parsed.document_parse_result_ref<p_after_ref)
         ORDER BY parsed.document_parse_result_ref DESC LIMIT p_limit;
    ELSE
        RAISE EXCEPTION USING MESSAGE = 'management_view_invalid';
    END IF;
END;
$$;
REVOKE ALL ON FUNCTION kb_catalog.read_management_items_v1(text,uuid,uuid,uuid,integer,text,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.read_management_items_v1(text,uuid,uuid,uuid,integer,text,jsonb) TO kb_control_owner;

SET LOCAL ROLE kb_control_owner;
CREATE FUNCTION kb_control.read_management_page_v1(p_view text, p_organization_context_ref text, p_space_ref uuid,
    p_subject_ref uuid, p_after_ref uuid, p_limit integer, p_content_digest text, p_authority jsonb DEFAULT NULL::jsonb)
RETURNS TABLE(record_ref uuid, record jsonb)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' SET "TimeZone" TO 'UTC' AS $$
BEGIN
    IF SESSION_USER <> 'kb_control_service' OR pg_catalog.current_setting('transaction_read_only') <> 'on'
       OR p_view IS NULL OR p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 50
       OR p_organization_context_ref IS NULL OR length(p_organization_context_ref) NOT BETWEEN 1 AND 256
       OR (p_view='spaces') IS DISTINCT FROM (p_space_ref IS NULL)
       OR (p_subject_ref IS NULL AND p_view IN ('source','source_versions','source_access','analysis',
                                               'operation_tasks','source_release_candidates'))
       OR (p_subject_ref IS NOT NULL AND p_view NOT IN ('source','source_versions','source_access','analysis',
                                               'operation_tasks','evaluation_datasets','evaluation_sources',
                                               'build_preparation','versions','pending_use','content_match',
                                               'source_release_candidates'))
       OR (p_view='content_match') IS DISTINCT FROM (p_content_digest IS NOT NULL)
       OR (p_content_digest IS NOT NULL AND p_content_digest !~ '^sha256:[0-9a-f]{64}$') THEN
        RAISE EXCEPTION USING MESSAGE = 'management_read_forbidden';
    END IF;
    IF p_authority IS NOT NULL AND p_authority#>>'{actor,organization_context_ref}'
       IS DISTINCT FROM p_organization_context_ref THEN
        RAISE EXCEPTION USING MESSAGE='management_access_denied';
    END IF;
    PERFORM kb_control.require_management_access_context_v1(p_authority,NULL,'read_spaces',NULL);
    IF p_view IN ('spaces','space') THEN
        RETURN QUERY SELECT registry.space_ref, pg_catalog.jsonb_build_object(
            'space_ref',registry.space_ref,'audience_kind',registry.audience_kind,'state',registry.state,
            'organization_context_ref',registry.organization_context_ref,
            'access_revision',registry.access_revision::text,'pending_access_revision',registry.pending_access_revision::text,
            'active_knowledge_version_ref',registry.active_knowledge_version_ref,'use_context',registry.use_context,
            'usage_rule_revision',registry.usage_rule_revision::text,'usage_rule',
                jsonb_build_object('auto_publish_new_sources',false)||registry.usage_rule,
            'needs_refresh',CASE WHEN p_view='space' THEN EXISTS(
                -- 先按操作去重，再汇总进度，避免谓词下推使每条待办重复扫描同组任务。
                WITH unfinished AS MATERIALIZED (
                    SELECT operation.operation_ref FROM kb_control.operation AS operation
                     WHERE operation.space_ref=registry.space_ref AND operation.state IN ('accepted','running','result_unknown')
                    UNION SELECT task.operation_ref FROM kb_control.outbox AS task
                     WHERE task.space_ref=registry.space_ref AND task.state<>'succeeded'
                ) SELECT 1 FROM unfinished
                  WHERE kb_control.management_operation_visible_v1(unfinished.operation_ref,p_authority)
                    AND (kb_control.operation_progress_v1(unfinished.operation_ref,p_authority)->>'needs_refresh')::boolean
            ) ELSE NULL END)
          FROM kb_control.space_registry AS registry
         WHERE (registry.organization_context_ref=p_organization_context_ref OR registry.audience_kind='platform_public'
                OR p_authority->>'role'='platform_admin')
           AND (p_space_ref IS NULL OR registry.space_ref=p_space_ref)
           AND (p_after_ref IS NULL OR registry.space_ref<p_after_ref)
         ORDER BY registry.space_ref DESC LIMIT p_limit+1;
        RETURN;
    END IF;
    IF NOT EXISTS(SELECT 1 FROM kb_control.space_registry AS registry WHERE registry.space_ref=p_space_ref
                   AND (registry.organization_context_ref=p_organization_context_ref OR registry.audience_kind='platform_public'
                        OR p_authority->>'role'='platform_admin')) THEN
        RETURN;
    END IF;
    PERFORM pg_catalog.set_config('kb_control.space_ref',p_space_ref::text,true);
    PERFORM kb_control.require_management_access_context_v1(p_authority,p_space_ref,'read',NULL);
    IF p_authority->>'role'='member' AND p_view IN (
        'build_preparation','source_release_candidates') THEN RETURN; END IF;
    IF p_view='evaluation_datasets' AND p_subject_ref IS NOT NULL AND NOT kb_catalog.source_visible_v1(
        p_space_ref,p_subject_ref,p_authority) THEN RETURN; END IF;
    IF p_view IN ('sources','source','recycle','source_versions','imports','analysis','content_match','pending_use','evaluation_sources') THEN
        RETURN QUERY SELECT item.record_ref,(item.record - '_version_created_at')
            || CASE WHEN item.record ? 'owner' THEN pg_catalog.jsonb_build_object(
            'visibility',CASE WHEN item.record->'owner'<>'null'::jsonb THEN (
                -- 目录只给出范围摘要；归属人和管理范围内的管理员通过 source_access 查看完整分享目标。
                SELECT CASE WHEN count(*)<>1 THEN 'custom'
                    WHEN bool_and(policy.expires_at IS NULL AND policy.effective_at<=pg_catalog.statement_timestamp()
                        AND pg_catalog.cardinality(policy.required_scope_refs)=0
                        AND policy.deny_user_account_refs='[]'::jsonb AND policy.deny_department_refs='[]'::jsonb
                        AND policy.deny_position_refs='[]'::jsonb AND policy.allow_position_refs='[]'::jsonb) THEN
                        CASE WHEN bool_and(policy.policy_kind='space_authenticated') THEN 'space_authenticated'
                             WHEN bool_and(policy.allow_user_account_refs=pg_catalog.jsonb_build_array(item.record->'owner')
                                 AND policy.allow_department_refs='[]'::jsonb) THEN 'owner_only'
                             WHEN bool_and(pg_catalog.jsonb_array_length(policy.allow_user_account_refs)
                                 + pg_catalog.jsonb_array_length(policy.allow_department_refs)>0) THEN 'selected'
                             ELSE 'custom' END
                    ELSE 'custom' END
                  FROM kb_catalog.source_policy_bindings_v1(p_space_ref,item.record_ref,true) binding
                  JOIN kb_control.acl_policy policy ON
                    (policy.space_ref,policy.acl_policy_ref,policy.policy_version)=
                    (p_space_ref,binding.acl_policy_ref,binding.acl_policy_version)
            ) ELSE NULL END) ELSE '{}'::jsonb END
            || CASE WHEN item.record ? 'owner' THEN pg_catalog.jsonb_build_object(
                'restore_reason',CASE WHEN p_view='recycle' THEN COALESCE(kb_control.source_restore_reason_v1(
                    p_space_ref,item.record_ref,pg_catalog.statement_timestamp(),p_authority),'available') ELSE NULL END
            ) ELSE '{}'::jsonb END
            || CASE WHEN item.record ? 'content_retention_state' THEN pg_catalog.jsonb_build_object(
                'content_retention_state',CASE
                    WHEN COALESCE(item.record->>'_version_created_at',item.record->>'created_at') IS NULL THEN 'unknown'
                    WHEN deletion.failed THEN 'unknown'
                    WHEN deletion.total>0 AND NOT deletion.complete THEN 'pending_deletion'
                    WHEN deletion.total>0 THEN CASE WHEN item.record->>'content_retention_state'='unknown'
                        THEN 'deleted' ELSE 'unknown' END
                    ELSE item.record->>'content_retention_state' END) ELSE '{}'::jsonb END
          FROM kb_catalog.read_management_items_v1(
            p_view,p_space_ref,p_subject_ref,p_after_ref,p_limit+1,p_content_digest,p_authority) AS item
          CROSS JOIN LATERAL (
              -- 关系删除义务锚定原操作；复用操作索引汇总全部目标，不逐行扫描历史义务。
              -- 零对象本身不证明清退；旧的整源/空间义务不能覆盖其后创建的版本。
              SELECT count(*) AS total,
                  bool_or(obligation.state='failed' OR task.outbox_ref IS NULL
                      OR task.state IN ('failed','result_unknown')) AS failed,
                  bool_and(obligation.state='succeeded' AND task.state='succeeded') AS complete
                FROM kb_control.deletion_obligation AS relation
                JOIN kb_control.deletion_obligation AS obligation
                  ON obligation.created_operation_ref=relation.created_operation_ref AND obligation.space_ref=p_space_ref
                LEFT JOIN kb_control.outbox AS task ON task.outbox_ref=obligation.outbox_ref
               WHERE item.record ? 'content_retention_state' AND relation.space_ref=p_space_ref
                 AND relation.target_kind='postgres_relation'
                 AND relation.created_at>=COALESCE(item.record->>'_version_created_at',
                                                  item.record->>'created_at')::timestamptz
                 AND ((relation.trigger_object_kind='source_version' AND relation.trigger_object_ref=
                       COALESCE(item.record->>'current_source_version_ref',item.record->>'source_version_ref'))
                   OR (relation.trigger_object_kind='source_lineage'
                       AND relation.trigger_object_ref=item.record->>'source_ref')
                   OR (relation.trigger_object_kind='space' AND relation.trigger_object_ref=p_space_ref::text))
          ) AS deletion;
    ELSIF p_view='source_access' THEN
        IF p_authority->>'role'='member'
           AND NOT kb_catalog.source_owned_by_actor_v1(p_space_ref,p_subject_ref,p_authority) THEN RETURN; END IF;
        RETURN QUERY
        WITH policies AS MATERIALIZED (
            SELECT policy.* FROM kb_catalog.source_policy_bindings_v1(p_space_ref,p_subject_ref,true) binding
            JOIN kb_control.acl_policy policy ON
                (policy.space_ref,policy.acl_policy_ref,policy.policy_version)=
                (p_space_ref,binding.acl_policy_ref,binding.acl_policy_version)
        )
        SELECT p_subject_ref,pg_catalog.jsonb_build_object(
            'source_ref',p_subject_ref,'policy_count',(SELECT count(*) FROM policies),
            'policy',CASE WHEN (SELECT count(*) FROM policies)=1 THEN
                (SELECT pg_catalog.jsonb_build_object(
                    'policy_kind',policy.policy_kind,
                    'allow',pg_catalog.jsonb_build_object(
                        'user_account_refs',policy.allow_user_account_refs,
                        'department_refs',policy.allow_department_refs,'position_refs',policy.allow_position_refs),
                    'deny',pg_catalog.jsonb_build_object(
                        'user_account_refs',policy.deny_user_account_refs,
                        'department_refs',policy.deny_department_refs,'position_refs',policy.deny_position_refs),
                    'required_scope_refs',policy.required_scope_refs,
                    'effective_at',policy.effective_at,'expires_at',policy.expires_at) FROM policies policy)
                ELSE NULL END)
        WHERE EXISTS(SELECT 1 FROM policies) AND (p_after_ref IS NULL OR p_subject_ref<p_after_ref);
    ELSIF p_view='evaluation_datasets' THEN
        RETURN QUERY
        WITH definitions AS MATERIALIZED (
            SELECT dataset.*,confirmed.created_at AS confirmed_at,draft.created_at AS drafted_at,
                pg_catalog.convert_from(confirmed.definition_canonical_bytes,'UTF8')::jsonb AS confirmed,
                pg_catalog.convert_from(draft.definition_canonical_bytes,'UTF8')::jsonb AS draft
              FROM kb_control.evaluation_dataset AS dataset
              LEFT JOIN kb_control.evaluation_definition AS confirmed ON
                (confirmed.space_ref,confirmed.dataset_ref,confirmed.definition_digest)=
                (dataset.space_ref,dataset.dataset_ref,dataset.current_definition_digest)
              LEFT JOIN kb_control.evaluation_definition AS draft ON
                (draft.space_ref,draft.dataset_ref,draft.definition_digest)=
                (dataset.space_ref,dataset.dataset_ref,dataset.current_draft_digest)
             WHERE dataset.space_ref=p_space_ref
               AND (p_after_ref IS NULL OR dataset.dataset_ref<p_after_ref)
        ), page AS MATERIALIZED (
            SELECT definition.* FROM definitions AS definition
             WHERE EXISTS(SELECT 1 FROM pg_catalog.jsonb_array_elements(
                    COALESCE(definition.confirmed->'source_preparations','[]'::jsonb)
                    || COALESCE(definition.draft->'source_preparations','[]'::jsonb)))
               AND NOT EXISTS(SELECT 1 FROM pg_catalog.jsonb_array_elements(
                    COALESCE(definition.confirmed->'source_preparations','[]'::jsonb)
                    || COALESCE(definition.draft->'source_preparations','[]'::jsonb)) AS source(value)
                    WHERE (p_authority IS NOT NULL AND NOT kb_catalog.source_version_visible_v1(
                        p_space_ref,(source.value->>'source_version_ref')::uuid,p_authority->'actor'))
                      OR (p_subject_ref IS NOT NULL AND NOT EXISTS(
                        SELECT 1 FROM kb_catalog.query_evidence_metadata_v1 AS metadata
                         WHERE metadata.space_ref=p_space_ref AND metadata.record_kind='source_version'
                           AND metadata.record_ref=source.value->>'source_version_ref'
                           AND metadata.record->>'source_ref'=p_subject_ref::text)))
             ORDER BY definition.dataset_ref DESC LIMIT p_limit+1
        )
        SELECT dataset.dataset_ref,pg_catalog.jsonb_build_object(
            'dataset_ref',dataset.dataset_ref,
            'definition_digest','sha256:'||encode(dataset.current_definition_digest,'hex'),
            'draft_digest','sha256:'||encode(dataset.current_draft_digest,'hex'),
            'dataset_role',COALESCE(dataset.draft,dataset.confirmed)#>>'{dataset_manifest,dataset_role}',
            'sample_count',COALESCE(pg_catalog.jsonb_array_length(dataset.confirmed#>'{dataset_manifest,samples}'),0),
            'draft_sample_count',COALESCE(pg_catalog.jsonb_array_length(dataset.draft#>'{dataset_manifest,samples}'),0),
            'source_version_ref',CASE WHEN pg_catalog.cardinality(sources.confirmed)=1 THEN sources.confirmed[1] END,
            'source_version_refs',sources.confirmed,'draft_source_version_refs',sources.draft,
            'available',dataset.confirmed IS NOT NULL AND readiness.confirmed
                AND kb_control.evaluation_sources_available_v1(p_space_ref,sources.confirmed,false),
            'draft_content_ready',CASE WHEN dataset.draft IS NOT NULL THEN readiness.draft END,
            'created_at',COALESCE(dataset.drafted_at,dataset.confirmed_at))
          FROM page AS dataset
          CROSS JOIN LATERAL (
            SELECT ARRAY(SELECT DISTINCT (source.value->>'source_version_ref')::uuid
                FROM pg_catalog.jsonb_array_elements(dataset.confirmed->'source_preparations') AS source(value)
                ORDER BY 1) AS confirmed,
                ARRAY(SELECT DISTINCT (source.value->>'source_version_ref')::uuid
                FROM pg_catalog.jsonb_array_elements(dataset.draft->'source_preparations') AS source(value)
                ORDER BY 1) AS draft
          ) AS sources
          CROSS JOIN LATERAL (
            SELECT COALESCE(pg_catalog.jsonb_array_length(dataset.confirmed->'objects')>0,false)
                AND NOT EXISTS(SELECT 1 FROM pg_catalog.jsonb_array_elements(dataset.confirmed->'objects') AS required(value)
                LEFT JOIN kb_control.evaluation_definition_object AS object ON
                  (object.space_ref,object.dataset_ref,object.definition_digest,object.object_kind,object.object_ref)=
                  (p_space_ref,dataset.dataset_ref,dataset.current_definition_digest,
                   required.value->>'kind',(required.value->>'object_ref')::uuid)
                LEFT JOIN kb_control.evaluation_content AS content ON
                  (content.space_ref,content.content_digest)=(object.space_ref,object.content_digest)
                WHERE content.content_digest IS NULL OR object.retired_at IS NOT NULL) AS confirmed,
                COALESCE(pg_catalog.jsonb_array_length(dataset.draft->'objects')>0,false)
                AND NOT EXISTS(SELECT 1 FROM pg_catalog.jsonb_array_elements(dataset.draft->'objects') AS required(value)
                LEFT JOIN kb_control.evaluation_definition_object AS object ON
                  (object.space_ref,object.dataset_ref,object.definition_digest,object.object_kind,object.object_ref)=
                  (p_space_ref,dataset.dataset_ref,dataset.current_draft_digest,
                   required.value->>'kind',(required.value->>'object_ref')::uuid)
                LEFT JOIN kb_control.evaluation_content AS content ON
                  (content.space_ref,content.content_digest)=(object.space_ref,object.content_digest)
                WHERE content.content_digest IS NULL OR object.retired_at IS NOT NULL) AS draft
          ) AS readiness
         ORDER BY dataset.dataset_ref DESC;
    ELSIF p_view='build_preparation' THEN
        -- 完整输入只有受限的来源引用；供人查看的变更详情仍按 50 份逻辑资料分页。
        RETURN QUERY
        WITH registry AS MATERIALIZED (
            SELECT item.* FROM kb_control.space_registry AS item
             WHERE item.space_ref=p_space_ref AND item.state='active' AND item.pending_access_revision IS NULL
        ), eligible AS MATERIALIZED (
            SELECT resolved.source_ref,resolved.source_version_ref
              FROM kb_catalog.resolve_source_currentness_v1(p_space_ref,pg_catalog.transaction_timestamp()) AS resolved
             WHERE (p_subject_ref IS NULL OR resolved.source_ref=p_subject_ref)
               AND resolved.currentness='current' AND resolved.access_state='readable'
             ORDER BY resolved.source_version_ref LIMIT 1001
        ), pending AS MATERIALIZED (
            SELECT version.source_ref,version.source_version_ref
              FROM kb_catalog.pending_source_use_versions_v1(
                  p_space_ref,pg_catalog.transaction_timestamp()) AS version
             WHERE p_subject_ref IS NULL OR version.source_ref=p_subject_ref
        ), adopted AS MATERIALIZED (
            SELECT (member.value->>'source_ref')::uuid AS source_ref,
                   (member.value->>'source_version_ref')::uuid AS source_version_ref,
                   member.value->'conflict_group_ref' AS conflict_group_ref
              FROM registry JOIN kb_catalog.query_retrieval_metadata_v1 AS snapshot
                ON snapshot.space_ref=registry.space_ref AND snapshot.record_kind='freshness_snapshot'
               AND snapshot.record->>'knowledge_version_ref'=registry.active_knowledge_version_ref::text
              CROSS JOIN LATERAL pg_catalog.jsonb_array_elements(snapshot.record->'source_items') AS member(value)
             WHERE p_subject_ref IS NULL OR member.value->>'source_ref'=p_subject_ref::text
        ), review AS (
            SELECT COALESCE(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                'source_version_ref',eligible.source_version_ref,'conflict_group_ref',adopted.conflict_group_ref)
                ORDER BY eligible.source_version_ref),'[]'::jsonb) AS items
              FROM eligible LEFT JOIN adopted USING (source_ref,source_version_ref)
        ), members AS (
            SELECT eligible.source_ref,eligible.source_version_ref,true AS selected FROM eligible
            UNION ALL SELECT adopted.source_ref,adopted.source_version_ref,false FROM adopted
        ), grouped AS (
            SELECT members.source_ref,
                COALESCE(pg_catalog.jsonb_agg(members.source_version_ref ORDER BY members.source_version_ref)
                         FILTER (WHERE selected),'[]'::jsonb) AS selected_refs,
                COALESCE(pg_catalog.jsonb_agg(members.source_version_ref ORDER BY members.source_version_ref)
                         FILTER (WHERE NOT selected),'[]'::jsonb) AS active_refs
              FROM members GROUP BY members.source_ref
        ), changes AS MATERIALIZED (
            SELECT grouped.source_ref,grouped.selected_refs,grouped.active_refs,
                CASE WHEN kb_catalog.source_visible_v1(p_space_ref,grouped.source_ref,p_authority)
                    THEN origin.record->>'source_label' ELSE '私密资料' END AS source_label,
                CASE WHEN grouped.selected_refs=grouped.active_refs THEN 'kept'
                     WHEN grouped.active_refs='[]'::jsonb THEN 'new'
                     WHEN grouped.selected_refs='[]'::jsonb THEN 'removed' ELSE 'updated' END AS change,
                EXISTS(SELECT 1 FROM pending WHERE pending.source_ref=grouped.source_ref) AS pending_update
              FROM grouped JOIN kb_catalog.query_evidence_metadata_v1 AS origin
                ON origin.space_ref=p_space_ref AND origin.record_kind='source' AND origin.record_ref=grouped.source_ref::text
        ), page AS MATERIALIZED (
            SELECT * FROM changes WHERE p_after_ref IS NULL OR source_ref>p_after_ref
             ORDER BY source_ref LIMIT p_limit
        )
        SELECT p_space_ref,CASE WHEN pg_catalog.jsonb_array_length(review.items)>1000
            OR pg_catalog.octet_length(kb_catalog.canonical_json_v1(pg_catalog.jsonb_build_object(
                'schema_version',1,'operation_ref',p_space_ref,'command_type','knowledge_version.build.v1',
                'space_ref',p_space_ref,'expected_access_revision',registry.access_revision::text,
                'payload',pg_catalog.jsonb_build_object('build_scope',CASE WHEN p_subject_ref IS NULL
                    THEN 'space' ELSE 'document' END,'source_governance_review',review.items))))>65536
            THEN pg_catalog.jsonb_build_object('capacity_exceeded',true)
            ELSE pg_catalog.jsonb_build_object(
                'space_ref',p_space_ref,'source_ref',p_subject_ref,
                'build_scope',CASE WHEN p_subject_ref IS NULL THEN 'space' ELSE 'document' END,
                'expected_access_revision',registry.access_revision::text,
                'active_knowledge_version_ref',registry.active_knowledge_version_ref,'source_governance_review',review.items,
                'prior_conflict_groups',COALESCE((SELECT pg_catalog.jsonb_object_agg(known.source_ref,known.groups)
                    FROM (SELECT adopted.source_ref,pg_catalog.jsonb_agg(DISTINCT adopted.conflict_group_ref) AS groups
                        FROM adopted JOIN grouped USING(source_ref)
                        WHERE adopted.conflict_group_ref<>'null'::jsonb AND grouped.selected_refs<>grouped.active_refs
                          AND grouped.selected_refs<>'[]'::jsonb GROUP BY adopted.source_ref) AS known),'{}'::jsonb),
                'counts',(SELECT pg_catalog.jsonb_build_object('new',count(*) FILTER (WHERE change='new'),
                    'updated',count(*) FILTER (WHERE change='updated'),'kept',count(*) FILTER (WHERE change='kept'),
                    'removed',count(*) FILTER (WHERE change='removed'),'pending',
                    (SELECT count(*) FROM pending)) FROM changes),
                'changes',COALESCE((SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                    'source_ref',page.source_ref,'source_label',page.source_label,'change',page.change,
                    'selected_version_refs',page.selected_refs,'active_version_refs',page.active_refs,
                    'pending_update',page.pending_update) ORDER BY page.source_ref) FROM page),'[]'::jsonb),
                'next_after_ref',CASE WHEN EXISTS(SELECT 1 FROM changes WHERE source_ref>(SELECT max(source_ref::text)::uuid FROM page))
                    THEN (SELECT max(source_ref::text)::uuid FROM page) ELSE NULL END)
            END FROM registry CROSS JOIN review;
    ELSIF p_view='versions' THEN
        RETURN QUERY WITH page AS MATERIALIZED (
             SELECT version.*,pg_catalog.jsonb_array_length(
                 build_operation.build_governance_snapshot->'sources') AS source_count,
                 pg_catalog.convert_from(build_operation.build_request_canonical_bytes,'UTF8')::jsonb
                     #>> '{payload,build_scope}' AS build_scope,
                 CASE WHEN pg_catalog.jsonb_array_length(
                     build_operation.build_governance_snapshot->'sources')=1
                     THEN (build_operation.build_governance_snapshot#>>'{sources,0,source_version_ref}')::uuid
                     ELSE NULL END AS source_version_ref
              FROM kb_control.knowledge_version AS version
              JOIN kb_control.operation AS build_operation
                ON build_operation.operation_ref=version.created_operation_ref
             WHERE version.space_ref=p_space_ref
                AND ((p_subject_ref IS NULL AND
                    pg_catalog.convert_from(build_operation.build_request_canonical_bytes,'UTF8')::jsonb
                    #>> '{payload,build_scope}'='space') OR (p_subject_ref IS NOT NULL
                    AND build_operation.build_request_canonical_bytes IS NOT NULL
                    AND pg_catalog.convert_from(build_operation.build_request_canonical_bytes,'UTF8')::jsonb
                        #>> '{payload,build_scope}'='document'
                    AND EXISTS(SELECT 1 FROM pg_catalog.jsonb_array_elements(
                    build_operation.build_governance_snapshot->'sources') AS member(value)
                    WHERE member.value->>'source_ref'=p_subject_ref::text)))
               AND (p_authority IS NULL OR NOT EXISTS(
                   SELECT 1 FROM pg_catalog.jsonb_array_elements(
                       build_operation.build_governance_snapshot->'sources') AS source(value)
                    WHERE NOT kb_catalog.source_version_visible_v1(p_space_ref,
                        (source.value->>'source_version_ref')::uuid,p_authority->'actor')))
               AND (p_after_ref IS NULL OR version.knowledge_version_ref<p_after_ref)
             ORDER BY version.knowledge_version_ref DESC LIMIT p_limit+1
        ), evaluations AS MATERIALIZED (
            SELECT (task.payload->>'knowledge_version_ref')::uuid AS knowledge_version_ref,
                   evaluation_operation.operation_ref,evaluation_operation.state,evaluation_operation.accepted_at,
                   run.run_ref,run.execution_finished_at,
                   COALESCE(run.failure_code,evaluation_operation.failure_code) AS failure_code,
                   COALESCE(pg_catalog.convert_from(run.result_canonical_bytes,'UTF8')::jsonb,
                       pg_catalog.convert_from(run.execution_receipt_canonical_bytes,'UTF8')::jsonb)->>'result_kind' AS result_kind,
                   pg_catalog.convert_from(run.result_canonical_bytes,'UTF8')::jsonb->>'decision' AS decision
              FROM kb_control.outbox AS task
              JOIN kb_control.operation AS evaluation_operation ON evaluation_operation.operation_ref=task.operation_ref
              LEFT JOIN kb_control.evaluation_run AS run ON run.run_ref=task.outbox_ref AND run.space_ref=task.space_ref
             WHERE task.space_ref=p_space_ref
               AND evaluation_operation.command_type='knowledge_version.evaluate.v1'
               AND kb_control.management_operation_visible_v1(evaluation_operation.operation_ref,p_authority)
               AND (task.payload->>'knowledge_version_ref')::uuid IN (
                   SELECT selected.knowledge_version_ref FROM page AS selected)
        )
        SELECT version.knowledge_version_ref, pg_catalog.jsonb_build_object(
            'knowledge_version_ref',version.knowledge_version_ref,'state',version.state,'revision',version.state_revision::text,
            'built_access_revision',version.built_access_revision::text,'operation_ref',version.created_operation_ref,
             'source_count',version.source_count,'source_version_ref',version.source_version_ref,
             'build_scope',version.build_scope,
             'development_evaluation_count',(SELECT count(*) FROM evaluations AS result
                 WHERE result.knowledge_version_ref=version.knowledge_version_ref AND result.decision IS NOT NULL),
             'latest_evaluation',(SELECT pg_catalog.jsonb_build_object(
                 'operation_ref',result.operation_ref,'run_ref',result.run_ref,'state',result.state,
                 'phase',kb_control.operation_progress_v1(result.operation_ref,p_authority)->>'phase',
                 'accepted_at',result.accepted_at,'execution_finished_at',result.execution_finished_at,
                 'failure_code',result.failure_code,'result_kind',result.result_kind,'decision',result.decision)
                 FROM (SELECT observed.* FROM evaluations AS observed
                     WHERE observed.knowledge_version_ref=version.knowledge_version_ref
                     ORDER BY observed.accepted_at DESC,observed.operation_ref DESC LIMIT 1) AS result),'created_at',version.created_at,
            'activated_at',version.activated_at,'attempt_ref',version.accepted_attempt_ref)
          FROM page AS version
         ORDER BY version.knowledge_version_ref DESC;
    ELSIF p_view='source_release_candidates' THEN
        -- 先分页候选，再对这一页核封存来源；当前可读集合只解析一次。
        RETURN QUERY WITH current_versions AS MATERIALIZED (
            SELECT COALESCE(pg_catalog.array_agg(item.source_version_ref ORDER BY item.source_version_ref),
                            ARRAY[]::uuid[]) AS refs
              FROM kb_catalog.resolve_source_currentness_v1(
                  p_space_ref,pg_catalog.statement_timestamp()) AS item
             WHERE item.source_ref=p_subject_ref AND item.currentness='current'
               AND item.access_state='readable'
        ), page AS MATERIALIZED (
            SELECT version.*,build_operation.build_governance_snapshot AS governance_snapshot,
                   build_operation.state AS build_operation_state,
                   build_operation.build_request_canonical_bytes AS build_request
              FROM kb_control.knowledge_version AS version
              JOIN kb_control.operation AS build_operation
                ON build_operation.operation_ref=version.created_operation_ref
               AND build_operation.space_ref=version.space_ref
               AND build_operation.command_type='knowledge_version.build.v1'
             WHERE version.space_ref=p_space_ref
               AND build_operation.build_request_canonical_bytes IS NOT NULL
               AND pg_catalog.convert_from(build_operation.build_request_canonical_bytes,'UTF8')::jsonb
                   #>> '{payload,build_scope}'='space'
               AND (p_after_ref IS NULL OR version.knowledge_version_ref<p_after_ref)
               AND EXISTS (SELECT 1 FROM kb_catalog.query_evidence_metadata_v1 AS source
                            WHERE source.space_ref=p_space_ref AND source.record_kind='source'
                              AND source.record_ref=p_subject_ref::text)
             ORDER BY version.knowledge_version_ref DESC LIMIT p_limit+1
        )
        SELECT version.knowledge_version_ref,pg_catalog.jsonb_build_object(
            'knowledge_version_ref',version.knowledge_version_ref,'state',version.state,
            'revision',version.state_revision::text,
            'operation_ref',version.created_operation_ref,
            'source_count',frozen.total_count,
            'member_source_version_refs',CASE WHEN version.state IN ('ready','active','inactive')
                THEN CASE WHEN sealed.valid THEN sealed.member_refs ELSE ARRAY[]::uuid[] END
                WHEN version.state='building' THEN frozen.member_refs ELSE ARRAY[]::uuid[] END,
            'current_source_version_refs',current_versions.refs,
            'membership_basis',CASE WHEN version.state IN ('ready','active','inactive')
                THEN 'sealed' WHEN version.state='building' THEN 'planned' ELSE NULL END,
            'membership',CASE
                WHEN pg_catalog.cardinality(current_versions.refs)=0 OR frozen.total_count NOT BETWEEN 1 AND 1000
                  OR frozen.refs_valid IS DISTINCT FROM true
                  OR version.state IN ('failed','deleted')
                  OR (version.state='building' AND version.build_operation_state NOT IN ('accepted','running','result_unknown'))
                  OR (version.state IN ('ready','active','inactive') AND sealed.valid IS DISTINCT FROM true)
                  THEN 'unverified'
                WHEN version.state IN ('ready','active','inactive')
                  AND sealed.member_refs=current_versions.refs THEN 'current'
                WHEN version.state='building' AND frozen.member_refs=current_versions.refs THEN 'current'
                WHEN pg_catalog.cardinality(CASE WHEN version.state IN ('ready','active','inactive')
                    THEN sealed.member_refs ELSE frozen.member_refs END)>0 THEN 'older'
                ELSE 'absent' END)
          FROM page AS version
          CROSS JOIN current_versions
          CROSS JOIN LATERAL (
              SELECT pg_catalog.count(*) AS total_count,
                     COALESCE(pg_catalog.array_agg(CASE WHEN pg_catalog.pg_input_is_valid(
                         member.value->>'source_version_ref','uuid')
                         THEN (member.value->>'source_version_ref')::uuid END
                         ORDER BY member.value->>'source_version_ref')
                         FILTER (WHERE member.value->>'source_ref'=p_subject_ref::text
                             AND pg_catalog.pg_input_is_valid(member.value->>'source_version_ref','uuid')),
                         ARRAY[]::uuid[]) AS member_refs,
                     COALESCE(pg_catalog.bool_and(
                         pg_catalog.pg_input_is_valid(member.value->>'source_ref','uuid')
                         AND pg_catalog.pg_input_is_valid(member.value->>'source_version_ref','uuid')),
                         false) AS refs_valid,
                     pg_catalog.jsonb_agg(pg_catalog.jsonb_build_array(
                         member.value->>'source_ref',member.value->>'source_version_ref')
                         ORDER BY member.value->>'source_ref',member.value->>'source_version_ref') AS pairs,
                     pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                         'source_ref',member.value->'source_ref',
                         'source_version_ref',member.value->'source_version_ref')
                         ORDER BY member.value->>'source_ref',member.value->>'source_version_ref') AS universe_items
                FROM pg_catalog.jsonb_array_elements(CASE
                    WHEN pg_catalog.jsonb_typeof(version.governance_snapshot->'sources')='array'
                    THEN version.governance_snapshot->'sources' ELSE '[]'::jsonb END) AS member(value)
          ) AS frozen
          LEFT JOIN kb_control.build_attempt AS attempt
            ON attempt.space_ref=p_space_ref AND attempt.knowledge_version_ref=version.knowledge_version_ref
           AND attempt.attempt_ref=version.accepted_attempt_ref
           AND attempt.created_operation_ref=version.created_operation_ref
          CROSS JOIN LATERAL (
              SELECT pg_catalog.count(*) AS record_count,
                     (pg_catalog.jsonb_agg(snapshot.record))->0 AS record
                FROM kb_catalog.query_retrieval_metadata_v1 AS snapshot
               WHERE snapshot.space_ref=p_space_ref AND snapshot.record_kind='freshness_snapshot'
                 AND snapshot.record->>'knowledge_version_ref'=version.knowledge_version_ref::text
          ) AS receipt
          CROSS JOIN LATERAL (
              SELECT pg_catalog.count(*) AS total_count,
                     COALESCE(pg_catalog.array_agg(CASE WHEN pg_catalog.pg_input_is_valid(
                         member.value->>'source_version_ref','uuid')
                         THEN (member.value->>'source_version_ref')::uuid END
                         ORDER BY member.value->>'source_version_ref')
                         FILTER (WHERE member.value->>'source_ref'=p_subject_ref::text
                             AND pg_catalog.pg_input_is_valid(member.value->>'source_version_ref','uuid')),
                         ARRAY[]::uuid[]) AS member_refs,
                     COALESCE(pg_catalog.bool_and(
                         pg_catalog.pg_input_is_valid(member.value->>'source_ref','uuid')
                         AND pg_catalog.pg_input_is_valid(member.value->>'source_version_ref','uuid')),
                         false) AS refs_valid,
                     pg_catalog.jsonb_agg(pg_catalog.jsonb_build_array(
                         member.value->>'source_ref',member.value->>'source_version_ref')
                         ORDER BY member.value->>'source_ref',member.value->>'source_version_ref') AS pairs
                FROM pg_catalog.jsonb_array_elements(CASE
                    WHEN pg_catalog.jsonb_typeof(receipt.record->'source_items')='array'
                    THEN receipt.record->'source_items' ELSE '[]'::jsonb END) AS member(value)
          ) AS sealed_members
          CROSS JOIN LATERAL (
              SELECT version.state IN ('ready','active','inactive')
                 AND version.build_operation_state='succeeded'
                 AND attempt.state='succeeded'
                 AND attempt.collection_ref=version.collection_ref
                 AND receipt.record_count=1
                 AND pg_catalog.jsonb_typeof(receipt.record->'source_items')='array'
                 AND frozen.refs_valid AND sealed_members.refs_valid
                 AND sealed_members.total_count=frozen.total_count
                 AND sealed_members.pairs=frozen.pairs
                 AND receipt.record->>'source_version_universe_digest_hex'=pg_catalog.encode(
                     pg_catalog.sha256(kb_catalog.canonical_json_v1(pg_catalog.jsonb_build_object(
                         'schema_version',1,'space_ref',p_space_ref,
                         'knowledge_version_ref',version.knowledge_version_ref,
                         'source_versions',frozen.universe_items))),'hex')
                 AND ((receipt.record->>'evaluated_at')::timestamptz<=pg_catalog.statement_timestamp()) IS TRUE
                 AND (receipt.record->'valid_through'='null'::jsonb
                      OR pg_catalog.statement_timestamp()<(receipt.record->>'valid_through')::timestamptz) IS TRUE
                 AS valid,sealed_members.member_refs
          ) AS sealed
         ORDER BY version.knowledge_version_ref DESC;
    ELSIF p_view='operations' THEN
        RETURN QUERY SELECT operation.operation_ref,pg_catalog.jsonb_build_object(
            'operation_ref',operation.operation_ref,'command_type',operation.command_type,'state',operation.state,
            'failure_code',operation.failure_code,'accepted_at',operation.accepted_at,'completed_at',operation.completed_at,
            'progress',kb_control.operation_progress_v1(operation.operation_ref,p_authority))
          FROM kb_control.operation AS operation WHERE operation.space_ref=p_space_ref
           AND kb_control.management_operation_visible_v1(operation.operation_ref,p_authority)
           AND (p_after_ref IS NULL OR operation.operation_ref<p_after_ref)
         ORDER BY operation.operation_ref DESC LIMIT p_limit+1;
    ELSIF p_view='operation_tasks' THEN
        RETURN QUERY SELECT task.outbox_ref,jsonb_build_object(
            'outbox_ref',task.outbox_ref,'task_type',task.task_type,'action_code',task.payload->>'action_code',
            'state',task.state,'next_attempt_at',task.next_attempt_at,'attempt_count',task.attempt_count,
            'created_at',task.created_at,'last_started_at',task.payload#>'{reconciliation,claimed_at}',
            'completed_at',task.completed_at,
            'attempt_ref',task.payload->>'attempt_ref',
            'failure_code',CASE WHEN task.state IN ('failed','result_unknown') THEN task.payload->>'terminal_reason_code' END,
            'reconciliation_required',task.state='result_unknown' OR (task.state='running'
                AND COALESCE((task.payload#>>'{reconciliation,reconcile_only}')::boolean,false)))
          FROM kb_control.outbox AS task WHERE task.space_ref=p_space_ref AND task.operation_ref=p_subject_ref
           AND kb_control.management_operation_visible_v1(task.operation_ref,p_authority)
           AND (p_after_ref IS NULL OR task.outbox_ref<p_after_ref)
         ORDER BY task.outbox_ref DESC LIMIT p_limit+1;
    ELSE
        RAISE EXCEPTION USING MESSAGE = 'management_view_invalid';
    END IF;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.read_management_page_v1(text,text,uuid,uuid,uuid,integer,text,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_management_page_v1(text,text,uuid,uuid,uuid,integer,text,jsonb) TO kb_control_service;

-- 当前主体由宿主认证源提供；共享核心用自己的数据库角色核原摘要与权限上限。
CREATE FUNCTION kb_control.read_operation_authority_requirement_v1(p_operation_ref uuid)
RETURNS TABLE(request_digest bytea,requires_actor boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT operation.request_digest,operation.accepted_authority IS NOT NULL AND NOT operation.accepted_authority ? 'rule_operation_ref'
      FROM kb_control.operation operation WHERE operation.operation_ref=p_operation_ref
       AND SESSION_USER IN ('kb_control_service','kb_import_build_service');
$$;
REVOKE ALL ON FUNCTION kb_control.read_operation_authority_requirement_v1(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_operation_authority_requirement_v1(uuid)
    TO kb_control_service,kb_import_build_service;

CREATE FUNCTION kb_control.current_operation_authority_allows_v1(
    p_operation_ref uuid,p_request_digest bytea,p_current jsonb) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE original kb_control.operation%ROWTYPE; accepted jsonb;
BEGIN
    IF SESSION_USER NOT IN ('kb_control_service','kb_import_build_service') THEN RETURN false; END IF;
    SELECT * INTO original FROM kb_control.operation WHERE operation_ref=p_operation_ref;
    IF NOT FOUND OR original.request_digest IS DISTINCT FROM p_request_digest THEN RETURN false; END IF;
    -- 内容角色仅核验本次导入；构建采用仍属于控制角色。
    IF SESSION_USER='kb_import_build_service' AND original.command_type<>'import_package.accept.v1'
        THEN RETURN false; END IF;
    accepted:=original.accepted_authority;
    IF accepted IS NULL THEN RETURN p_current IS NULL; END IF;
    IF accepted ? 'rule_operation_ref' THEN
        IF p_current IS NOT NULL AND p_current IS DISTINCT FROM accepted THEN RETURN false; END IF;
        IF NOT EXISTS(SELECT 1 FROM kb_control.space_publication run JOIN kb_control.operation parent
            ON parent.operation_ref=run.publication_ref AND parent.accepted_authority=accepted
            WHERE run.publication_ref=(accepted->>'publication_ref')::uuid AND run.space_ref=original.space_ref
              AND NOT run.stop_requested AND run.completed_at IS NULL AND (run.publication_ref=p_operation_ref OR EXISTS(
                SELECT 1 FROM kb_control.publication_step s WHERE s.publication_ref=run.publication_ref
                  AND s.operation_ref=p_operation_ref AND s.request_digest=p_request_digest AND s.kind='build')))
        THEN RETURN false; END IF;
        PERFORM set_config('kb_control.space_ref',original.space_ref::text,true);
        RETURN (SELECT count(*) FROM kb_control.rule_publication_versions_v1(original.space_ref,(accepted->>'rule_operation_ref')::uuid,
            ARRAY(SELECT jsonb_array_elements_text(accepted->'upload_operation_refs')::uuid),
            (accepted->>'publication_ref')::uuid))=jsonb_array_length(accepted->'upload_operation_refs');
    END IF;
    IF p_current IS NULL OR original.command_type NOT IN (
        'import_package.accept.v1','knowledge_version.build.v1','knowledge_version.evaluate.v1',
        'evaluation_dataset.prepare.v1','space.publication.v1'
    ) OR (p_current#>>'{actor,identity_source}',p_current#>>'{actor,user_account_ref}',
          p_current#>>'{actor,organization_context_ref}') IS DISTINCT FROM (
          accepted#>>'{actor,identity_source}',accepted#>>'{actor,user_account_ref}',
          accepted#>>'{actor,organization_context_ref}')
       OR NOT COALESCE((p_current#>'{actor,department_refs}') <@ (accepted#>'{actor,department_refs}'),false)
       OR NOT COALESCE((p_current#>'{actor,position_refs}') <@ (accepted#>'{actor,position_refs}'),false)
       OR NOT COALESCE((p_current#>'{actor,effective_scope_refs}') <@ (accepted#>'{actor,effective_scope_refs}'),false)
       OR (accepted->>'role'='member' AND p_current->>'role'<>'member')
       OR (accepted->>'role'='organization_admin' AND p_current->>'role'='platform_admin')
    THEN RETURN false; END IF;
    PERFORM kb_control.require_management_access_context_v1(p_current,original.space_ref,original.command_type,'{}'::jsonb);
    RETURN true;
EXCEPTION WHEN raise_exception THEN
    IF SQLERRM IN ('management_access_denied','management_access_context_invalid') THEN RETURN false; END IF;
    RAISE;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.current_operation_authority_allows_v1(uuid,bytea,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.current_operation_authority_allows_v1(uuid,bytea,jsonb)
    TO kb_control_service,kb_import_build_service;
RESET ROLE;
