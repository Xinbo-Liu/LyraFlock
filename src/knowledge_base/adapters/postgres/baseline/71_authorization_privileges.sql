-- Name: TABLE canonical_document; Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

GRANT MAINTAIN ON TABLE kb_catalog.canonical_document TO kb_control_service;


--
-- Name: TABLE document_parse_result; Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

GRANT MAINTAIN ON TABLE kb_catalog.document_parse_result TO kb_control_service;


--
-- Name: TABLE evidence_unit; Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

GRANT MAINTAIN ON TABLE kb_catalog.evidence_unit TO kb_control_service;
GRANT MAINTAIN ON TABLE kb_catalog.file_evidence_member,kb_catalog.file_point_receipt TO kb_control_service;


--
-- Name: TABLE freshness_snapshot; Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--



--
-- Name: TABLE identifier_alias; Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

GRANT MAINTAIN ON TABLE kb_catalog.identifier_alias TO kb_control_service;


--
-- Name: TABLE malware_scan_result; Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

GRANT MAINTAIN ON TABLE kb_catalog.malware_scan_result TO kb_control_service;


--
-- Name: TABLE material; Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

GRANT MAINTAIN ON TABLE kb_catalog.material TO kb_control_service;


--
-- Name: TABLE retrieval_manifest; Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--



--
-- Name: COLUMN retrieval_manifest.space_ref; Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--



--
-- Name: COLUMN retrieval_manifest.retrieval_manifest_ref; Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--



--
-- Name: TABLE source_object; Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

GRANT MAINTAIN ON TABLE kb_catalog.source_object TO kb_control_service;


--
-- Name: TABLE source_version; Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

GRANT MAINTAIN ON TABLE kb_catalog.source_version TO kb_control_service;


--
-- Name: TABLE query_evidence_metadata_v1; Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

GRANT SELECT ON TABLE kb_catalog.query_evidence_metadata_v1 TO kb_control_owner;
GRANT SELECT ON TABLE kb_catalog.backup_source_members_v1 TO kb_control_owner;
GRANT SELECT ON TABLE kb_catalog.query_evidence_metadata_v1 TO kb_query_reader;


--
-- Name: TABLE query_retrieval_metadata_v1; Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

GRANT SELECT ON TABLE kb_catalog.query_retrieval_metadata_v1 TO kb_query_reader;
GRANT SELECT ON TABLE kb_catalog.query_retrieval_metadata_v1 TO kb_control_owner;



SET LOCAL ROLE kb_control_owner;
--
-- Name: TABLE access_change; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--



--
-- Name: TABLE acl_policy; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--



--
-- Name: COLUMN acl_policy.space_ref; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--



--
-- Name: COLUMN acl_policy.acl_policy_ref; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--



--
-- Name: COLUMN acl_policy.policy_version; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--



--
-- Name: TABLE backup_set; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--



--
-- Name: TABLE deletion_obligation; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--



--
-- Name: TABLE knowledge_version; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--



--
-- Name: COLUMN knowledge_version.space_ref; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--



--
-- Name: COLUMN knowledge_version.knowledge_version_ref; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--



--
-- Name: TABLE operation; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--



--
-- Name: COLUMN operation.operation_ref; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--



--
-- Name: COLUMN operation.space_ref; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--



--
-- Name: TABLE space_registry; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--



--
-- Name: TABLE query_space_access_v1; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

GRANT SELECT ON TABLE kb_control.query_space_access_v1 TO kb_query_reader;


--
-- Name: TABLE recovery_check; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--



--
-- PostgreSQL database dump complete
--



SET LOCAL ROLE kb_control_owner;
REVOKE CREATE ON DATABASE knowledge_base FROM kb_catalog_owner;
RESET ROLE;

SET LOCAL ROLE kb_catalog_owner;
ALTER DEFAULT PRIVILEGES FOR ROLE kb_catalog_owner IN SCHEMA kb_catalog REVOKE ALL ON TABLES FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE kb_catalog_owner IN SCHEMA kb_catalog REVOKE ALL ON SEQUENCES FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE kb_catalog_owner REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;

SET LOCAL ROLE kb_control_owner;
ALTER DEFAULT PRIVILEGES FOR ROLE kb_control_owner IN SCHEMA kb_control REVOKE ALL ON TABLES FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE kb_control_owner IN SCHEMA kb_control REVOKE ALL ON SEQUENCES FROM PUBLIC;
ALTER DEFAULT PRIVILEGES FOR ROLE kb_control_owner REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC;
RESET ROLE;

SET LOCAL ROLE kb_control_owner;
RESET ROLE;


SET LOCAL ROLE kb_catalog_owner;
GRANT SELECT (space_ref,material_ref,source_version_ref,canonical_document_ref,material_kind,stable_locator_ref,content_digest,derivation_digest,metadata) ON TABLE kb_catalog.material TO kb_control_owner;
GRANT SELECT, INSERT ON TABLE kb_catalog.file_evidence_member TO kb_control_owner;
GRANT SELECT, INSERT ON TABLE kb_catalog.file_point_receipt TO kb_control_owner;
GRANT SELECT ON TABLE kb_catalog.published_file_evidence_v1 TO kb_control_owner;
GRANT SELECT ON TABLE kb_catalog.query_file_evidence_v1 TO kb_control_owner,kb_query_reader;
REVOKE ALL ON FUNCTION kb_catalog.published_file_unit_ref_v1(uuid,uuid,bigint,text),
    kb_catalog.published_file_unit_digest_v1(uuid,uuid,uuid,bytea,kb_catalog.evidence_unit) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.published_file_unit_ref_v1(uuid,uuid,bigint,text),
    kb_catalog.published_file_unit_digest_v1(uuid,uuid,uuid,bytea,kb_catalog.evidence_unit) TO kb_control_owner, kb_query_reader;
GRANT SELECT (space_ref,source_version_ref,source_ref,rights_expires_at) ON TABLE kb_catalog.source_version TO kb_control_owner;
GRANT SELECT (space_ref,retrieval_manifest_ref,attempt_ref,knowledge_version_ref,collection_ref,point_count,evidence_unit_count,point_evidence_inventory_digest,qdrant_record_inventory_digest,collection_schema_digest,index_finalization_record_digest,manifest_digest,non_retrievable_segments) ON TABLE kb_catalog.retrieval_manifest TO kb_control_owner;
GRANT SELECT (space_ref,freshness_snapshot_ref,access_revision,knowledge_version_ref,source_version_universe_digest,source_items,supersession_digest,freshness_policy_digest,snapshot_digest,evaluated_at,valid_through) ON TABLE kb_catalog.freshness_snapshot TO kb_control_owner;
GRANT SELECT (space_ref,knowledge_version_ref,attempt_ref,material_ref,evidence_unit_ref,unit_ordinal,unit_identity_digest,content_object_ref,content_digest,unit_kind,parent_unit_ref,stable_locator_ref,parent_stable_locator_ref,start_byte,end_byte_exclusive,start_token,end_token_exclusive,token_count,point_write_digest,retrieval_input_digest,required_relations_digest,created_at) ON TABLE kb_catalog.evidence_unit TO kb_control_owner;
SET LOCAL ROLE kb_control_owner;
RESET ROLE;

SET LOCAL ROLE kb_catalog_owner;
GRANT SELECT ON TABLE kb_catalog.query_document_directory_v1 TO kb_query_reader;
RESET ROLE;

-- 查询目录与管理目录共用当前 ACL 谓词；管理能力只接受认证入口授予的当前范围。
SET LOCAL ROLE kb_control_owner;
CREATE FUNCTION kb_control.actor_policy_allows_v1(p_space_ref uuid, p_policy_ref uuid,
    p_policy_version bigint, p_actor jsonb) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT p_actor IS NULL OR EXISTS(
        SELECT 1 FROM kb_control.acl_policy policy
        JOIN kb_control.space_registry registry ON registry.space_ref=policy.space_ref
        WHERE (policy.space_ref,policy.acl_policy_ref,policy.policy_version)=
              (p_space_ref,p_policy_ref,p_policy_version)
          AND registry.state='active' AND registry.pending_access_revision IS NULL
          AND ((p_actor->'effective_scope_refs') ? 'knowledge.platform.admin'
               OR ((p_actor->'effective_scope_refs') ? 'knowledge.organization.admin'
                   AND registry.audience_kind='organization_private'
                   AND registry.organization_context_ref=p_actor->>'organization_context_ref')
               OR (((registry.audience_kind='organization_private'
                AND registry.organization_context_ref=p_actor#>>'{organization_context_ref}')
               OR (registry.audience_kind='platform_public' AND policy.policy_kind='space_authenticated'))
          AND policy.effective_at<=pg_catalog.statement_timestamp()
          AND (policy.expires_at IS NULL OR policy.expires_at>pg_catalog.statement_timestamp())
          AND policy.required_scope_refs <@ ARRAY(
              SELECT pg_catalog.jsonb_array_elements_text(p_actor#>'{effective_scope_refs}'))
          AND NOT EXISTS(
              SELECT 1 FROM (
                  SELECT 'user_account_refs' AS kind,policy.deny_user_account_refs AS selectors
                  UNION ALL SELECT 'department_refs',policy.deny_department_refs
                  UNION ALL SELECT 'position_refs',policy.deny_position_refs
              ) selectors CROSS JOIN LATERAL pg_catalog.jsonb_array_elements(selectors.selectors) item
              WHERE item->>'identity_source'=p_actor#>>'{identity_source}'
                AND CASE selectors.kind
                    WHEN 'user_account_refs' THEN item->>'ref'=p_actor#>>'{user_account_ref}'
                    ELSE (p_actor->selectors.kind) ? (item->>'ref') END)
          AND (policy.policy_kind='space_authenticated' OR EXISTS(
              SELECT 1 FROM (
                  SELECT 'user_account_refs' AS kind,policy.allow_user_account_refs AS selectors
                  UNION ALL SELECT 'department_refs',policy.allow_department_refs
                  UNION ALL SELECT 'position_refs',policy.allow_position_refs
              ) selectors CROSS JOIN LATERAL pg_catalog.jsonb_array_elements(selectors.selectors) item
              WHERE item->>'identity_source'=p_actor#>>'{identity_source}'
                AND CASE selectors.kind
                    WHEN 'user_account_refs' THEN item->>'ref'=p_actor#>>'{user_account_ref}'
                    ELSE (p_actor->selectors.kind) ? (item->>'ref') END))))
    );
$$;
REVOKE ALL ON FUNCTION kb_control.actor_policy_allows_v1(uuid,uuid,bigint,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.actor_policy_allows_v1(uuid,uuid,bigint,jsonb) TO kb_catalog_owner;

SET LOCAL ROLE kb_catalog_owner;
CREATE FUNCTION kb_catalog.source_version_visible_v1(p_space_ref uuid,p_version_ref uuid,p_actor jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    -- 原件和整份目录可能包含全部材料；材料级收紧同样不能泄露整份资料。
    SELECT COALESCE(pg_catalog.bool_and(kb_control.actor_policy_allows_v1(
        p_space_ref,binding.policy_ref,binding.policy_version,p_actor)),false)
    FROM (
        SELECT object.directory_acl_policy_ref AS policy_ref,object.directory_acl_policy_version AS policy_version
        FROM kb_catalog.source_object object
        WHERE (object.space_ref,object.source_version_ref)=(p_space_ref,p_version_ref)
        UNION
        SELECT acl.acl_policy_ref,acl.acl_policy_version
        FROM kb_catalog.material material JOIN kb_catalog.material_acl_binding acl
          ON (acl.space_ref,acl.material_ref)=(material.space_ref,material.material_ref)
        WHERE (material.space_ref,material.source_version_ref)=(p_space_ref,p_version_ref)
    ) binding;
$$;
REVOKE ALL ON FUNCTION kb_catalog.source_version_visible_v1(uuid,uuid,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.source_version_visible_v1(uuid,uuid,jsonb) TO kb_control_owner;
SET LOCAL ROLE kb_control_owner;
CREATE FUNCTION kb_control.read_visible_source_versions_v1(p_space_ref uuid,p_refs uuid[],p_actor jsonb)
RETURNS TABLE(source_version_ref uuid) LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    IF SESSION_USER<>'kb_query_reader' OR p_actor IS NULL
       OR pg_catalog.current_setting('transaction_read_only')<>'on'
       OR pg_catalog.current_setting('kb_control.space_ref',true) IS DISTINCT FROM p_space_ref::text
       OR pg_catalog.cardinality(p_refs) NOT BETWEEN 1 AND 1050 THEN
        RAISE EXCEPTION USING MESSAGE='source_directory_access_invalid';
    END IF;
    RETURN QUERY SELECT requested.ref FROM pg_catalog.unnest(p_refs) requested(ref)
      WHERE kb_catalog.source_version_visible_v1(p_space_ref,requested.ref,p_actor);
END;
$$;
REVOKE ALL ON FUNCTION kb_control.read_visible_source_versions_v1(uuid,uuid[],jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_visible_source_versions_v1(uuid,uuid[],jsonb) TO kb_query_reader;
RESET ROLE;

SET LOCAL ROLE kb_control_owner;
-- 纯策略包含关系供材料与整份资料共用；扩大可见范围不误触发历史结果清理。
CREATE FUNCTION kb_control.acl_policy_covers_v1(previous kb_control.acl_policy,following kb_control.acl_policy,p_observed_at timestamptz)
RETURNS boolean LANGUAGE sql IMMUTABLE STRICT SET search_path TO '' AS $$
    SELECT previous.space_ref=following.space_ref
      AND following.required_scope_refs <@ previous.required_scope_refs
      AND following.deny_user_account_refs <@ previous.deny_user_account_refs
      AND following.deny_department_refs <@ previous.deny_department_refs
      AND following.deny_position_refs <@ previous.deny_position_refs
      AND following.effective_at<=p_observed_at
      AND (following.expires_at IS NULL OR (
          previous.expires_at IS NOT NULL AND following.expires_at>=previous.expires_at))
      AND (following.policy_kind='space_authenticated' OR (previous.policy_kind='restricted'
          AND following.allow_user_account_refs @> previous.allow_user_account_refs
          AND following.allow_department_refs @> previous.allow_department_refs
          AND following.allow_position_refs @> previous.allow_position_refs));
$$;
REVOKE ALL ON FUNCTION kb_control.acl_policy_covers_v1(kb_control.acl_policy,kb_control.acl_policy,timestamptz) FROM PUBLIC;
RESET ROLE;
