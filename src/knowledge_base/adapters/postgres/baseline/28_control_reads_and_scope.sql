-- Name: read_access_state_v1(); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.read_access_state_v1() RETURNS TABLE(space_ref uuid, state text, access_revision bigint, pending_access_revision bigint, pending_access_change_digest bytea, pending_access_operation_ref uuid, active_knowledge_version_ref uuid, observed_at timestamp with time zone)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO ''
    AS $_$
    SELECT registry.space_ref, registry.state, registry.access_revision,
           registry.pending_access_revision, registry.pending_access_change_digest,
           registry.pending_access_operation_ref, registry.active_knowledge_version_ref,
           pg_catalog.statement_timestamp()
      FROM kb_control.space_registry AS registry
     WHERE registry.space_ref = CASE
         WHEN pg_catalog.current_setting('kb_control.space_ref', true) ~
              '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'
         THEN pg_catalog.current_setting('kb_control.space_ref', true)::uuid
         ELSE NULL
     END
$_$;


ALTER FUNCTION kb_control.read_access_state_v1() OWNER TO kb_control_owner;

--
-- Name: read_application_terminal_task_v1(uuid, bigint); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.read_application_terminal_task_v1(p_outbox_ref uuid, p_attempt_count bigint) RETURNS SETOF kb_control.outbox
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO ''
    SET "TimeZone" TO 'UTC'
    AS $$
DECLARE
    task kb_control.outbox%ROWTYPE;
    own kb_control.deletion_obligation%ROWTYPE;
    operation_row kb_control.operation%ROWTYPE;
    version_row kb_control.knowledge_version%ROWTYPE;
    context jsonb;
    version_revision bigint;
BEGIN
    IF SESSION_USER<>'kb_control_service'
       OR pg_catalog.current_setting('transaction_read_only')<>'on'
       OR pg_catalog.current_setting('transaction_isolation')<>'repeatable read' THEN
        RAISE EXCEPTION USING MESSAGE='application_terminal_reader_forbidden';
    END IF;
    IF p_outbox_ref IS NULL OR p_attempt_count IS NULL OR p_attempt_count<1 THEN
        RAISE EXCEPTION USING MESSAGE='application_terminal_task_identity_invalid';
    END IF;
    SELECT current.* INTO STRICT task FROM kb_control.outbox AS current WHERE current.outbox_ref=p_outbox_ref;
    IF task.task_type<>'kb-deletion-once' OR task.attempt_count<>p_attempt_count
       OR NOT COALESCE(task.payload->>'target_kind' IN ('cache','grounded_answer'),false)
       OR NOT COALESCE(task.payload#>>'{server_governance_context,effect_kind}'
                      IN ('committed_access_change','version_delete_accepted'),false) THEN
        RAISE EXCEPTION USING MESSAGE='application_terminal_task_identity_invalid';
    END IF;
    SELECT current.* INTO STRICT own FROM kb_control.deletion_obligation AS current
     WHERE current.outbox_ref=task.outbox_ref AND current.space_ref=task.space_ref
       AND current.created_operation_ref=task.operation_ref
       AND current.obligation_ref::text=task.payload->>'obligation_ref'
       AND current.target_kind=task.payload->>'target_kind' AND current.target_ref=task.payload->>'target_ref'
       AND current.due_at=(task.payload->>'due_at')::timestamptz;
    context:=task.payload->'server_governance_context';
    IF context->>'effect_kind'='version_delete_accepted' THEN
        -- 原上下文已经在领取和采用时由服务器核验。终态纯读只核不可变受理事实及唯一聚合变更。
        -- 删除请求仅保存摘要；不能从结果或当前目录虚构原请求正文。
        SELECT current.* INTO STRICT operation_row FROM kb_control.operation AS current
         WHERE current.operation_ref=task.operation_ref AND current.space_ref=task.space_ref
           AND current.command_type='knowledge_version.delete.v1';
        SELECT current.* INTO STRICT version_row FROM kb_control.knowledge_version AS current
         WHERE current.space_ref=task.space_ref AND current.knowledge_version_ref=own.trigger_object_ref::uuid;
        IF version_row.state IN ('ready','inactive','failed') THEN
            version_revision:=version_row.state_revision;
        ELSIF version_row.state='deleted' AND operation_row.state='succeeded'
              AND operation_row.completed_at IS NOT NULL AND version_row.deleted_at IS NOT NULL
              AND version_row.deleted_at>=operation_row.accepted_at
              AND operation_row.completed_at>=version_row.deleted_at AND NOT EXISTS (
                SELECT 1 FROM kb_control.deletion_obligation AS pending
                 WHERE pending.space_ref=task.space_ref AND pending.trigger_object_kind='knowledge_version'
                   AND pending.trigger_object_ref=own.trigger_object_ref AND pending.state<>'succeeded') THEN
            version_revision:=version_row.state_revision-1;
        ELSE
            RAISE EXCEPTION USING MESSAGE='application_terminal_version_state_invalid';
        END IF;
        IF version_revision NOT BETWEEN 1 AND 9007199254740991
           OR own.trigger_object_kind<>'knowledge_version' OR own.target_kind<>'grounded_answer'
           OR own.target_ref<>own.trigger_object_ref
           OR context IS DISTINCT FROM pg_catalog.jsonb_build_object(
                'schema_version',1,'space_ref',task.space_ref,'obligation_ref',own.obligation_ref,
                'governance_operation_ref',task.operation_ref,
                'trigger_object_kind','knowledge_version','trigger_object_ref',own.trigger_object_ref,
                'target_kind','grounded_answer','target_ref',own.target_ref,
                'effect_kind','version_delete_accepted','effect_ref',operation_row.operation_ref,
                'effect_digest','sha256:'||pg_catalog.encode(operation_row.request_digest,'hex'),
                'effect_revision',version_revision,
                'effective_at',pg_catalog.to_char(operation_row.accepted_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
                'change_object_kind','knowledge_version','change_object_ref',own.trigger_object_ref) THEN
            RAISE EXCEPTION USING MESSAGE='application_terminal_version_context_invalid';
        END IF;
    ELSIF own.trigger_object_kind='knowledge_version' THEN
        RAISE EXCEPTION USING MESSAGE='application_terminal_version_context_invalid';
    END IF;
    IF task.state IN ('pending','running','result_unknown') THEN
        RETURN;
    END IF;
    IF task.completed_at IS NULL OR task.external_result_digest IS NULL
       OR pg_catalog.jsonb_typeof(task.payload->'server_verified_result') IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION USING MESSAGE='application_terminal_result_missing';
    END IF;
    IF task.state='succeeded' THEN
        IF own.state<>'succeeded' OR own.result_digest IS DISTINCT FROM pg_catalog.decode(
               pg_catalog.substr(task.payload#>>'{server_verified_result,result_digest}',8),'hex')
           OR own.completed_at IS NULL
           OR task.payload#>>'{server_verified_result,deletion_obligation_ref}' IS DISTINCT FROM own.obligation_ref::text THEN
            RAISE EXCEPTION USING MESSAGE='application_terminal_obligation_mismatch';
        END IF;
    ELSIF task.state='failed' THEN
        IF own.state<>'failed' OR own.result_digest IS NOT NULL OR own.completed_at IS NOT NULL
           OR task.next_attempt_at IS NULL
           OR task.payload#>'{server_verified_result,terminated_incomplete}' IS DISTINCT FROM 'true'::jsonb
           OR task.payload#>'{server_verified_result,reconcile_only}' IS DISTINCT FROM 'true'::jsonb
           OR task.payload#>>'{server_verified_result,outbox_ref}' IS DISTINCT FROM task.outbox_ref::text
           OR task.payload#>>'{server_verified_result,obligation_ref}' IS DISTINCT FROM own.obligation_ref::text
           OR NOT kb_control.application_deletion_pending_v1(task.space_ref) THEN
            RAISE EXCEPTION USING MESSAGE='application_terminal_failure_not_adopted';
        END IF;
    ELSE
        RAISE EXCEPTION USING MESSAGE='application_terminal_task_state_invalid';
    END IF;
    RETURN NEXT task;
END;
$$;


ALTER FUNCTION kb_control.read_application_terminal_task_v1(p_outbox_ref uuid, p_attempt_count bigint) OWNER TO kb_control_owner;

--
-- Name: read_backup_import_manifests_v1(uuid); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.read_backup_import_manifests_v1(p_operation_ref uuid) RETURNS TABLE(backup_set_ref uuid, source_inventory_digest bytea, import_package_refs uuid[], manifest_canonical_bytes bytea[])
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
    backup kb_control.backup_set%ROWTYPE;
    inventory jsonb;
    member record;
    payload bytea;
    old_scope text;
    package_refs uuid[]:=ARRAY[]::uuid[];
    package_bytes bytea[]:=ARRAY[]::bytea[];
BEGIN
    IF SESSION_USER<>'kb_control_service' OR CURRENT_USER<>'kb_control_owner'
       OR pg_catalog.current_setting('transaction_isolation')<>'serializable' THEN
        RAISE EXCEPTION USING MESSAGE='backup_manifest_transaction_invalid';
    END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock(1230263115,1112944691);
    SELECT candidate.* INTO STRICT backup FROM kb_control.backup_set AS candidate
      JOIN kb_control.operation AS operation ON operation.operation_ref=candidate.created_operation_ref
     WHERE operation.operation_ref=p_operation_ref AND operation.command_type='backup.create.v1'
       AND operation.space_ref IS NULL AND operation.state='running' AND candidate.state='creating'
       AND candidate.content_pin_deadline>pg_catalog.clock_timestamp()
       AND NOT EXISTS (SELECT 1 FROM kb_control.outbox AS upload
                        WHERE upload.operation_ref=operation.operation_ref AND upload.task_type='kb-backup-once')
     FOR SHARE OF candidate,operation;
    IF pg_catalog.sha256(backup.source_inventory_canonical_bytes) IS DISTINCT FROM backup.source_inventory_digest THEN
        RAISE EXCEPTION USING MESSAGE='backup_manifest_inventory_digest_invalid';
    END IF;
    inventory:=pg_catalog.convert_from(backup.source_inventory_canonical_bytes,'UTF8')::jsonb;
    IF inventory->>'backup_set_ref' IS DISTINCT FROM backup.backup_set_ref::text
       OR pg_catalog.jsonb_typeof(inventory->'members') IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION USING MESSAGE='backup_manifest_inventory_identity_invalid';
    END IF;
    old_scope:=pg_catalog.current_setting('kb_control.space_ref',true);
    FOR member IN
        SELECT selected.* FROM (
            SELECT DISTINCT value->>'space_ref' AS space_ref,value->>'import_package_ref' AS import_package_ref
              FROM pg_catalog.jsonb_array_elements(inventory->'members') AS item(value)
        ) AS selected ORDER BY selected.import_package_ref COLLATE pg_catalog."C",selected.space_ref COLLATE pg_catalog."C"
    LOOP
        IF member.import_package_ref::uuid=ANY(package_refs) THEN
            RAISE EXCEPTION USING MESSAGE='backup_manifest_package_scope_conflict';
        END IF;
        PERFORM pg_catalog.set_config('kb_control.space_ref',member.space_ref,true);
        payload:=kb_catalog.read_backup_import_manifest_v1(member.space_ref::uuid,member.import_package_ref::uuid);
        IF pg_catalog.octet_length(payload) NOT BETWEEN 1 AND 16777216 OR EXISTS (
            SELECT 1 FROM pg_catalog.jsonb_array_elements(inventory->'members') AS item(value)
             WHERE value->>'import_package_ref'=member.import_package_ref AND (
                 value->>'space_ref' IS DISTINCT FROM member.space_ref
                 OR value->>'manifest_relative_path' IS DISTINCT FROM 'manifests/'||member.import_package_ref||'.json'
                 OR value->>'manifest_sha256' IS DISTINCT FROM 'sha256:'||pg_catalog.encode(pg_catalog.sha256(payload),'hex')
                 OR (value->>'manifest_size_bytes')::bigint IS DISTINCT FROM pg_catalog.octet_length(payload)
             )
        ) THEN
            RAISE EXCEPTION USING MESSAGE='backup_manifest_original_bytes_mismatch';
        END IF;
        package_refs:=pg_catalog.array_append(package_refs,member.import_package_ref::uuid);
        package_bytes:=pg_catalog.array_append(package_bytes,payload);
    END LOOP;
    PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(old_scope,''),true);
    IF backup.content_pin_deadline<=pg_catalog.clock_timestamp() THEN
        RAISE EXCEPTION USING MESSAGE='backup_manifest_pin_expired';
    END IF;
    RETURN QUERY SELECT backup.backup_set_ref,backup.source_inventory_digest,package_refs,package_bytes;
END;
$$;


ALTER FUNCTION kb_control.read_backup_import_manifests_v1(p_operation_ref uuid) OWNER TO kb_control_owner;

--

-- 复用读取只返回当前冻结材料对应的旧点身份与已封存摘要，不输出旧正文或授权结论。
CREATE FUNCTION kb_control.read_build_reuse_v1(
    p_operation_ref uuid, p_attempt_ref uuid, p_worker_start_ref uuid,
    p_profile_digest bytea, p_inputs jsonb
) RETURNS TABLE(input_ref uuid, reason text, point_ref uuid, point_digest bytea)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    attempt kb_control.build_attempt%ROWTYPE;
    version kb_control.knowledge_version%ROWTYPE;
    snapshot jsonb;
    fallback text;
    old_scope text := pg_catalog.current_setting('kb_control.space_ref',true);
BEGIN
    IF SESSION_USER<>'kb_import_build_service'
       OR pg_catalog.current_setting('transaction_read_only')<>'on'
       OR pg_catalog.current_setting('transaction_isolation')<>'repeatable read'
       OR p_profile_digest IS NULL OR pg_catalog.octet_length(p_profile_digest)<>32
       OR pg_catalog.jsonb_typeof(p_inputs) IS DISTINCT FROM 'array'
       OR pg_catalog.jsonb_array_length(p_inputs) NOT BETWEEN 1 AND 16 THEN
        RAISE EXCEPTION USING MESSAGE='build_reuse_request_invalid';
    END IF;
    SELECT current.* INTO STRICT attempt FROM kb_control.build_attempt AS current
      JOIN kb_control.operation AS operation ON operation.operation_ref=current.created_operation_ref
     WHERE current.attempt_ref=p_attempt_ref AND current.created_operation_ref=p_operation_ref
       AND current.worker_start_ref=p_worker_start_ref AND current.state='running'
       AND operation.command_type='knowledge_version.build.v1' AND operation.state IN ('accepted','running')
       AND pg_catalog.clock_timestamp()<current.started_at+interval '20 hours'
       AND pg_catalog.clock_timestamp()<current.credential_expires_at;
    SELECT current.* INTO STRICT version FROM kb_control.knowledge_version AS current
      JOIN kb_control.space_registry AS registry ON registry.space_ref=current.space_ref
     WHERE current.space_ref=attempt.space_ref AND current.knowledge_version_ref=attempt.knowledge_version_ref
       AND current.created_operation_ref=p_operation_ref AND current.state='building'
       AND registry.state='active' AND registry.pending_access_revision IS NULL;
    PERFORM pg_catalog.set_config('kb_control.space_ref',attempt.space_ref::text,true);
    snapshot := kb_control.read_build_governance_v1(p_operation_ref,pg_catalog.transaction_timestamp());
    IF EXISTS (
        SELECT 1 FROM pg_catalog.jsonb_array_elements(p_inputs) AS item(value)
         WHERE pg_catalog.jsonb_typeof(value) IS DISTINCT FROM 'object'
            OR ARRAY(SELECT key FROM pg_catalog.jsonb_object_keys(value) AS field(key) ORDER BY key)
               IS DISTINCT FROM ARRAY['content_digest','end_byte','end_token','input_ref','material_ref',
                   'retrieval_digest','stable_locator_ref','start_byte','start_token','unit_kind','unit_ordinal']::text[]
    ) OR (SELECT count(DISTINCT value->>'input_ref') FROM pg_catalog.jsonb_array_elements(p_inputs) AS item(value))
          <>pg_catalog.jsonb_array_length(p_inputs) THEN
        RAISE EXCEPTION USING MESSAGE='build_reuse_request_invalid';
    END IF;
    -- 当前输入不合法必须失败，不能以重算掩盖越界或已撤权的来源。
    IF EXISTS (
        SELECT 1 FROM pg_catalog.jsonb_array_elements(p_inputs) AS item(value)
          LEFT JOIN kb_catalog.material AS material ON material.space_ref=attempt.space_ref
           AND material.material_ref=(value->>'material_ref')::uuid
         WHERE material.material_ref IS NULL
            OR NOT EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements(snapshot->'sources') AS source(value)
                            WHERE (source.value->>'source_version_ref')::uuid=material.source_version_ref)
            OR NOT COALESCE(value->>'content_digest' ~ '^[0-9a-f]{64}$',false)
            OR NOT COALESCE(value->>'retrieval_digest' ~ '^[0-9a-f]{64}$',false)
    ) THEN RAISE EXCEPTION USING MESSAGE='build_reuse_input_invalid'; END IF;
    fallback := CASE WHEN attempt.reuse_base IS NULL THEN 'no_base'
                     WHEN attempt.vector_profile_digest IS DISTINCT FROM p_profile_digest THEN 'profile_changed'
                     ELSE NULL END;
    IF fallback IS NULL AND NOT EXISTS (
        SELECT 1 FROM kb_control.build_attempt AS base
          JOIN kb_control.knowledge_version AS accepted ON accepted.space_ref=base.space_ref
           AND accepted.knowledge_version_ref=base.knowledge_version_ref AND accepted.accepted_attempt_ref=base.attempt_ref
         WHERE base.space_ref=attempt.space_ref AND base.attempt_ref=(attempt.reuse_base->>'attempt_ref')::uuid
           AND base.knowledge_version_ref=(attempt.reuse_base->>'knowledge_version_ref')::uuid
           AND base.collection_ref=attempt.reuse_base->>'collection_ref' AND base.state='succeeded'
           AND base.vector_profile_digest=p_profile_digest AND accepted.state IN ('ready','active','inactive')
           AND NOT EXISTS (SELECT 1 FROM kb_control.deletion_obligation AS obligation
                            WHERE obligation.space_ref=attempt.space_ref AND obligation.target_kind='qdrant_collection'
                              AND obligation.target_ref=base.collection_ref)
    ) THEN fallback := 'base_unavailable'; END IF;
    RETURN QUERY
    SELECT requested.input_ref,
           COALESCE(fallback,CASE WHEN evidence.evidence_unit_ref IS NULL THEN 'material_changed' ELSE 'reused' END),
           evidence.evidence_unit_ref, evidence.point_write_digest
      FROM pg_catalog.jsonb_to_recordset(p_inputs) AS requested(
          input_ref uuid, material_ref uuid, stable_locator_ref text, unit_kind text, unit_ordinal bigint,
          content_digest text, retrieval_digest text, start_byte bigint, end_byte bigint,
          start_token bigint, end_token bigint)
      LEFT JOIN kb_catalog.published_file_evidence_v1 AS evidence
        ON fallback IS NULL AND evidence.space_ref=attempt.space_ref
       AND evidence.knowledge_version_ref=(attempt.reuse_base->>'knowledge_version_ref')::uuid
       AND evidence.attempt_ref=(attempt.reuse_base->>'attempt_ref')::uuid
       AND evidence.material_ref=requested.material_ref AND evidence.stable_locator_ref=requested.stable_locator_ref
       AND evidence.unit_kind=requested.unit_kind AND evidence.unit_ordinal=requested.unit_ordinal
       AND evidence.content_digest=pg_catalog.decode(requested.content_digest,'hex')
       AND evidence.retrieval_input_digest=pg_catalog.decode(requested.retrieval_digest,'hex')
       AND evidence.start_byte=requested.start_byte AND evidence.end_byte_exclusive=requested.end_byte
       AND evidence.start_token=requested.start_token AND evidence.end_token_exclusive=requested.end_token
     ORDER BY requested.input_ref;
    PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(old_scope,''),true);
EXCEPTION WHEN OTHERS THEN
    PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(old_scope,''),true);
    RAISE;
END;
$$;
ALTER FUNCTION kb_control.read_build_reuse_v1(uuid,uuid,uuid,bytea,jsonb) OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.read_build_reuse_v1(uuid,uuid,uuid,bytea,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_build_reuse_v1(uuid,uuid,uuid,bytea,jsonb) TO kb_import_build_service;

-- 在当前工作器、基准、来源治理和访问修订仍有效时，分页读取已采用文件的物理点。
CREATE FUNCTION kb_control.read_sealed_file_points_v1(p_operation uuid,p_attempt uuid,p_worker uuid,
    p_profile bytea,p_after_material uuid,p_after_point uuid)
RETURNS TABLE(material_ref uuid,origin_point_ref uuid,base_point_ref uuid,base_digest bytea,published_ref uuid,
    published_unit_digest bytea,published_relations_digest bytea,content_digest bytea,content_size bigint)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    attempt kb_control.build_attempt%ROWTYPE;
    scope text:=current_setting('kb_control.space_ref',true);
    governance jsonb;
BEGIN
    IF SESSION_USER<>'kb_import_build_service' OR current_setting('transaction_read_only')<>'on'
       OR current_setting('transaction_isolation')<>'repeatable read'
       OR (p_after_point IS NULL)<>(p_after_material IS NULL) THEN
        RAISE EXCEPTION USING MESSAGE='build_reuse_request_invalid';
    END IF;
    SELECT a.* INTO STRICT attempt FROM kb_control.build_attempt a
      JOIN kb_control.knowledge_version v ON (v.space_ref,v.knowledge_version_ref)=(a.space_ref,a.knowledge_version_ref)
      JOIN kb_control.operation op ON op.operation_ref=a.created_operation_ref
      JOIN kb_control.space_registry registry ON registry.space_ref=a.space_ref
     WHERE a.created_operation_ref=p_operation AND a.attempt_ref=p_attempt AND a.worker_start_ref=p_worker
       AND a.state='running' AND a.vector_profile_digest=p_profile AND v.state='building'
       AND op.command_type='knowledge_version.build.v1' AND op.state IN ('accepted','running')
       AND registry.state='active' AND registry.pending_access_revision IS NULL
       AND clock_timestamp()<least(a.started_at+interval '20 hours',a.credential_expires_at);
    PERFORM set_config('kb_control.space_ref',attempt.space_ref::text,true);
    governance:=kb_control.read_build_governance_v1(p_operation,transaction_timestamp());
    IF EXISTS (SELECT 1 FROM kb_catalog.file_evidence_member m
                WHERE (m.space_ref,m.attempt_ref)=(attempt.space_ref,p_attempt) AND m.origin_attempt_ref<>p_attempt)
       AND NOT EXISTS (SELECT 1 FROM kb_control.knowledge_version v JOIN kb_control.build_attempt a
                  ON (a.space_ref,a.attempt_ref)=(v.space_ref,v.accepted_attempt_ref)
                JOIN kb_catalog.retrieval_manifest manifest ON (manifest.space_ref,manifest.attempt_ref)=(a.space_ref,a.attempt_ref)
               WHERE v.space_ref=attempt.space_ref AND v.state='active' AND a.state='succeeded'
                 AND a.attempt_ref=(attempt.reuse_base->>'attempt_ref')::uuid
                 AND v.knowledge_version_ref=(attempt.reuse_base->>'knowledge_version_ref')::uuid
                 AND a.collection_ref=attempt.reuse_base->>'collection_ref' AND a.vector_profile_digest=p_profile
                 AND NOT EXISTS (SELECT 1 FROM kb_control.deletion_obligation d WHERE d.space_ref=v.space_ref
                                  AND d.target_kind='qdrant_collection' AND d.target_ref=a.collection_ref)) THEN
        RAISE EXCEPTION USING MESSAGE='build_reuse_base_unavailable';
    END IF;
    -- 将本页所有文件的治理摘要各算一次，同一材料与物理点的两代投影再按其完整键关联。
    RETURN QUERY WITH reviewed AS MATERIALIZED (
        SELECT (source.item->>'source_version_ref')::uuid AS version_ref,
               sha256(convert_to(source.item::text,'UTF8')) AS digest
          FROM jsonb_array_elements(governance->'sources') source(item)
    )
    SELECT target.material_ref,target.origin_point_ref,base.evidence_unit_ref,base.point_write_digest,
                        target.evidence_unit_ref,target.unit_identity_digest,target.required_relations_digest,
                        target.content_digest,target.end_byte_exclusive-target.start_byte
      FROM kb_catalog.file_evidence_member m
      JOIN kb_catalog.published_file_evidence_v1 target
        ON (target.space_ref,target.attempt_ref,target.source_version_ref)=(m.space_ref,m.attempt_ref,m.source_version_ref)
      JOIN kb_catalog.published_file_evidence_v1 base ON (base.space_ref,base.attempt_ref,base.origin_point_ref)=
           (m.space_ref,(attempt.reuse_base->>'attempt_ref')::uuid,target.origin_point_ref)
       AND base.knowledge_version_ref=(attempt.reuse_base->>'knowledge_version_ref')::uuid
       AND (base.source_version_ref,base.material_ref)=(target.source_version_ref,target.material_ref)
     WHERE (m.space_ref,m.knowledge_version_ref,m.attempt_ref)=(attempt.space_ref,attempt.knowledge_version_ref,p_attempt)
       AND m.origin_attempt_ref<>p_attempt
       AND EXISTS (SELECT 1 FROM reviewed WHERE (reviewed.version_ref,reviewed.digest)=(m.source_version_ref,m.file_review_digest))
       AND (p_after_point IS NULL OR (target.material_ref,target.origin_point_ref)>(p_after_material,p_after_point))
     ORDER BY target.material_ref,target.origin_point_ref LIMIT 256;
    PERFORM set_config('kb_control.space_ref',coalesce(scope,''),true);
END;
$$;
ALTER FUNCTION kb_control.read_sealed_file_points_v1(uuid,uuid,uuid,bytea,uuid,uuid) OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.read_sealed_file_points_v1(uuid,uuid,uuid,bytea,uuid,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_sealed_file_points_v1(uuid,uuid,uuid,bytea,uuid,uuid) TO kb_import_build_service;

CREATE FUNCTION kb_control.read_build_finalization_v1(p_operation_ref uuid, p_attempt_ref uuid, p_record_kind text, p_after_ref uuid, p_after_material_ref uuid) RETURNS TABLE(record_kind text, record_ref text, record jsonb)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    SET "TimeZone" TO 'UTC'
    AS $$
DECLARE
    attempt_row kb_control.build_attempt%ROWTYPE;
    version_row kb_control.knowledge_version%ROWTYPE;
    registry_row kb_control.space_registry%ROWTYPE;
    operation_row kb_control.operation%ROWTYPE;
    governance_review jsonb;
    governance_snapshot jsonb;
    previous_space_setting text;
    observed_at timestamptz := pg_catalog.transaction_timestamp();
BEGIN
    IF SESSION_USER <> 'kb_control_service'
       OR pg_catalog.current_setting('transaction_read_only') <> 'on'
       OR pg_catalog.current_setting('transaction_isolation') NOT IN ('repeatable read', 'serializable')
       OR p_record_kind IS NULL OR p_record_kind NOT IN ('context', 'evidence', 'coverage_evidence', 'source', 'lineage', 'material', 'document')
       OR (p_record_kind = 'context' AND p_after_ref IS NOT NULL)
       OR (p_record_kind <> 'coverage_evidence' AND p_after_material_ref IS NOT NULL)
       OR (p_record_kind = 'coverage_evidence' AND (p_after_ref IS NULL) <> (p_after_material_ref IS NULL)) THEN
        RAISE EXCEPTION USING MESSAGE = 'build_finalization_reader_forbidden';
    END IF;
    SELECT attempt.* INTO STRICT attempt_row
      FROM kb_control.build_attempt AS attempt
      JOIN kb_control.operation AS operation ON operation.operation_ref = attempt.created_operation_ref
     WHERE attempt.attempt_ref = p_attempt_ref AND attempt.created_operation_ref = p_operation_ref
       AND operation.command_type = 'knowledge_version.build.v1'
       AND operation.state IN ('accepted', 'running', 'result_unknown')
       AND attempt.state IN ('revoking', 'succeeded');
    SELECT version.* INTO STRICT version_row
      FROM kb_control.knowledge_version AS version
     WHERE version.space_ref = attempt_row.space_ref
       AND version.knowledge_version_ref = attempt_row.knowledge_version_ref
       AND version.created_operation_ref = p_operation_ref AND version.state = 'building';
    SELECT registry.* INTO STRICT registry_row
      FROM kb_control.space_registry AS registry WHERE registry.space_ref = attempt_row.space_ref;
    previous_space_setting := pg_catalog.current_setting('kb_control.space_ref', true);
    PERFORM pg_catalog.set_config('kb_control.space_ref', attempt_row.space_ref::text, true);
    SELECT operation.* INTO STRICT operation_row FROM kb_control.operation AS operation
     WHERE operation.operation_ref=p_operation_ref;
    IF operation_row.build_request_canonical_bytes IS NULL THEN
        RAISE EXCEPTION USING MESSAGE='build_governance_review_missing';
    END IF;
    governance_review := pg_catalog.convert_from(operation_row.build_request_canonical_bytes,'UTF8')::jsonb
        #> '{payload,source_governance_review}';
    governance_snapshot := operation_row.build_governance_snapshot;
    IF p_record_kind='source' AND p_after_ref IS NULL THEN
        governance_snapshot := kb_control.read_build_governance_v1(p_operation_ref,observed_at);
    END IF;
    IF p_record_kind = 'context' THEN
        RETURN QUERY SELECT 'context'::text, p_attempt_ref::text, pg_catalog.jsonb_build_object(
            'attempt', pg_catalog.to_jsonb(attempt_row),
            'knowledge_version', pg_catalog.to_jsonb(version_row) - 'build_input_digest'
                || pg_catalog.jsonb_build_object('build_input_digest_hex', pg_catalog.encode(version_row.build_input_digest, 'hex')),
            'space', pg_catalog.jsonb_build_object(
                'space_ref', registry_row.space_ref, 'state', registry_row.state,
                'access_revision', registry_row.access_revision,
                'pending_access_revision', registry_row.pending_access_revision
            ),
            'observed_at', pg_catalog.to_char(observed_at, 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
            'writer_revoke_tasks', COALESCE((
                SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                    'outbox_ref', task.outbox_ref, 'state', task.state, 'payload', task.payload
                ) ORDER BY task.outbox_ref)
                  FROM kb_control.outbox AS task
                 WHERE task.space_ref = attempt_row.space_ref AND task.operation_ref = p_operation_ref
                   AND task.task_type = 'kb-qdrant-control-once'
                   AND task.payload ->> 'action_code' = 'writer_credential_revoke'
                   AND task.payload ->> 'attempt_ref' = p_attempt_ref::text
            ), '[]'::jsonb),
            'cleanup_obligations', COALESCE((
                SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                    'obligation_ref', obligation.obligation_ref, 'target_kind', obligation.target_kind,
                    'target_ref', obligation.target_ref, 'state', obligation.state,
                    'outbox_state', task.state, 'terminal_reason_code', task.payload -> 'terminal_reason_code',
                    'server_verified_result', CASE WHEN task.task_type='kb-qdrant-control-once'
                         AND task.payload->>'action_code'='collection_delete'
                         AND obligation.target_kind='qdrant_collection' AND task.state='succeeded'
                         AND task.payload#>'{server_verified_result,requested_postcondition_matches}'='true'::jsonb
                         AND 'sha256:'||pg_catalog.encode(obligation.result_digest,'hex')
                              =task.payload#>>'{server_verified_result,observed_postcondition_digest}'
                         THEN pg_catalog.jsonb_build_object('target_absent',true,
                              'obligation_ref',obligation.obligation_ref,'target_kind',obligation.target_kind,
                              'target_ref',obligation.target_ref)
                         ELSE task.payload->'server_verified_result' END
                ) ORDER BY obligation.obligation_ref)
                  FROM kb_control.deletion_obligation AS obligation
                  JOIN kb_control.outbox AS task ON task.outbox_ref = obligation.outbox_ref
                 WHERE obligation.space_ref = attempt_row.space_ref
                   AND obligation.trigger_object_kind = 'build_attempt'
                   AND obligation.trigger_object_ref = p_attempt_ref::text
            ), '[]'::jsonb)
        );
    ELSIF p_record_kind IN ('evidence', 'coverage_evidence') THEN
        RETURN QUERY WITH page AS MATERIALIZED (
            SELECT unit.* FROM kb_catalog.published_file_evidence_v1 unit
             WHERE (unit.space_ref,unit.knowledge_version_ref,unit.attempt_ref)=
                   (attempt_row.space_ref,attempt_row.knowledge_version_ref,p_attempt_ref)
               AND (p_after_ref IS NULL OR
                   (CASE WHEN p_record_kind='coverage_evidence' THEN unit.material_ref ELSE p_attempt_ref END,
                    unit.evidence_unit_ref) >
                   (coalesce(p_after_material_ref,p_attempt_ref),p_after_ref))
             ORDER BY CASE WHEN p_record_kind='coverage_evidence' THEN unit.material_ref ELSE p_attempt_ref END,
                      unit.evidence_unit_ref LIMIT 256
        )
        SELECT 'evidence_unit'::text,evidence.evidence_unit_ref::text,pg_catalog.jsonb_build_object(
            'evidence_unit_ref',evidence.evidence_unit_ref,'source_ref',source_version.source_ref,
            'material_ref',evidence.material_ref,'parent_unit_ref',evidence.parent_unit_ref,
            'attempt_ref',evidence.attempt_ref,'unit_kind',evidence.unit_kind,
            'stable_locator_ref',evidence.stable_locator_ref,'knowledge_version_ref',evidence.knowledge_version_ref,
            'unit_identity_digest_hex',pg_catalog.encode(evidence.unit_identity_digest,'hex'),
            'point_write_digest_hex',pg_catalog.encode(evidence.point_write_digest,'hex'),
            'unit_ordinal',evidence.unit_ordinal,'parent_stable_locator_ref',evidence.parent_stable_locator_ref,
            'token_range',pg_catalog.jsonb_build_object('start_token',evidence.start_token,'end_token_exclusive',evidence.end_token_exclusive),
            'content_byte_range',pg_catalog.jsonb_build_object('start_byte',evidence.start_byte,'end_byte_exclusive',evidence.end_byte_exclusive),
            'content_object_ref',evidence.content_object_ref,'content_digest_hex',pg_catalog.encode(evidence.content_digest,'hex'),
            'retrieval_input_digest_hex',pg_catalog.encode(evidence.retrieval_input_digest,'hex'),
            'required_relations_digest_hex',pg_catalog.encode(evidence.required_relations_digest,'hex'),
            'token_count',evidence.token_count,'chunking_version','knowledge_chunking_v1','created_at',evidence.created_at)
          FROM page AS evidence
          JOIN kb_catalog.material AS material
            ON material.space_ref=evidence.space_ref AND material.material_ref=evidence.material_ref
          JOIN kb_catalog.source_version AS source_version
            ON source_version.space_ref=material.space_ref AND source_version.source_version_ref=material.source_version_ref
         ORDER BY CASE WHEN p_record_kind='coverage_evidence' THEN evidence.material_ref ELSE p_attempt_ref END,
                  evidence.evidence_unit_ref;
    ELSIF p_record_kind='material' THEN
        IF EXISTS (
            SELECT 1 FROM kb_catalog.query_evidence_metadata_v1 AS metadata
             WHERE metadata.space_ref=attempt_row.space_ref AND metadata.record_kind='build_input_material'
           AND EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements(governance_review) AS selected(value)
                        WHERE selected.value->>'source_version_ref'=metadata.record->>'source_version_ref')
               AND metadata.record->>'material_ref' IS NULL
        ) THEN
            RAISE EXCEPTION USING MESSAGE='build_coverage_material_missing';
        END IF;
        RETURN QUERY SELECT metadata.record_kind,metadata.record_ref,metadata.record
          FROM kb_catalog.query_evidence_metadata_v1 AS metadata
         WHERE metadata.space_ref=attempt_row.space_ref AND metadata.record_kind='build_input_material'
           AND EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements(governance_review) AS selected(value)
                        WHERE selected.value->>'source_version_ref'=metadata.record->>'source_version_ref')
           AND (p_after_ref IS NULL OR metadata.record_ref::uuid>p_after_ref)
         ORDER BY metadata.record_ref::uuid LIMIT 256;
    ELSIF p_record_kind='document' THEN
        RETURN QUERY SELECT metadata.record_kind,metadata.record_ref,metadata.record
          FROM kb_catalog.query_evidence_metadata_v1 AS metadata
         WHERE metadata.space_ref=attempt_row.space_ref AND metadata.record_kind='canonical_document'
           AND EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements(governance_review) AS selected(value)
                        WHERE selected.value->>'source_version_ref'=metadata.record->>'source_version_ref')
           AND (p_after_ref IS NULL OR metadata.record_ref::uuid>p_after_ref)
         ORDER BY metadata.record_ref::uuid LIMIT 256;
    ELSIF p_record_kind='source' THEN
        RETURN QUERY SELECT 'source_version'::text,value->>'source_version_ref',value
          FROM pg_catalog.jsonb_array_elements(governance_snapshot->'sources') AS source(value)
         WHERE p_after_ref IS NULL OR (value->>'source_version_ref')::uuid>p_after_ref
         ORDER BY (value->>'source_version_ref')::uuid LIMIT 256;
    ELSE
        RETURN QUERY SELECT 'source_lineage'::text,value->>'source_version_ref',value
          FROM pg_catalog.jsonb_array_elements(governance_snapshot->'lineages') AS lineage(value)
         WHERE p_after_ref IS NULL OR (value->>'source_version_ref')::uuid>p_after_ref
         ORDER BY (value->>'source_version_ref')::uuid LIMIT 256;
    END IF;
    PERFORM pg_catalog.set_config('kb_control.space_ref', COALESCE(previous_space_setting, ''), true);
EXCEPTION WHEN OTHERS THEN
    IF previous_space_setting IS NOT NULL THEN
        PERFORM pg_catalog.set_config('kb_control.space_ref', previous_space_setting, true);
    END IF;
    RAISE;
END;
$$;


ALTER FUNCTION kb_control.read_build_finalization_v1(p_operation_ref uuid, p_attempt_ref uuid, p_record_kind text, p_after_ref uuid, p_after_material_ref uuid) OWNER TO kb_control_owner;

--
-- Name: read_evaluation_governance_v1(jsonb); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.read_evaluation_governance_v1(p_target jsonb, p_source_version_ref uuid)
RETURNS TABLE(record_kind text, record_ref text, record jsonb)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    SET "TimeZone" TO 'UTC'
    AS $$
BEGIN
    RETURN QUERY SELECT * FROM kb_control.read_query_governance_core_v1(
        (p_target->>'knowledge_version_ref')::uuid,p_target,p_source_version_ref);
    -- 采用时的来源沿革与当前权利分别读取，不能用导入包中的家族声明替代采用事实。
    RETURN QUERY SELECT 'source_lineage'::text,p_source_version_ref::text,lineage.value
      FROM kb_control.knowledge_version AS version
      JOIN kb_control.build_attempt AS attempt
        ON attempt.space_ref=version.space_ref AND attempt.attempt_ref=version.accepted_attempt_ref
      JOIN kb_control.operation AS operation ON operation.operation_ref=attempt.created_operation_ref
      CROSS JOIN LATERAL pg_catalog.jsonb_array_elements(operation.build_governance_snapshot->'lineages') AS lineage(value)
     WHERE version.space_ref=(p_target->>'space_ref')::uuid
       AND version.knowledge_version_ref=(p_target->>'knowledge_version_ref')::uuid
       AND p_source_version_ref IS NOT NULL
       AND lineage.value->>'source_version_ref'=p_source_version_ref::text;
END;
$$;


ALTER FUNCTION kb_control.read_evaluation_governance_v1(p_target jsonb, p_source_version_ref uuid) OWNER TO kb_control_owner;

--
-- Name: read_evaluation_identifier_candidates_v1(jsonb, text, text, text[], text[], text[]); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.read_evaluation_identifier_candidates_v1(p_target jsonb, p_identifier text, p_identity_source text, p_user_account_ref text, p_organization_context_ref text, p_department_refs text[], p_position_refs text[], p_scope_refs text[], p_source_refs uuid[], p_material_refs uuid[] DEFAULT ARRAY[]::uuid[]) RETURNS TABLE(record_kind text, record_ref text, record jsonb)
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO ''
    SET "TimeZone" TO 'UTC'
    AS $$ SELECT * FROM kb_control.read_query_identifier_candidates_core_v1(
    (p_target->>'knowledge_version_ref')::uuid,p_identifier,p_identity_source,p_user_account_ref,p_organization_context_ref,p_department_refs,p_position_refs,p_scope_refs,p_target,p_source_refs,p_material_refs) $$;


ALTER FUNCTION kb_control.read_evaluation_identifier_candidates_v1(p_target jsonb, p_identifier text, p_identity_source text, p_user_account_ref text, p_organization_context_ref text, p_department_refs text[], p_position_refs text[], p_scope_refs text[], p_source_refs uuid[], p_material_refs uuid[]) OWNER TO kb_control_owner;

--
-- Name: read_evaluation_reauthorization_v1(jsonb, jsonb, text, bigint, jsonb, uuid[], uuid[]); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.read_evaluation_reauthorization_v1(p_target jsonb, p_scope jsonb, p_purpose text, p_original_access_revision bigint, p_materials jsonb, p_evidence_refs uuid[], p_alias_refs uuid[]) RETURNS TABLE(record_kind text, record_ref text, record jsonb)
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO ''
    SET "TimeZone" TO 'UTC'
    AS $$ SELECT * FROM kb_control.read_query_reauthorization_core_v1(
    (p_target->>'space_ref')::uuid,p_scope,(p_target->>'knowledge_version_ref')::uuid,p_purpose,p_original_access_revision,
    p_materials,p_evidence_refs,p_alias_refs,p_target) $$;


ALTER FUNCTION kb_control.read_evaluation_reauthorization_v1(p_target jsonb, p_scope jsonb, p_purpose text, p_original_access_revision bigint, p_materials jsonb, p_evidence_refs uuid[], p_alias_refs uuid[]) OWNER TO kb_control_owner;

--
-- Name: read_evaluation_target_v1(jsonb); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.read_evaluation_target_v1(p_target jsonb) RETURNS TABLE(record_kind text, record_ref text, record jsonb)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    SET "TimeZone" TO 'UTC'
    AS $$
DECLARE context jsonb;
BEGIN
    context:=kb_control.require_evaluation_target_v1(p_target);
    IF kb_control.application_deletion_pending_v1((p_target->>'space_ref')::uuid) THEN
        RAISE EXCEPTION USING MESSAGE='knowledge_application_maintenance_pending';
    END IF;
    RETURN QUERY SELECT 'evaluation_target_context'::text,p_target->>'knowledge_version_ref',context;
    RETURN QUERY
    SELECT row.record_kind,row.record_ref,row.record FROM kb_control.query_space_access_v1 AS row
     WHERE row.record_kind='space' OR (row.record_kind='knowledge_version' AND row.record_ref=p_target->>'knowledge_version_ref')
    UNION ALL
    SELECT row.record_kind,row.record_ref,row.record FROM kb_catalog.query_retrieval_metadata_v1 AS row
     WHERE row.record->>'knowledge_version_ref'=p_target->>'knowledge_version_ref';
END;
$$;


ALTER FUNCTION kb_control.read_evaluation_target_v1(p_target jsonb) OWNER TO kb_control_owner;

--
-- Name: read_one_shot_terminal_task_v1(uuid, bigint); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.read_one_shot_terminal_task_v1(p_outbox_ref uuid, p_attempt_count bigint) RETURNS SETOF kb_control.outbox
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO ''
    SET "TimeZone" TO 'UTC'
    AS $$
DECLARE task kb_control.outbox%ROWTYPE;
BEGIN
    IF SESSION_USER<>'kb_control_service'
       OR pg_catalog.current_setting('transaction_read_only')<>'on'
       OR pg_catalog.current_setting('transaction_isolation')<>'repeatable read' THEN
        RAISE EXCEPTION USING MESSAGE='one_shot_terminal_reader_forbidden';
    END IF;
    IF p_outbox_ref IS NULL OR p_attempt_count IS NULL OR p_attempt_count<1 THEN
        RAISE EXCEPTION USING MESSAGE='one_shot_terminal_task_identity_invalid';
    END IF;
    SELECT current.* INTO STRICT task FROM kb_control.outbox AS current WHERE current.outbox_ref=p_outbox_ref;
    IF task.task_type NOT IN ('kb-deletion-once','kb-qdrant-control-once','kb-access-change-publish-once',
                             'kb-release-evaluation-once')
       OR task.attempt_count<>p_attempt_count THEN
        RAISE EXCEPTION USING MESSAGE='one_shot_terminal_task_identity_invalid';
    END IF;
    IF task.task_type='kb-deletion-once' AND task.payload->>'target_kind' IN ('cache','grounded_answer')
       AND task.payload ? 'server_governance_context' THEN
        -- 应用义务、终止证据及原终态清理授权由其专属读取器完整校验。
        RETURN QUERY SELECT * FROM kb_control.read_application_terminal_task_v1(p_outbox_ref,p_attempt_count);
        RETURN;
    END IF;
    IF task.state IN ('pending','running','result_unknown') THEN
        RETURN;
    END IF;
    IF task.state NOT IN ('succeeded','failed') OR task.completed_at IS NULL
       OR task.external_result_digest IS NULL OR pg_catalog.octet_length(task.external_result_digest)<>32
       OR (task.state='succeeded'
           AND pg_catalog.jsonb_typeof(task.payload->'server_verified_result') IS DISTINCT FROM 'object') THEN
        RAISE EXCEPTION USING MESSAGE='one_shot_terminal_result_missing';
    END IF;
    RETURN NEXT task;
END;
$$;


ALTER FUNCTION kb_control.read_one_shot_terminal_task_v1(p_outbox_ref uuid, p_attempt_count bigint) OWNER TO kb_control_owner;

--

CREATE FUNCTION kb_control.read_operation_request_digest_v1(p_operation_ref uuid) RETURNS bytea
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO ''
    SET row_security TO 'on'
    AS $$
    SELECT operation.request_digest FROM kb_control.operation AS operation
     WHERE operation.operation_ref = p_operation_ref
       AND SESSION_USER IN ('kb_control_service', 'kb_migrator')
$$;

ALTER FUNCTION kb_control.read_operation_request_digest_v1(p_operation_ref uuid) OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.read_operation_request_digest_v1(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_operation_request_digest_v1(uuid) TO kb_control_service;


-- 唤醒复用领取依赖；展示仍保留全部未完成类型，不能拿展示清单提前启动阻塞任务。
CREATE FUNCTION kb_control.read_operation_followup_v1(p_operation_ref uuid)
RETURNS TABLE(operation_ref uuid,task_types text[],build_required boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT operation.operation_ref,
      ARRAY(SELECT DISTINCT task.task_type FROM kb_control.outbox AS task
        WHERE task.operation_ref=operation.operation_ref
          AND task.space_ref IS NOT DISTINCT FROM operation.space_ref
          AND (task.state IN ('running','result_unknown') OR
            (task.state IN ('pending','failed') AND
              (task.next_attempt_at<=statement_timestamp() OR (task.state='pending' AND task.next_attempt_at IS NULL))))
          AND kb_control.outbox_dependencies_ready_v1(task,kb_control.backup_member_freeze_active_v1())
        ORDER BY task.task_type),
      operation.command_type='knowledge_version.build.v1'
        AND operation.state IN ('accepted','running')
        AND NOT EXISTS(SELECT 1 FROM kb_control.outbox AS task
          WHERE task.operation_ref=operation.operation_ref
            AND task.space_ref IS NOT DISTINCT FROM operation.space_ref AND task.state<>'succeeded')
        AND EXISTS(SELECT 1 FROM kb_control.build_attempt AS attempt
          WHERE attempt.created_operation_ref=operation.operation_ref AND attempt.space_ref=operation.space_ref
            AND ((attempt.state='running' AND attempt.worker_start_ref IS NULL)
              OR attempt.state='revoking'))
      FROM kb_control.operation AS operation WHERE operation.operation_ref=p_operation_ref;
$$;
ALTER FUNCTION kb_control.read_operation_followup_v1(uuid) OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.read_operation_followup_v1(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_operation_followup_v1(uuid) TO kb_control_service;

-- 摘要读取关联待办、原评测运行和可见原包重试链，不返回内部载荷或各阶段明细。
CREATE FUNCTION kb_control.operation_progress_v1(p_operation_ref uuid,p_authority jsonb DEFAULT NULL) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' SET "TimeZone" TO 'UTC' AS $$
DECLARE operation kb_control.operation%ROWTYPE; run kb_control.evaluation_run%ROWTYPE;
    has_running boolean; has_unknown boolean; has_due boolean; has_failure boolean; has_pending boolean; next_attempt timestamptz;
    backup_freeze_active boolean; retry_successor jsonb;
    phase text; action text; refresh boolean; reason text; cleaning boolean; task_types jsonb; cleanup_reason text;
BEGIN
    SELECT * INTO STRICT operation FROM kb_control.operation WHERE operation_ref=p_operation_ref;
    IF operation.command_type='import_package.accept.v1' AND operation.state='failed_retryable' THEN
        WITH RECURSIVE chain AS (
            SELECT operation_ref,space_ref,import_manifest_digest,import_retry_previous_operation_ref,state,accepted_at
              FROM kb_control.operation root WHERE root.operation_ref=p_operation_ref
                AND kb_control.management_operation_visible_v1(root.operation_ref,p_authority)
            UNION
            SELECT successor.operation_ref,successor.space_ref,successor.import_manifest_digest,
                   successor.import_retry_previous_operation_ref,successor.state,successor.accepted_at
              FROM kb_control.operation successor JOIN chain previous
                ON successor.import_retry_previous_operation_ref=previous.operation_ref
               AND successor.space_ref=previous.space_ref
               AND successor.import_manifest_digest=previous.import_manifest_digest
             WHERE previous.state='failed_retryable' AND successor.command_type='import_package.accept.v1'
               AND kb_control.management_operation_visible_v1(successor.operation_ref,p_authority)
        ) SELECT jsonb_build_object('operation_ref',latest.operation_ref,'state',latest.state)
            INTO retry_successor FROM chain latest WHERE latest.operation_ref<>p_operation_ref
              AND NOT EXISTS(SELECT 1 FROM chain child WHERE child.import_retry_previous_operation_ref=latest.operation_ref)
            ORDER BY latest.accepted_at DESC,latest.operation_ref DESC LIMIT 1;
    END IF;
    IF operation.command_type='space.publication.v1' THEN
        SELECT publication.phase,publication.blocker INTO phase,reason FROM kb_control.space_publication publication
          WHERE publication.publication_ref=p_operation_ref;
        refresh:=phase NOT IN ('stopped','published','blocked','awaiting_confirmation');
        action:=CASE WHEN phase='awaiting_confirmation' THEN 'review' WHEN phase='blocked' THEN 'inspect'
                     WHEN refresh THEN 'wait' ELSE 'none' END;
        reason:=CASE WHEN phase='stopped' THEN 'publication_stopped' ELSE reason END;
        phase:=CASE WHEN phase IN ('stopped','published') THEN 'completed'
                    WHEN phase='awaiting_confirmation' THEN 'waiting_review' WHEN phase='blocked' THEN 'blocked'
                    ELSE 'running' END;
        RETURN jsonb_build_object('phase',phase,'needs_refresh',refresh,'next_action',action,
            'next_attempt_at',NULL,'reason_code',reason,'evaluation_run_ref',NULL,'task_types','[]'::jsonb);
    END IF;
    backup_freeze_active:=kb_control.backup_member_freeze_active_v1();
    SELECT COALESCE(bool_or(task.state='running'),false),COALESCE(bool_or(task.state='result_unknown'),false),
        COALESCE(bool_or(task.state IN ('pending','failed')
            AND (task.next_attempt_at<=statement_timestamp() OR (task.state='pending' AND task.next_attempt_at IS NULL))
            AND kb_control.outbox_dependencies_ready_v1(task,backup_freeze_active)),false),
        COALESCE(bool_or(task.state='failed' AND task.next_attempt_at IS NULL),false),
        COALESCE(bool_or(task.state='pending'),false),
        min(task.next_attempt_at) FILTER(WHERE task.next_attempt_at>statement_timestamp()),
        COALESCE(jsonb_agg(DISTINCT task.task_type ORDER BY task.task_type),'[]'::jsonb),
        min(task.payload->>'terminal_reason_code') FILTER(
            WHERE task.payload->>'terminal_reason_code'<>'successful_index_finalization')
      INTO has_running,has_unknown,has_due,has_failure,has_pending,next_attempt,task_types,cleanup_reason
      FROM kb_control.outbox AS task WHERE task.operation_ref=p_operation_ref
        AND task.space_ref IS NOT DISTINCT FROM operation.space_ref AND task.state<>'succeeded';
    SELECT observed.* INTO run FROM kb_control.evaluation_run AS observed
      JOIN kb_control.outbox AS task ON task.outbox_ref=observed.run_ref
     WHERE task.operation_ref=p_operation_ref AND task.task_type='kb-release-evaluation-once';
    cleaning:=EXISTS(SELECT 1 FROM kb_control.deletion_obligation WHERE created_operation_ref=p_operation_ref AND state<>'succeeded');
    reason:=COALESCE(operation.failure_code,run.failure_code,cleanup_reason);
    IF has_unknown OR operation.state='result_unknown' THEN
        phase:='result_unknown'; action:='reconcile'; refresh:=true;
    ELSIF operation.state IN ('accepted','running') AND EXISTS (
        SELECT 1 FROM kb_control.import_cleanup_wait WHERE operation_ref=p_operation_ref
    ) THEN
        phase:='queued'; action:='wait'; refresh:=true; reason:='import_content_cleanup_pending';
    ELSIF has_running OR has_due THEN
        phase:=CASE WHEN cleaning THEN 'cleaning' WHEN has_running THEN 'running' ELSE 'queued' END;
        action:='wait'; refresh:=true;
    ELSIF next_attempt IS NOT NULL THEN
        phase:='waiting_maintenance'; action:='wait'; refresh:=false;
    ELSIF has_failure THEN
        phase:='blocked'; action:='inspect'; refresh:=false;
    ELSIF has_pending THEN
        phase:='blocked'; action:='inspect'; refresh:=false;
        reason:=COALESCE(reason,'outbox_dependency_unavailable');
    ELSIF run.run_ref IS NOT NULL AND run.result_canonical_bytes IS NULL THEN
        IF run.execution_receipt_canonical_bytes IS NULL THEN
            phase:=CASE WHEN run.execution_finished_at IS NULL THEN 'running' ELSE 'waiting_receipt' END;
            action:='wait'; refresh:=true;
        ELSIF run.failure_code IS NULL AND EXISTS(
            SELECT 1 FROM kb_control.evaluation_run_axis AS axis
             WHERE axis.space_ref=run.space_ref AND axis.run_ref=run.run_ref AND axis.retired_at IS NULL
               AND axis.review_target_digest IS NOT NULL AND NOT EXISTS(
                 SELECT 1 FROM kb_control.evaluation_human_review AS review
                  WHERE review.space_ref=axis.space_ref AND review.target_digest=axis.review_target_digest)) THEN
            phase:='waiting_review'; action:='review'; refresh:=false;
        ELSE
            phase:='waiting_adoption'; action:='wait'; refresh:=true;
        END IF;
    ELSIF operation.state IN ('accepted','running') THEN
        phase:=CASE WHEN cleaning THEN 'cleaning' ELSE 'running' END; action:='wait'; refresh:=true;
        IF NOT cleaning AND operation.command_type='knowledge_version.build.v1' AND EXISTS (
            SELECT 1 FROM kb_control.build_attempt AS attempt
             WHERE attempt.created_operation_ref=operation.operation_ref AND attempt.state='revoking'
        ) THEN
            phase:='finalizing';
        END IF;
        IF operation.command_type='knowledge_version.build.v1' AND EXISTS (
            SELECT 1 FROM kb_control.build_attempt AS attempt
             WHERE attempt.created_operation_ref=operation.operation_ref AND attempt.state='running'
               AND attempt.worker_start_ref IS NOT NULL
        ) THEN
            reason:=COALESCE(reason,'build_worker_claimed');
        END IF;
    ELSIF operation.state='succeeded' THEN
        phase:='completed'; action:='none'; refresh:=false;
    ELSIF retry_successor IS NOT NULL AND NOT cleaning THEN
        phase:='completed'; action:='none';
        refresh:=retry_successor->>'state' IN ('accepted','running','result_unknown');
    ELSIF operation.command_type='import_package.accept.v1' AND operation.state='failed_retryable' AND NOT cleaning THEN
        phase:='blocked'; action:='retry'; refresh:=false;
    ELSE
        phase:='blocked'; action:='inspect'; refresh:=false;
    END IF;
    RETURN jsonb_build_object('phase',phase,'needs_refresh',refresh,'next_action',action,
        'next_attempt_at',next_attempt,'reason_code',reason,'evaluation_run_ref',run.run_ref,'task_types',task_types)
        || CASE WHEN retry_successor IS NOT NULL THEN jsonb_build_object('retry_successor',retry_successor) ELSE '{}'::jsonb END;
END;
$$;
ALTER FUNCTION kb_control.operation_progress_v1(uuid,jsonb) OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.operation_progress_v1(uuid,jsonb) FROM PUBLIC;

CREATE FUNCTION kb_control.read_operation_status_v1(p_operation_ref uuid, p_authority jsonb DEFAULT NULL::jsonb) RETURNS TABLE(operation_ref uuid, space_ref uuid, command_type text, state text, result_digest bytea, failure_code text, accepted_at timestamp with time zone, completed_at timestamp with time zone, status_detail jsonb, observed_at timestamp with time zone)
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO ''
    SET "TimeZone" TO 'UTC'
    AS $$
    SELECT operation.operation_ref, operation.space_ref, operation.command_type, operation.state,
           operation.result_digest, operation.failure_code, operation.accepted_at,
           operation.completed_at,
           CASE WHEN kb_control.management_operation_visible_v1(p_operation_ref,p_authority)
           THEN pg_catalog.jsonb_strip_nulls(
               pg_catalog.jsonb_build_object(
                   'retry_previous_operation_ref', CASE WHEN kb_control.management_operation_visible_v1(
                       operation.import_retry_previous_operation_ref,p_authority)
                       THEN operation.import_retry_previous_operation_ref END,
                   'import_manifest_digest', CASE
                       WHEN operation.command_type = 'import_package.accept.v1'
                           THEN 'sha256:' || pg_catalog.encode(operation.import_manifest_digest, 'hex')
                       ELSE NULL
                   END,
                   'build_setup_tasks', (
                       SELECT pg_catalog.jsonb_agg(
                                  pg_catalog.jsonb_build_object(
                                      'outbox_ref', task.outbox_ref,
                                      'task_type', task.task_type,
                                      'action_code', task.payload ->> 'action_code',
                                      'state', task.state,
                                      'retry_pending',
                                          task.state = 'failed'
                                          AND task.next_attempt_at IS NOT NULL,
                                      'reconciliation_required',
                                          task.state = 'result_unknown'
                                          OR (
                                              task.state = 'running'
                                              AND coalesce(task.payload #> '{reconciliation,reconcile_only}'
                                                  = pg_catalog.to_jsonb(true),false)
                                          )
                                  ) || CASE WHEN task.payload->'prepare_collection'='true'::jsonb
                                      THEN '{"prepare_collection":true}'::jsonb ELSE '{}'::jsonb END
                                  ORDER BY task.created_at, task.outbox_ref
                              )
                         FROM kb_control.outbox AS task
                        WHERE task.operation_ref = operation.operation_ref
                          AND operation.command_type='knowledge_version.build.v1'
                          AND task.task_type='kb-qdrant-control-once'
                          AND task.payload->>'action_code' IN ('build_collection_create','writer_credential_issue')
                          AND EXISTS(SELECT 1 FROM kb_control.build_attempt AS initial
                            WHERE initial.created_operation_ref=operation.operation_ref AND initial.state='running')
                   ),
                   'deletion_obligations', (
                       SELECT CASE WHEN pg_catalog.count(*) = 0 THEN NULL
                                   ELSE pg_catalog.jsonb_build_object(
                                       'total_count', pg_catalog.count(*),
                                       'succeeded_count', pg_catalog.count(*) FILTER (
                                           WHERE obligation.state = 'succeeded'
                                       ),
                                       'completed_late_count', pg_catalog.count(*) FILTER (
                                           WHERE obligation.state = 'succeeded' AND obligation.completed_at >= obligation.due_at
                                       ),
                                       'earliest_due_at', pg_catalog.min(obligation.due_at),
                                       'still_blocking', pg_catalog.bool_or(
                                           obligation.state <> 'succeeded'
                                       )
                                   )
                              END
                         FROM kb_control.deletion_obligation AS obligation
                        WHERE obligation.created_operation_ref = operation.operation_ref
                          AND operation.command_type IN (
                              'build_attempt.cancel.v1', 'knowledge_version.delete.v1',
                              'knowledge_version.build.v1', 'material_access.assign.v1',
                              'source.revoke.v1',
                              'source.rights_expire.internal.v1', 'space.close.v1'
                          )
                   ),
                   'knowledge_version', (
                       SELECT pg_catalog.jsonb_build_object(
                                  'knowledge_version_ref', version.knowledge_version_ref,
                                  'source_snapshot_ref', version.source_snapshot_ref,
                                  'build_input_digest',
                                      'sha256:' || pg_catalog.encode(
                                          version.build_input_digest, 'hex'
                                      ),
                                  'built_access_revision', version.built_access_revision::text,
                                  'state', version.state,
                                  'state_revision', version.state_revision::text
                              )
                         FROM kb_control.knowledge_version AS version
                        WHERE operation.command_type IN (
                                  'build_attempt.cancel.v1', 'knowledge_version.build.v1',
                                  'knowledge_version.delete.v1'
                              )
                          AND (
                              version.created_operation_ref = operation.operation_ref
                              OR EXISTS (
                               SELECT 1
                                 FROM kb_control.deletion_obligation AS obligation
                                WHERE obligation.created_operation_ref = operation.operation_ref
                                  AND (
                                      (
                                          obligation.trigger_object_kind = 'knowledge_version'
                                          AND obligation.trigger_object_ref
                                              = version.knowledge_version_ref::text
                                      ) OR (
                                          obligation.trigger_object_kind = 'build_attempt'
                                          AND EXISTS (
                                              SELECT 1
                                                FROM kb_control.build_attempt AS attempt
                                               WHERE attempt.space_ref = version.space_ref
                                                 AND attempt.knowledge_version_ref
                                                     = version.knowledge_version_ref
                                                 AND attempt.attempt_ref::text
                                                     = obligation.trigger_object_ref
                                          )
                                      )
                                  )
                              )
                          )
                   ),
                   'build_attempt', (
                       SELECT pg_catalog.jsonb_build_object(
                                  'attempt_ref', attempt.attempt_ref,
                                  'knowledge_version_ref', attempt.knowledge_version_ref,
                                  'collection_ref', attempt.collection_ref,
                                  'writer_credential_ref', attempt.writer_credential_ref,
                                  'credential_expires_at', attempt.credential_expires_at,
                                  'reuse_base', attempt.reuse_base,
                                  'reuse_summary', CASE WHEN attempt.reuse_summary
                                      <> '{"reused":0,"recomputed":0,"reasons":{}}'::jsonb
                                      THEN attempt.reuse_summary END,
                                  'state', attempt.state
                              )
                         FROM kb_control.build_attempt AS attempt
                        WHERE operation.command_type IN (
                                  'build_attempt.cancel.v1', 'knowledge_version.build.v1'
                              )
                          AND (
                              attempt.created_operation_ref = operation.operation_ref
                              OR EXISTS (
                               SELECT 1
                                 FROM kb_control.deletion_obligation AS obligation
                                WHERE obligation.created_operation_ref = operation.operation_ref
                                  AND obligation.trigger_object_kind = 'build_attempt'
                                  AND obligation.trigger_object_ref = attempt.attempt_ref::text
                              )
                          )
                   ),
                   'development_evaluation', (
                       SELECT pg_catalog.jsonb_build_object(
                                  'run_ref', run.run_ref,
                                  'result_kind', result.record->>'result_kind',
                                  'decision', result.record->>'decision'
                              )
                         FROM kb_control.evaluation_run AS run
                         JOIN kb_control.outbox AS task ON task.outbox_ref=run.run_ref
                         CROSS JOIN LATERAL (
                             SELECT pg_catalog.convert_from(run.result_canonical_bytes,'UTF8')::jsonb AS record
                         ) AS result
                        WHERE operation.command_type='knowledge_version.evaluate.v1'
                          AND task.operation_ref=operation.operation_ref
                          AND run.result_canonical_bytes IS NOT NULL
                         ORDER BY run.run_ref DESC LIMIT 1
                   ),
                   'backup_set', (
                       SELECT pg_catalog.jsonb_build_object(
                                  'backup_set_ref', backup.backup_set_ref,
                                  'state', backup.state
                              )
                         FROM kb_control.backup_set AS backup
                        WHERE operation.command_type IN (
                                  'backup.create.v1', 'backup.verify.v1', 'restore.verify.v1'
                              )
                          AND (
                              backup.created_operation_ref = operation.operation_ref
                              OR EXISTS (
                                  SELECT 1
                                    FROM kb_control.recovery_check AS recovery
                                   WHERE recovery.created_operation_ref = operation.operation_ref
                                     AND recovery.backup_set_ref = backup.backup_set_ref
                              )
                          )
                   ),
                   'recovery_check', (
                       SELECT pg_catalog.jsonb_build_object(
                                  'recovery_check_ref', recovery.recovery_check_ref,
                                  'state', recovery.state,
                                  'required_data_complete', recovery.required_data_complete
                              )
                         FROM kb_control.recovery_check AS recovery
                        WHERE recovery.created_operation_ref = operation.operation_ref
                          AND operation.command_type IN ('backup.verify.v1', 'restore.verify.v1')
                   )
               )
           ) || CASE WHEN operation.import_diagnostics <> '[]'::jsonb
                -- part=null 表示未定位到部件，属于诊断合同；不能递归剥离其中的空值。
                THEN pg_catalog.jsonb_build_object('import_diagnostics', operation.import_diagnostics)
                ELSE '{}'::jsonb END
            ELSE '{}'::jsonb END || jsonb_build_object('progress',kb_control.operation_progress_v1(operation.operation_ref,p_authority)),
           pg_catalog.clock_timestamp()
     FROM kb_control.operation AS operation
     WHERE operation.operation_ref = p_operation_ref
       AND kb_control.management_operation_visible_v1(p_operation_ref,p_authority)
       AND SESSION_USER IN ('kb_control_service', 'kb_migrator')
$$;


ALTER FUNCTION kb_control.read_operation_status_v1(p_operation_ref uuid, p_authority jsonb) OWNER TO kb_control_owner;

--
-- Name: read_postgres_deletion_v1(uuid, uuid, bigint, jsonb); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.read_postgres_deletion_v1(p_outbox_ref uuid, p_operation_ref uuid, p_attempt_count bigint, p_exact_payload jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $_$
DECLARE
    task kb_control.outbox%ROWTYPE;
    obligation kb_control.deletion_obligation%ROWTYPE;
    source_task kb_control.outbox%ROWTYPE;
    retirement_wal_file text;
    preparation jsonb;
    dependency jsonb;
    relation jsonb;
    relations jsonb := '[]'::jsonb;
    remaining_paths text[] := ARRAY[]::text[];
    remaining_wal text[];
    old_path text;
    relation_name text;
    expected_oid oid;
    current_path text;
    alias_absent boolean := true;
    target_absent boolean;
    prior_space text;
    position integer;
BEGIN
    IF SESSION_USER <> 'kb_control_service'
       OR pg_catalog.current_setting('transaction_read_only') <> 'on'
       OR pg_catalog.current_setting('transaction_isolation') <> 'repeatable read' THEN
        RAISE EXCEPTION USING MESSAGE='postgres_deletion_reader_forbidden';
    END IF;
    IF pg_catalog.current_setting('wal_recycle')<>'off' OR pg_catalog.current_setting('wal_init_zero')<>'on' THEN
        RAISE EXCEPTION USING MESSAGE='postgres_deletion_wal_storage_policy_invalid';
    END IF;
    IF EXISTS (SELECT 1 FROM kb_control.backup_set AS backup WHERE backup.state='creating'
        AND NOT EXISTS (SELECT 1 FROM kb_control.outbox AS release_task
                        WHERE release_task.operation_ref=backup.created_operation_ref
                          AND release_task.task_type='kb-backup-once')) THEN
        RAISE EXCEPTION USING MESSAGE='postgres_deletion_backup_freeze_active';
    END IF;
    SELECT * INTO STRICT task FROM kb_control.outbox
     WHERE outbox_ref=p_outbox_ref AND operation_ref=p_operation_ref
       AND attempt_count=p_attempt_count AND task_type='kb-deletion-once'
       AND state='running' AND (payload-'reconciliation')=p_exact_payload;
    SELECT * INTO STRICT obligation FROM kb_control.deletion_obligation
     WHERE outbox_ref=task.outbox_ref AND obligation_ref=(task.payload->>'obligation_ref')::uuid
       AND created_operation_ref=task.operation_ref AND space_ref IS NOT DISTINCT FROM task.space_ref
       AND target_kind=task.payload->>'target_kind' AND target_ref=task.payload->>'target_ref'
       AND target_kind IN ('postgres_relation','postgres_wal','identifier_alias') AND state='running';
    IF obligation.target_kind='postgres_relation' THEN
        preparation := task.payload->'server_preparation';
        retirement_wal_file:=obligation.postgres_retirement_wal_file;
    ELSE
        dependency:=task.payload->'server_dependency';
        SELECT * INTO STRICT source_task FROM kb_control.outbox
         WHERE outbox_ref=(dependency->>'source_outbox_ref')::uuid
           AND operation_ref=task.operation_ref AND space_ref IS NOT DISTINCT FROM task.space_ref
           AND task_type='kb-deletion-once' AND state='succeeded'
           AND payload->>'target_kind'='postgres_relation'
           AND payload#>>'{server_preparation,preparation_ref}'=dependency->>'preparation_ref';
        preparation:=source_task.payload->'server_preparation';
        SELECT source.postgres_retirement_wal_file INTO STRICT retirement_wal_file
          FROM kb_control.deletion_obligation AS source
         WHERE source.outbox_ref=source_task.outbox_ref
           AND source.obligation_ref=(source_task.payload->>'obligation_ref')::uuid
           AND source.space_ref IS NOT DISTINCT FROM task.space_ref
           AND source.created_operation_ref=task.operation_ref
           AND source.target_kind='postgres_relation' AND source.state='succeeded'
           AND source.trigger_object_kind=obligation.trigger_object_kind
           AND source.trigger_object_ref=obligation.trigger_object_ref;
        IF obligation.target_kind='postgres_wal'
           AND dependency->>'deletion_wal_file' IS DISTINCT FROM preparation->>'deletion_wal_file' THEN
            RAISE EXCEPTION USING MESSAGE='postgres_deletion_dependency_invalid';
        END IF;
    END IF;
    IF pg_catalog.jsonb_typeof(preparation) IS DISTINCT FROM 'object'
       OR preparation->>'preparation_ref' IS NULL
       OR preparation->>'deletion_wal_file' !~ '^[0-9A-F]{24}$'
       OR pg_catalog.jsonb_typeof(preparation->'old_relation_paths') IS DISTINCT FROM 'array'
       OR pg_catalog.jsonb_array_length(preparation->'deleted_relation_names')<1
       OR pg_catalog.jsonb_array_length(preparation->'deleted_relation_names')
          <>pg_catalog.jsonb_array_length(preparation->'deleted_relation_oids')
       OR pg_catalog.jsonb_array_length(preparation->'old_relation_paths')
          <pg_catalog.jsonb_array_length(preparation->'deleted_relation_oids') THEN
        RAISE EXCEPTION USING MESSAGE='postgres_deletion_preparation_invalid';
    END IF;
    FOR old_path IN SELECT value FROM pg_catalog.jsonb_array_elements_text(preparation->'old_relation_paths') LOOP
        IF old_path !~ '^base/[0-9]+/[0-9]+(_fsm|_vm|_init)?(\.[0-9]+)?$' THEN
            RAISE EXCEPTION USING MESSAGE='postgres_deletion_file_identity_invalid';
        END IF;
        IF (pg_catalog.pg_stat_file(old_path,true)).size IS NOT NULL THEN
            remaining_paths:=array_append(remaining_paths,old_path);
        END IF;
    END LOOP;
    FOR position IN 0..pg_catalog.jsonb_array_length(preparation->'deleted_relation_names')-1 LOOP
        relation_name:=preparation->'deleted_relation_names'->>position;
        expected_oid:=(preparation->'deleted_relation_oids'->>position)::oid;
        old_path:=preparation->'old_relation_paths'->>position;
        -- 准备记录固定了原表名和 OID。当前表还须属于受管 schema 并已向实际维护角色授权。
        SELECT pg_catalog.pg_relation_filepath(c.oid) INTO current_path
          FROM pg_catalog.pg_class AS c JOIN pg_catalog.pg_namespace AS n ON n.oid=c.relnamespace
         WHERE c.oid=expected_oid AND c.relkind='r' AND n.nspname IN ('kb_catalog','kb_control')
           AND pg_catalog.format('%I.%I',n.nspname,c.relname)=relation_name
           AND pg_catalog.has_table_privilege(SESSION_USER,c.oid,'MAINTAIN');
        IF current_path IS NULL THEN
            RAISE EXCEPTION USING MESSAGE='postgres_deletion_relation_identity_changed';
        END IF;
        relation:=pg_catalog.jsonb_build_object('relation_name',relation_name,'relation_oid',expected_oid::bigint,
            'old_main_path',old_path,'current_main_path',current_path,
            'rewrite_required',old_path=ANY(remaining_paths) AND current_path=old_path);
        relations:=relations||pg_catalog.jsonb_build_array(relation);
    END LOOP;
    SELECT COALESCE(array_agg(name ORDER BY name),ARRAY[]::text[]) INTO remaining_wal
      FROM pg_catalog.pg_ls_waldir()
     WHERE name ~ '^[0-9A-F]{24}$' AND name COLLATE "C" <= retirement_wal_file COLLATE "C";
    IF obligation.target_kind='identifier_alias' THEN
        prior_space:=pg_catalog.current_setting('kb_control.space_ref',true);
        PERFORM pg_catalog.set_config('kb_control.space_ref',task.space_ref::text,true);
        SELECT NOT EXISTS(SELECT 1 FROM kb_catalog.query_evidence_metadata_v1
             WHERE space_ref=task.space_ref AND record_kind='identifier_alias'
               AND record_ref=obligation.target_ref) INTO alias_absent;
        PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(prior_space,''),true);
    END IF;
    target_absent:=retirement_wal_file IS NOT NULL AND cardinality(remaining_paths)=0
                   AND cardinality(remaining_wal)=0 AND alias_absent;
    RETURN pg_catalog.jsonb_build_object('schema_version',1,'obligation_ref',obligation.obligation_ref,
        'target_kind',obligation.target_kind,'target_ref',obligation.target_ref,
        'preparation_ref',preparation->>'preparation_ref','retirement_wal_file',retirement_wal_file,'relations',relations,
        'remaining_relation_paths',remaining_paths,'remaining_wal_files',remaining_wal,
        'alias_absent',alias_absent,'target_absent',target_absent);
END;
$_$;


ALTER FUNCTION kb_control.read_postgres_deletion_v1(p_outbox_ref uuid, p_operation_ref uuid, p_attempt_count bigint, p_exact_payload jsonb) OWNER TO kb_control_owner;

--
-- Name: read_query_governance_core_v1(uuid, jsonb); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.read_query_governance_core_v1(p_knowledge_version_ref uuid, p_evaluation_target jsonb, p_source_version_ref uuid) RETURNS TABLE(record_kind text, record_ref text, record jsonb)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    SET "TimeZone" TO 'UTC'
    AS $_$
DECLARE
    selected_space uuid;
    observed_at timestamptz := pg_catalog.transaction_timestamp();
    sealed_sources jsonb;
BEGIN
    IF p_evaluation_target IS NOT NULL THEN
        PERFORM kb_control.require_evaluation_target_v1(p_evaluation_target);
        IF p_knowledge_version_ref::text IS DISTINCT FROM p_evaluation_target->>'knowledge_version_ref' THEN
            RAISE EXCEPTION USING MESSAGE='evaluation_target_version_mismatch';
        END IF;
    END IF;
    IF SESSION_USER <> 'kb_query_reader'
       OR pg_catalog.current_setting('transaction_read_only') <> 'on'
       OR pg_catalog.current_setting('transaction_isolation') <> 'repeatable read'
       OR pg_catalog.current_setting('kb_control.space_ref', true) IS NULL
       OR pg_catalog.current_setting('kb_control.space_ref', true) !~
          '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$' THEN
        RAISE EXCEPTION USING MESSAGE = 'knowledge_query_governance_forbidden';
    END IF;
    selected_space := pg_catalog.current_setting('kb_control.space_ref')::uuid;
    IF kb_control.application_deletion_pending_v1(selected_space) THEN
        RAISE EXCEPTION USING MESSAGE='knowledge_application_maintenance_pending';
    END IF;
    SELECT snapshot.record->'source_items' INTO STRICT sealed_sources
      FROM kb_control.knowledge_version AS version
      JOIN kb_control.space_registry AS registry USING (space_ref)
      JOIN kb_control.build_attempt AS attempt
        ON (attempt.space_ref, attempt.knowledge_version_ref, attempt.attempt_ref)
         = (version.space_ref, version.knowledge_version_ref, version.accepted_attempt_ref)
      JOIN kb_catalog.query_retrieval_metadata_v1 AS snapshot
        ON snapshot.space_ref=version.space_ref AND snapshot.record_kind='freshness_snapshot'
       AND snapshot.record->>'knowledge_version_ref'=version.knowledge_version_ref::text
     WHERE version.space_ref=selected_space AND version.knowledge_version_ref=p_knowledge_version_ref
       AND (p_evaluation_target IS NOT NULL OR registry.active_knowledge_version_ref=version.knowledge_version_ref)
       AND registry.state='active' AND registry.pending_access_revision IS NULL
       AND registry.pending_access_change_digest IS NULL AND registry.pending_access_operation_ref IS NULL
       AND (p_evaluation_target IS NOT NULL OR version.state='active')
       AND attempt.state='succeeded' AND (snapshot.record->>'access_revision')::bigint>=version.built_access_revision
       AND (snapshot.record->>'access_revision')::bigint<=registry.access_revision;
    IF pg_catalog.jsonb_typeof(sealed_sources) IS DISTINCT FROM 'array'
       OR pg_catalog.jsonb_array_length(sealed_sources)=0 THEN
        RAISE EXCEPTION USING MESSAGE='knowledge_query_governance_missing';
    END IF;
    -- 来源关系及候选全集在构建提交时核定。查询只读取这个版本的成员，
    -- 后续上传与使用确认不替换成员；回收、撤权及有效期仍读取实时目录。
    RETURN QUERY
    SELECT metadata.record_kind,metadata.record_ref,
        CASE WHEN pg_catalog.octet_length(metadata.record::text)<=1048576
             THEN metadata.record || pg_catalog.jsonb_build_object(
                 'currentness',member.value->>'currentness',
                 'access_state',CASE WHEN metadata.record->>'access_state'='readable'
                     AND (metadata.record->>'rights_effective_at')::timestamptz<=observed_at
                     AND (metadata.record->'rights_expires_at'='null'::jsonb
                          OR observed_at<(metadata.record->>'rights_expires_at')::timestamptz)
                     THEN 'readable' ELSE CASE WHEN metadata.record->>'access_state'='readable' THEN 'revoked' ELSE metadata.record->>'access_state' END END,
                 'conflict_group_ref',member.value->'conflict_group_ref','next_transition_at',NULL)
             ELSE NULL END
      FROM pg_catalog.jsonb_array_elements(sealed_sources) AS member(value)
      JOIN kb_catalog.query_evidence_metadata_v1 AS metadata
        ON metadata.space_ref=selected_space AND metadata.record_kind='source_version'
       AND metadata.record_ref=member.value->>'source_version_ref'
     WHERE p_source_version_ref IS NULL OR metadata.record_ref=p_source_version_ref::text
     ORDER BY metadata.record_ref COLLATE pg_catalog."C" LIMIT 257;
END;
$_$;


ALTER FUNCTION kb_control.read_query_governance_core_v1(p_knowledge_version_ref uuid, p_evaluation_target jsonb, p_source_version_ref uuid) OWNER TO kb_control_owner;

--
-- Name: read_query_governance_v1(uuid); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.read_query_governance_v1(p_knowledge_version_ref uuid) RETURNS TABLE(record_kind text, record_ref text, record jsonb)
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO ''
    SET "TimeZone" TO 'UTC'
    AS $$ SELECT * FROM kb_control.read_query_governance_core_v1(p_knowledge_version_ref,NULL::jsonb,NULL::uuid) $$;


ALTER FUNCTION kb_control.read_query_governance_v1(p_knowledge_version_ref uuid) OWNER TO kb_control_owner;

--
-- Name: read_query_identifier_candidates_core_v1(uuid, text, text, text[], text[], text[], jsonb); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.read_query_identifier_candidates_core_v1(p_knowledge_version_ref uuid, p_identifier text, p_identity_source text, p_user_account_ref text, p_organization_context_ref text, p_department_refs text[], p_position_refs text[], p_scope_refs text[], p_evaluation_target jsonb, p_source_refs uuid[], p_material_refs uuid[] DEFAULT ARRAY[]::uuid[]) RETURNS TABLE(record_kind text, record_ref text, record jsonb)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    SET "TimeZone" TO 'UTC'
    AS $_$
DECLARE
    selected_space uuid;
    selected_attempt uuid;
BEGIN
    IF p_evaluation_target IS NOT NULL THEN
        PERFORM kb_control.require_evaluation_target_v1(p_evaluation_target);
        IF p_knowledge_version_ref::text IS DISTINCT FROM p_evaluation_target->>'knowledge_version_ref' THEN
            RAISE EXCEPTION USING MESSAGE='evaluation_target_version_mismatch';
        END IF;
    END IF;
    IF SESSION_USER <> 'kb_query_reader'
       OR pg_catalog.current_setting('transaction_read_only') <> 'on'
       OR pg_catalog.current_setting('transaction_isolation') <> 'repeatable read'
       OR pg_catalog.current_setting('kb_control.space_ref', true) IS NULL
       OR pg_catalog.current_setting('kb_control.space_ref', true) !~
          '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'
       OR p_source_refs IS NULL OR pg_catalog.array_position(p_source_refs,NULL) IS NOT NULL
       OR p_material_refs IS NULL OR pg_catalog.array_position(p_material_refs,NULL) IS NOT NULL
       OR p_identifier IS NULL OR p_identifier !~ '^(?:DOC-[A-Z0-9]{1,32}|[A-Z]{2}-[0-9]{4}-[A-Z])$'
       OR COALESCE(p_identity_source NOT IN ('workbench'), true)
       OR p_user_account_ref IS NULL OR p_user_account_ref = ''
       OR p_organization_context_ref IS NULL OR p_organization_context_ref = ''
       OR p_department_refs IS NULL OR p_position_refs IS NULL OR p_scope_refs IS NULL
       OR pg_catalog.array_position(p_department_refs, NULL) IS NOT NULL
       OR pg_catalog.array_position(p_position_refs, NULL) IS NOT NULL
       OR pg_catalog.array_position(p_scope_refs, NULL) IS NOT NULL THEN
        RAISE EXCEPTION USING MESSAGE = 'knowledge_query_identifier_reader_forbidden';
    END IF;
    selected_space := pg_catalog.current_setting('kb_control.space_ref')::uuid;
    IF kb_control.application_deletion_pending_v1(selected_space) THEN
        RAISE EXCEPTION USING MESSAGE='knowledge_application_maintenance_pending';
    END IF;
    SELECT version.accepted_attempt_ref
      INTO STRICT selected_attempt FROM kb_control.space_registry AS registry
      JOIN kb_control.knowledge_version AS version
        ON (version.space_ref, version.knowledge_version_ref)
         = (registry.space_ref, CASE WHEN p_evaluation_target IS NULL THEN registry.active_knowledge_version_ref ELSE p_knowledge_version_ref END)
     WHERE registry.space_ref=selected_space AND registry.state='active'
       AND (p_evaluation_target IS NOT NULL OR version.state='active')
       AND version.accepted_attempt_ref IS NOT NULL
       AND (p_evaluation_target IS NOT NULL OR registry.active_knowledge_version_ref=p_knowledge_version_ref)
       AND registry.pending_access_revision IS NULL AND registry.pending_access_change_digest IS NULL
       AND registry.pending_access_operation_ref IS NULL;
    -- 这是有界元数据预筛，返回记录仍须由 D1 对原规范 ACL 全对象重算后逐项授权。
    -- 被拒别名和冻结文档范围外的材料在 LIMIT 之前排除；第 21 条只证明有资格的材料超过上限。
    RETURN QUERY
    SELECT alias.record_kind,alias.record_ref,alias.record
      FROM kb_catalog.query_evidence_metadata_v1 AS alias
      JOIN kb_catalog.query_evidence_metadata_v1 AS source_version
        ON source_version.space_ref=alias.space_ref AND source_version.record_kind='source_version'
       AND source_version.record_ref=alias.record->>'source_version_ref'
      JOIN kb_catalog.query_evidence_metadata_v1 AS binding
        ON binding.space_ref=alias.space_ref AND binding.record_kind='material_acl_binding'
       AND binding.record_ref=alias.record->>'material_ref'
      JOIN kb_control.acl_policy AS policy
        ON policy.space_ref=alias.space_ref
       AND policy.acl_policy_ref=(binding.record->>'acl_policy_ref')::uuid
       AND policy.policy_version=(binding.record->>'acl_policy_version')::bigint
     WHERE alias.space_ref=selected_space AND alias.record_kind='identifier_alias'
       AND alias.record->>'identifier_type'=(CASE WHEN p_identifier ~ '^[A-Z]{2}-[0-9]{4}-[A-Z]$'
            THEN 'project_code' ELSE 'document_code' END)
       AND alias.record->>'normalized_value'=p_identifier
       AND (pg_catalog.cardinality(p_material_refs)=0
            OR (alias.record->>'material_ref')::uuid=ANY(p_material_refs))
       AND (pg_catalog.cardinality(p_source_refs)=0
            OR (source_version.record->>'source_ref')::uuid=ANY(p_source_refs))
       AND source_version.record->>'access_state'='readable'
       AND (source_version.record->>'rights_effective_at')::timestamptz<=pg_catalog.transaction_timestamp()
       AND (source_version.record->'rights_expires_at'='null'::jsonb
            OR pg_catalog.transaction_timestamp()<(source_version.record->>'rights_expires_at')::timestamptz)
       AND EXISTS(SELECT 1 FROM kb_catalog.query_evidence_metadata_v1 AS evidence
            WHERE evidence.space_ref=selected_space AND evidence.record_kind='evidence_unit'
              AND evidence.record->>'knowledge_version_ref'=p_knowledge_version_ref::text
              AND evidence.record->>'attempt_ref'=selected_attempt::text
              AND evidence.record->>'material_ref'=alias.record->>'material_ref')
       AND kb_control.actor_policy_allows_v1(selected_space,policy.acl_policy_ref,policy.policy_version,
           pg_catalog.jsonb_build_object('identity_source',p_identity_source,'user_account_ref',p_user_account_ref,
               'organization_context_ref',p_organization_context_ref,'department_refs',p_department_refs,
               'position_refs',p_position_refs,'effective_scope_refs',p_scope_refs))
     ORDER BY alias.record_ref COLLATE pg_catalog."C" LIMIT 21;
END;
$_$;


ALTER FUNCTION kb_control.read_query_identifier_candidates_core_v1(p_knowledge_version_ref uuid, p_identifier text, p_identity_source text, p_user_account_ref text, p_organization_context_ref text, p_department_refs text[], p_position_refs text[], p_scope_refs text[], p_evaluation_target jsonb, p_source_refs uuid[], p_material_refs uuid[]) OWNER TO kb_control_owner;

--
-- Name: read_query_identifier_candidates_v1(uuid, text, text, text[], text[], text[]); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.read_query_identifier_candidates_v1(p_knowledge_version_ref uuid, p_identifier text, p_identity_source text, p_user_account_ref text, p_organization_context_ref text, p_department_refs text[], p_position_refs text[], p_scope_refs text[], p_source_refs uuid[], p_material_refs uuid[] DEFAULT ARRAY[]::uuid[]) RETURNS TABLE(record_kind text, record_ref text, record jsonb)
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO ''
    SET "TimeZone" TO 'UTC'
    AS $$ SELECT * FROM kb_control.read_query_identifier_candidates_core_v1(p_knowledge_version_ref,p_identifier,p_identity_source,p_user_account_ref,p_organization_context_ref,p_department_refs,p_position_refs,p_scope_refs,NULL::jsonb,p_source_refs,p_material_refs) $$;


ALTER FUNCTION kb_control.read_query_identifier_candidates_v1(p_knowledge_version_ref uuid, p_identifier text, p_identity_source text, p_user_account_ref text, p_organization_context_ref text, p_department_refs text[], p_position_refs text[], p_scope_refs text[], p_source_refs uuid[], p_material_refs uuid[]) OWNER TO kb_control_owner;

--
-- Name: read_query_reauthorization_core_v1(uuid, jsonb, uuid, text, bigint, jsonb, uuid[], uuid[], jsonb); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.read_query_reauthorization_core_v1(p_space_ref uuid, p_scope jsonb, p_knowledge_version_ref uuid, p_purpose text, p_original_access_revision bigint, p_materials jsonb, p_evidence_refs uuid[], p_alias_refs uuid[], p_evaluation_target jsonb) RETURNS TABLE(record_kind text, record_ref text, record jsonb)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    SET "TimeZone" TO 'UTC'
    AS $$
DECLARE
    registry kb_control.space_registry%ROWTYPE;
    target_version kb_control.knowledge_version%ROWTYPE;
    current_version kb_control.knowledge_version%ROWTYPE;
    observed_at timestamptz := pg_catalog.transaction_timestamp();
    revocation jsonb;
    context_record jsonb;
    selected_material_refs uuid[];
    authorization_expiry timestamptz;
    application_pending boolean;
    verify_after bigint;
BEGIN
    IF p_evaluation_target IS NOT NULL THEN
        PERFORM kb_control.require_evaluation_target_v1(p_evaluation_target);
        IF p_knowledge_version_ref::text IS DISTINCT FROM p_evaluation_target->>'knowledge_version_ref' THEN
            RAISE EXCEPTION USING MESSAGE='evaluation_target_version_mismatch';
        END IF;
    END IF;
    IF SESSION_USER <> 'kb_query_reader'
       OR pg_catalog.current_setting('transaction_read_only') <> 'on'
       OR pg_catalog.current_setting('transaction_isolation') <> 'repeatable read'
       OR pg_catalog.current_setting('kb_control.space_ref', true) IS DISTINCT FROM p_space_ref::text
       OR p_purpose NOT IN ('finalization', 'history', 'commit_recovery') OR p_purpose IS NULL
       OR p_original_access_revision IS NULL OR p_original_access_revision < 1
       OR pg_catalog.jsonb_typeof(p_scope) IS DISTINCT FROM 'object'
       OR ARRAY(SELECT key FROM pg_catalog.jsonb_object_keys(p_scope) AS field(key) ORDER BY key)
          IS DISTINCT FROM ARRAY['audience_kind','organization_context_ref','schema_version','use_context']::text[]
       OR p_scope ->> 'schema_version' IS DISTINCT FROM '1'
       OR pg_catalog.jsonb_typeof(p_scope -> 'use_context') IS DISTINCT FROM 'string'
       OR p_scope ->> 'use_context' !~ '^[a-z][a-z0-9_]{0,63}$'
       OR pg_catalog.jsonb_typeof(p_materials) IS DISTINCT FROM 'array'
       OR pg_catalog.jsonb_array_length(p_materials) NOT BETWEEN 1 AND 20
       OR p_evidence_refs IS NULL OR p_alias_refs IS NULL
       OR pg_catalog.cardinality(p_evidence_refs) > 20 OR pg_catalog.cardinality(p_alias_refs) > 20
       OR (pg_catalog.cardinality(p_evidence_refs) > 0) = (pg_catalog.cardinality(p_alias_refs) > 0)
       OR pg_catalog.array_position(p_evidence_refs, NULL) IS NOT NULL
       OR pg_catalog.array_position(p_alias_refs, NULL) IS NOT NULL
       OR EXISTS (
           SELECT 1 FROM pg_catalog.jsonb_array_elements(p_materials) AS material(value)
            WHERE pg_catalog.jsonb_typeof(material.value) IS DISTINCT FROM 'object'
               OR ARRAY(SELECT key FROM pg_catalog.jsonb_object_keys(material.value) AS field(key) ORDER BY key)
                  IS DISTINCT FROM ARRAY['material_ref','source_ref','source_version_ref']::text[]
               OR material.value ->> 'material_ref' IS NULL
               OR (p_purpose IN ('history', 'commit_recovery') AND (material.value ->> 'source_ref' IS NULL
                                            OR material.value ->> 'source_version_ref' IS NULL))
               OR (p_purpose = 'finalization' AND (material.value -> 'source_ref' IS DISTINCT FROM 'null'::jsonb
                                                  OR material.value -> 'source_version_ref' IS DISTINCT FROM 'null'::jsonb))
       ) THEN
        RAISE EXCEPTION USING MESSAGE = 'knowledge_reauthorization_forbidden';
    END IF;
    SELECT pg_catalog.array_agg((material.value ->> 'material_ref')::uuid ORDER BY material.value ->> 'material_ref')
      INTO selected_material_refs FROM pg_catalog.jsonb_array_elements(p_materials) AS material(value);
    IF pg_catalog.cardinality(selected_material_refs) IS DISTINCT FROM (
        SELECT count(DISTINCT reference) FROM pg_catalog.unnest(selected_material_refs) AS item(reference)
    ) OR pg_catalog.cardinality(p_evidence_refs) IS DISTINCT FROM (
        SELECT count(DISTINCT reference) FROM pg_catalog.unnest(p_evidence_refs) AS item(reference)
    ) OR pg_catalog.cardinality(p_alias_refs) IS DISTINCT FROM (
        SELECT count(DISTINCT reference) FROM pg_catalog.unnest(p_alias_refs) AS item(reference)
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'knowledge_reauthorization_duplicate_material';
    END IF;
    SELECT candidate.* INTO registry FROM kb_control.space_registry AS candidate
     WHERE candidate.space_ref = p_space_ref;
    context_record := pg_catalog.jsonb_build_object(
        'space_ref', p_space_ref, 'knowledge_version_ref', p_knowledge_version_ref,
        'access_revision', registry.access_revision, 'observed_at', observed_at,
        'status', 'unavailable', 'accepted_attempt_ref', NULL,
        'active_knowledge_version_ref', registry.active_knowledge_version_ref,
        'authorization_expiry', NULL
    );
    IF registry.space_ref IS NULL OR registry.audience_kind IS DISTINCT FROM p_scope ->> 'audience_kind'
       OR registry.organization_context_ref IS DISTINCT FROM p_scope ->> 'organization_context_ref'
       OR registry.use_context IS DISTINCT FROM p_scope ->> 'use_context'
       OR p_original_access_revision > registry.access_revision THEN
        RETURN QUERY SELECT 'reauthorization_context'::text, p_space_ref::text,
            context_record || pg_catalog.jsonb_build_object('status', 'integrity_error');
        RETURN;
    END IF;
    IF registry.pending_access_revision IS NOT NULL OR registry.pending_access_change_digest IS NOT NULL
       OR registry.pending_access_operation_ref IS NOT NULL THEN
        RETURN QUERY SELECT 'reauthorization_context'::text, p_space_ref::text, context_record;
        RETURN;
    END IF;
    application_pending := kb_control.application_deletion_pending_v1(p_space_ref);
    verify_after := p_original_access_revision;
    IF application_pending AND p_purpose='history' AND p_evaluation_target IS NULL THEN
        -- 仍在清理的变更可能早于答案。其原操作也须落在本次核验的连续变更记录内。
        SELECT LEAST(verify_after,min(change.access_revision)-1) INTO verify_after
          FROM kb_control.deletion_obligation AS own
          JOIN kb_control.access_change AS change
            ON (change.space_ref,change.operation_ref)=(own.space_ref,own.created_operation_ref)
         WHERE own.space_ref=p_space_ref AND own.target_kind IN ('cache','grounded_answer')
           AND own.trigger_object_kind<>'build_attempt' AND own.state<>'succeeded';
    END IF;
    -- 变更记录必须连续且与规范字节一致，损坏或缺失时不能判断两个来源无关。
    BEGIN
        IF (SELECT pg_catalog.count(*) FROM kb_control.access_change AS change
            WHERE change.space_ref=p_space_ref AND change.access_revision>verify_after
              AND change.access_revision<=registry.access_revision)
           IS DISTINCT FROM registry.access_revision-verify_after
           OR EXISTS (
            SELECT 1 FROM kb_control.access_change AS change
            CROSS JOIN LATERAL (
                SELECT pg_catalog.convert_from(change.change_canonical_bytes,'UTF8')::jsonb AS doc
            ) AS wire
            WHERE change.space_ref=p_space_ref AND change.access_revision>verify_after
              AND change.access_revision<=registry.access_revision
              AND (change.changed_at>observed_at OR change.adopted_at>observed_at
                OR pg_catalog.sha256(change.change_canonical_bytes) IS DISTINCT FROM change.change_digest
                OR kb_control.canonical_access_change_record_v1(wire.doc) IS DISTINCT FROM change.change_canonical_bytes
                OR wire.doc->>'space_ref' IS DISTINCT FROM change.space_ref::text
                OR wire.doc->>'operation_ref' IS DISTINCT FROM change.operation_ref::text
                OR wire.doc->>'change_ref' IS DISTINCT FROM change.change_ref::text
                OR (wire.doc->>'access_revision')::bigint IS DISTINCT FROM change.access_revision
                OR wire.doc->>'change_type' IS DISTINCT FROM change.change_type
                OR wire.doc->>'object_kind' IS DISTINCT FROM change.object_kind
                OR wire.doc->>'object_ref' IS DISTINCT FROM change.object_ref
                OR wire.doc->'details' IS DISTINCT FROM change.details
                OR (wire.doc->>'changed_at')::timestamptz IS DISTINCT FROM change.changed_at)
        ) THEN
            RETURN QUERY SELECT 'reauthorization_context'::text,p_space_ref::text,context_record;
            RETURN;
        END IF;
    EXCEPTION WHEN data_exception OR raise_exception THEN
        RETURN QUERY SELECT 'reauthorization_context'::text,p_space_ref::text,context_record;
        RETURN;
    END;
    -- T0 只阻断原绑定之后的相关收紧；旧义务继续清理旧回答，不能永久污染之后的新授权读取。
    -- 生效发布决定阻断，不等待这条回答自己的删除义务完成。
    WITH targets AS MATERIALIZED (
        SELECT (material.value ->> 'material_ref')::uuid AS material_ref,
               COALESCE(material.value ->> 'source_version_ref', current_material.source_version_ref::text)
                   AS source_version_ref,
               COALESCE(material.value ->> 'source_ref', current_source.source_ref::text) AS source_ref,
               (current_source.source_ref::text=material.value->>'source_ref'
                 AND current_material.source_version_ref::text=material.value->>'source_version_ref') AS catalog_matches
          FROM pg_catalog.jsonb_array_elements(p_materials) AS material(value)
          LEFT JOIN kb_catalog.material AS current_material
            ON current_material.space_ref=p_space_ref
           AND current_material.material_ref=(material.value ->> 'material_ref')::uuid
          LEFT JOIN kb_catalog.source_version AS current_source
            ON current_source.space_ref=p_space_ref
           AND current_source.source_version_ref=current_material.source_version_ref
    ), effects AS MATERIALIZED (
      SELECT change.operation_ref, change.change_ref, change.change_type, change.changed_at, change.access_revision,
             change.object_ref, obligation.obligation_ref, obligation.trigger_object_kind, obligation.trigger_object_ref,
             -- 只有已提交且可定位的变更能证明与答案无关。其余情况保留未知状态。
             CASE
               WHEN change.change_type IN ('space_closing','space_closed') AND operation.command_type='space.close.v1'
                AND change.object_kind='space' AND change.object_ref=p_space_ref::text
                AND obligation.trigger_object_kind='space' AND obligation.trigger_object_ref=change.object_ref THEN true
               WHEN change.change_type='source_revoked' AND operation.command_type='source.revoke.v1'
                AND change.object_kind='source' AND change.object_ref=change.details->>'source_ref'
                AND obligation.trigger_object_kind='source_lineage' AND obligation.trigger_object_ref=change.object_ref
                 THEN EXISTS (SELECT 1 FROM targets WHERE targets.source_ref=change.object_ref)
               WHEN change.change_type='source_rights_expired' AND operation.command_type='source.rights_expire.internal.v1'
                AND change.object_kind='source' AND change.object_ref=change.details->>'source_ref'
                AND obligation.trigger_object_kind='source_version' AND obligation.trigger_object_ref=change.details->>'source_version_ref'
                 THEN EXISTS (SELECT 1 FROM targets WHERE targets.source_version_ref=obligation.trigger_object_ref)
               WHEN change.change_type='material_policy_assigned' AND operation.command_type='material_access.assign.v1'
                AND change.object_kind='material' AND change.object_ref=change.details->>'material_ref'
                AND obligation.trigger_object_kind='operation' AND obligation.trigger_object_ref=change.operation_ref::text
                 THEN EXISTS (SELECT 1 FROM targets WHERE targets.material_ref::text=change.object_ref)
               WHEN change.change_type='source_policy_assigned' AND operation.command_type='source_access.assign.v1'
                AND change.object_kind='source' AND change.object_ref=change.details->>'source_ref'
                AND obligation.trigger_object_kind='operation' AND obligation.trigger_object_ref=change.operation_ref::text
                 THEN EXISTS (SELECT 1 FROM targets WHERE targets.source_ref=change.object_ref)
             END AS affects
      FROM kb_control.access_change AS change
      JOIN kb_control.operation AS operation
        ON (operation.space_ref, operation.operation_ref) = (change.space_ref, change.operation_ref)
      JOIN kb_control.deletion_obligation AS obligation
        ON (obligation.space_ref, obligation.created_operation_ref) = (change.space_ref, change.operation_ref)
       AND obligation.target_kind = 'grounded_answer'
       AND obligation.target_ref = obligation.trigger_object_ref
     WHERE change.space_ref = p_space_ref
       AND change.access_revision > verify_after
       AND change.access_revision <= registry.access_revision
       AND change.changed_at <= observed_at
       AND pg_catalog.sha256(change.change_canonical_bytes) = change.change_digest
       AND (NOT EXISTS (SELECT 1 FROM kb_control.backup_set)
            OR kb_control.access_change_has_remote_copy_v1(change.space_ref, change.access_revision))
    )
    SELECT (SELECT pg_catalog.jsonb_build_object(
                'reason', CASE change_type WHEN 'source_rights_expired' THEN 'rights_expired'
                           WHEN 'space_closing' THEN 'space_disabled' WHEN 'space_closed' THEN 'space_disabled'
                           ELSE 'permanent_revocation' END,
                'revocation_operation_ref',operation_ref,'deletion_obligation_ref',obligation_ref,'effective_at',changed_at,
                'trigger_kind', CASE change_type WHEN 'material_policy_assigned' THEN 'material'
                                    WHEN 'source_policy_assigned' THEN 'source_lineage' ELSE trigger_object_kind END,
                'trigger_ref', CASE WHEN change_type IN ('material_policy_assigned','source_policy_assigned')
                                    THEN object_ref ELSE trigger_object_ref END)
              FROM effects WHERE affects AND access_revision>p_original_access_revision
             ORDER BY changed_at, change_ref, obligation_ref LIMIT 1),
           application_pending AND (p_purpose<>'history' OR p_evaluation_target IS NOT NULL
             OR EXISTS (SELECT 1 FROM targets WHERE catalog_matches IS NOT TRUE)
             OR EXISTS (SELECT 1 FROM kb_control.deletion_obligation AS own
                         WHERE own.space_ref=p_space_ref AND own.target_kind IN ('cache','grounded_answer')
                           AND own.trigger_object_kind<>'build_attempt' AND own.state<>'succeeded'
                           AND NOT EXISTS (SELECT 1 FROM effects
                                            WHERE affects IS FALSE AND operation_ref=own.created_operation_ref
                                              AND trigger_object_kind=own.trigger_object_kind
                                              AND trigger_object_ref=own.trigger_object_ref AND own.target_ref=trigger_object_ref)))
      INTO revocation,application_pending;
    IF revocation IS NOT NULL THEN
        RETURN QUERY SELECT 'reauthorization_context'::text, p_space_ref::text,
            context_record || pg_catalog.jsonb_build_object('status', 'permanently_unavailable');
        RETURN QUERY SELECT 'permanent_revocation'::text, revocation ->> 'deletion_obligation_ref', revocation;
        RETURN;
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.jsonb_array_elements(p_materials) AS target(value)
        LEFT JOIN kb_catalog.material AS material
          ON material.space_ref=p_space_ref AND material.material_ref=(target.value ->> 'material_ref')::uuid
        LEFT JOIN kb_catalog.source_version AS version
          ON version.space_ref=p_space_ref AND version.source_version_ref=material.source_version_ref
        JOIN kb_catalog.query_evidence_metadata_v1 AS source
          ON source.space_ref=p_space_ref AND source.record_kind='source'
         AND source.record_ref=COALESCE(target.value ->> 'source_ref', version.source_ref::text)
        WHERE source.record ->> 'access_state' = 'recycled'
    ) THEN
        RETURN QUERY SELECT 'reauthorization_context'::text, p_space_ref::text,
            context_record || pg_catalog.jsonb_build_object('status', 'temporarily_denied');
        RETURN;
    END IF;
    IF application_pending THEN
        RETURN QUERY SELECT 'reauthorization_context'::text,p_space_ref::text,context_record;
        RETURN;
    END IF;
    SELECT version.* INTO target_version FROM kb_control.knowledge_version AS version
     JOIN kb_control.build_attempt AS attempt
       ON (attempt.space_ref, attempt.knowledge_version_ref, attempt.attempt_ref)
        = (version.space_ref, version.knowledge_version_ref, version.accepted_attempt_ref)
      AND attempt.state = 'succeeded' AND attempt.retrieval_manifest_ref IS NOT NULL
     WHERE version.space_ref = p_space_ref AND version.knowledge_version_ref = p_knowledge_version_ref
       AND ((p_evaluation_target IS NULL AND version.state IN ('active','inactive'))
            OR p_evaluation_target IS NOT NULL);
    SELECT version.* INTO current_version FROM kb_control.knowledge_version AS version
     JOIN kb_control.build_attempt AS attempt
       ON (attempt.space_ref, attempt.knowledge_version_ref, attempt.attempt_ref)
        = (version.space_ref, version.knowledge_version_ref, version.accepted_attempt_ref)
      AND attempt.state = 'succeeded' AND attempt.retrieval_manifest_ref IS NOT NULL
     WHERE version.space_ref = p_space_ref
       AND version.knowledge_version_ref = CASE WHEN p_evaluation_target IS NULL THEN registry.active_knowledge_version_ref ELSE p_knowledge_version_ref END
       AND (p_evaluation_target IS NOT NULL OR version.state='active');
    -- 历史回答按原知识版本和本次材料授权；当前版本的无关资料到期不能隐藏该回答。
    -- 状态与期限按材料键关联；完整材料 JSON 仅在末尾授权证据投影时构造。
    SELECT pg_catalog.min(version.rights_expires_at) INTO authorization_expiry
      FROM kb_catalog.material AS material
      JOIN kb_catalog.source_version AS version
        ON (version.space_ref,version.source_version_ref)=(material.space_ref,material.source_version_ref)
     WHERE material.space_ref=p_space_ref AND material.material_ref=ANY(selected_material_refs);
    IF registry.state <> 'active' OR target_version.knowledge_version_ref IS NULL
       OR authorization_expiry<=observed_at
       OR (p_purpose='finalization' AND target_version.knowledge_version_ref IS DISTINCT FROM current_version.knowledge_version_ref)
       OR EXISTS (SELECT 1 FROM kb_control.deletion_obligation AS obligation
                   WHERE obligation.space_ref = p_space_ref
                     AND obligation.trigger_object_kind = 'knowledge_version'
                     AND obligation.trigger_object_ref = p_knowledge_version_ref::text) THEN
        RETURN QUERY SELECT 'reauthorization_context'::text, p_space_ref::text, context_record;
        RETURN;
    END IF;
    RETURN QUERY SELECT 'reauthorization_context'::text, p_space_ref::text,
        context_record || pg_catalog.jsonb_build_object('status','available',
            'accepted_attempt_ref',target_version.accepted_attempt_ref,'authorization_expiry',authorization_expiry);
    RETURN QUERY
    WITH materials AS MATERIALIZED (
        SELECT metadata.* FROM kb_catalog.query_evidence_metadata_v1 AS metadata
         WHERE metadata.record_kind = 'material' AND metadata.record_ref = ANY(selected_material_refs::text[])
    ), source_versions AS MATERIALIZED (
        SELECT metadata.* FROM kb_catalog.query_evidence_metadata_v1 AS metadata
         WHERE metadata.record_kind = 'source_version'
           AND metadata.record_ref IN (SELECT material.record ->> 'source_version_ref' FROM materials AS material)
    ), bindings AS MATERIALIZED (
        SELECT metadata.* FROM kb_catalog.query_evidence_metadata_v1 AS metadata
         WHERE metadata.record_kind = 'material_acl_binding' AND metadata.record_ref = ANY(selected_material_refs::text[])
    ), adopted AS MATERIALIZED (
        SELECT member.value FROM kb_catalog.freshness_snapshot AS snapshot
          CROSS JOIN LATERAL pg_catalog.jsonb_array_elements(snapshot.source_items) AS member(value)
         WHERE snapshot.space_ref=p_space_ref AND snapshot.knowledge_version_ref=p_knowledge_version_ref
    ), required AS (
        SELECT material.record_kind, material.record_ref, material.record FROM materials AS material
        UNION ALL SELECT binding.record_kind, binding.record_ref, binding.record FROM bindings AS binding
        UNION ALL SELECT version.record_kind, version.record_ref,
            version.record || pg_catalog.jsonb_build_object('currentness',adopted.value->>'currentness',
                'next_transition_at',NULL)
          FROM source_versions AS version JOIN adopted ON adopted.value->>'source_version_ref'=version.record_ref
        UNION ALL SELECT metadata.record_kind, metadata.record_ref, metadata.record
          FROM kb_catalog.query_evidence_metadata_v1 AS metadata
         WHERE metadata.record_kind='source'
           AND metadata.record_ref IN (SELECT version.record->>'source_ref' FROM source_versions AS version)
        UNION ALL SELECT metadata.record_kind,metadata.record_ref,metadata.record
          FROM kb_catalog.query_evidence_metadata_v1 AS metadata
         WHERE metadata.record_kind='canonical_document'
           AND metadata.record_ref IN (SELECT material.record->>'canonical_document_ref' FROM materials AS material)
        UNION ALL SELECT metadata.record_kind,metadata.record_ref,metadata.record
          FROM kb_catalog.query_file_evidence_v1 AS metadata
         WHERE (metadata.space_ref,metadata.knowledge_version_ref,metadata.attempt_ref)=
               (p_space_ref,p_knowledge_version_ref,target_version.accepted_attempt_ref)
           AND metadata.evidence_unit_ref=ANY(p_evidence_refs) AND metadata.material_ref=ANY(selected_material_refs)
        UNION ALL SELECT metadata.record_kind,metadata.record_ref,metadata.record
          FROM kb_catalog.query_evidence_metadata_v1 AS metadata
         WHERE metadata.record_kind='identifier_alias' AND metadata.record_ref=ANY(p_alias_refs::text[])
           AND (metadata.record->>'material_ref')::uuid=ANY(selected_material_refs)
           AND EXISTS (SELECT 1 FROM kb_catalog.published_file_evidence_v1 AS evidence
                        WHERE evidence.space_ref=p_space_ref AND evidence.knowledge_version_ref=p_knowledge_version_ref
                          AND evidence.attempt_ref=target_version.accepted_attempt_ref
                          AND evidence.material_ref=(metadata.record->>'material_ref')::uuid)
        UNION ALL SELECT policy.record_kind, policy.record_ref, policy.record
          FROM kb_control.query_space_access_v1 AS policy WHERE policy.record_kind = 'acl_policy'
           AND EXISTS(SELECT 1 FROM bindings AS binding
                       WHERE policy.record_ref = (binding.record ->> 'acl_policy_ref') || ':' || (binding.record ->> 'acl_policy_version'))
    )
    SELECT required.record_kind,required.record_ref,
           CASE WHEN pg_catalog.octet_length(required.record::text)<=1048576 THEN required.record ELSE NULL END
      FROM required ORDER BY required.record_kind COLLATE pg_catalog."C", required.record_ref COLLATE pg_catalog."C" LIMIT 257;
END;
$$;


ALTER FUNCTION kb_control.read_query_reauthorization_core_v1(p_space_ref uuid, p_scope jsonb, p_knowledge_version_ref uuid, p_purpose text, p_original_access_revision bigint, p_materials jsonb, p_evidence_refs uuid[], p_alias_refs uuid[], p_evaluation_target jsonb) OWNER TO kb_control_owner;

--
-- Name: read_query_reauthorization_v1(uuid, jsonb, uuid, text, bigint, jsonb, uuid[], uuid[]); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.read_query_reauthorization_v1(p_space_ref uuid, p_scope jsonb, p_knowledge_version_ref uuid, p_purpose text, p_original_access_revision bigint, p_materials jsonb, p_evidence_refs uuid[], p_alias_refs uuid[]) RETURNS TABLE(record_kind text, record_ref text, record jsonb)
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO ''
    SET "TimeZone" TO 'UTC'
    AS $$ SELECT * FROM kb_control.read_query_reauthorization_core_v1(p_space_ref,p_scope,p_knowledge_version_ref,p_purpose,p_original_access_revision,p_materials,p_evidence_refs,p_alias_refs,NULL::jsonb) $$;


ALTER FUNCTION kb_control.read_query_reauthorization_v1(p_space_ref uuid, p_scope jsonb, p_knowledge_version_ref uuid, p_purpose text, p_original_access_revision bigint, p_materials jsonb, p_evidence_refs uuid[], p_alias_refs uuid[]) OWNER TO kb_control_owner;

--
-- Name: record_postgres_deletion_retirement_v1(uuid, uuid, bigint, jsonb); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.record_postgres_deletion_retirement_v1(p_outbox_ref uuid, p_operation_ref uuid, p_attempt_count bigint, p_exact_payload jsonb) RETURNS text
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $_$
DECLARE
    task kb_control.outbox%ROWTYPE;
    obligation kb_control.deletion_obligation%ROWTYPE;
    path text;
    cutoff text;
BEGIN
    IF SESSION_USER <> 'kb_control_service'
       OR pg_catalog.current_setting('wal_recycle') <> 'off'
       OR pg_catalog.current_setting('wal_init_zero') <> 'on'
       OR NOT EXISTS (SELECT 1 FROM pg_catalog.pg_locks
           WHERE locktype='advisory' AND pid=pg_catalog.pg_backend_pid()
             AND classid=1230263115::oid AND objid=1112944691::oid AND objsubid=2
             AND mode='ExclusiveLock' AND granted) THEN
        RAISE EXCEPTION USING MESSAGE='postgres_retirement_identity_invalid';
    END IF;
    IF EXISTS (SELECT 1 FROM kb_control.backup_set AS backup WHERE backup.state='creating'
        AND NOT EXISTS (SELECT 1 FROM kb_control.outbox AS release_task
                        WHERE release_task.operation_ref=backup.created_operation_ref
                          AND release_task.task_type='kb-backup-once')) THEN
        RAISE EXCEPTION USING MESSAGE='postgres_deletion_backup_freeze_active';
    END IF;
    SELECT * INTO STRICT task FROM kb_control.outbox
     WHERE outbox_ref=p_outbox_ref AND operation_ref=p_operation_ref AND attempt_count=p_attempt_count
       AND task_type='kb-deletion-once' AND state='running' AND (payload-'reconciliation')=p_exact_payload
       AND payload->>'target_kind'='postgres_relation';
    SELECT * INTO STRICT obligation FROM kb_control.deletion_obligation
     WHERE outbox_ref=task.outbox_ref AND obligation_ref=(task.payload->>'obligation_ref')::uuid
       AND created_operation_ref=task.operation_ref AND space_ref IS NOT DISTINCT FROM task.space_ref
       AND target_kind='postgres_relation' AND target_ref=task.payload->>'target_ref' AND state='running'
     FOR UPDATE;
    IF pg_catalog.jsonb_typeof(task.payload#>'{server_preparation,old_relation_paths}') IS DISTINCT FROM 'array'
       OR pg_catalog.jsonb_array_length(task.payload#>'{server_preparation,old_relation_paths}')<1 THEN
        RAISE EXCEPTION USING MESSAGE='postgres_retirement_preparation_invalid';
    END IF;
    FOR path IN SELECT value FROM pg_catalog.jsonb_array_elements_text(task.payload#>'{server_preparation,old_relation_paths}') LOOP
        IF path !~ '^base/[0-9]+/[0-9]+(_fsm|_vm|_init)?(\.[0-9]+)?$'
           OR (pg_catalog.pg_stat_file(path,true)).size IS NOT NULL THEN
            RAISE EXCEPTION USING MESSAGE='postgres_retirement_relation_present';
        END IF;
    END LOOP;
    -- 晚于所有旧 heap/index/TOAST 消失，包含期间并发更新产生的整页 WAL 镜像。
    cutoff:=COALESCE(obligation.postgres_retirement_wal_file,
                    pg_catalog.pg_walfile_name(pg_catalog.pg_current_wal_insert_lsn()));
    IF obligation.postgres_retirement_wal_file IS NULL THEN
        UPDATE kb_control.deletion_obligation SET postgres_retirement_wal_file=cutoff
         WHERE obligation_ref=obligation.obligation_ref AND outbox_ref=task.outbox_ref
           AND postgres_retirement_wal_file IS NULL;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE='postgres_retirement_write_conflict';
        END IF;
    END IF;
    RETURN cutoff;
END;
$_$;


ALTER FUNCTION kb_control.record_postgres_deletion_retirement_v1(p_outbox_ref uuid, p_operation_ref uuid, p_attempt_count bigint, p_exact_payload jsonb) OWNER TO kb_control_owner;

--
-- Name: require_application_interruption_v1(kb_control.outbox, jsonb, bytea); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.require_application_interruption_v1(p_task kb_control.outbox, p_result jsonb, p_result_digest bytea) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    SET "TimeZone" TO 'UTC'
    AS $_$
DECLARE own kb_control.deletion_obligation%ROWTYPE; observed timestamptz; claimed timestamptz;
        native boolean; expected_fields text[];
BEGIN
    native:=pg_catalog.jsonb_exists(p_result,'backend_service_unit');
    IF native THEN
        expected_fields:=ARRAY['application_installation_digest','backend_invocation_id','backend_service_unit','backend_state',
            'elapsed_boottime_ns','gateway_invocation_id','gateway_service_unit','gateway_state',
            'host_boot_id','obligation_ref','observed_at','outbox_ref','producer_container_id',
            'producer_exit_code','reconcile_only','task_input_digest','terminated_incomplete',
            'termination_kind']::text[];
    ELSE
        expected_fields:=ARRAY['application_installation_digest','backend_container_id','backend_state','elapsed_boottime_ns',
            'gateway_container_id','gateway_state','host_boot_id','obligation_ref','observed_at','outbox_ref',
            'producer_container_id','producer_exit_code','reconcile_only','task_input_digest',
            'terminated_incomplete','termination_kind']::text[];
    END IF;
    IF SESSION_USER<>'kb_control_service' OR p_task.task_type<>'kb-deletion-once'
       OR NOT COALESCE(p_task.payload->>'target_kind' IN ('cache','grounded_answer'),false)
       OR pg_catalog.jsonb_typeof(p_result) IS DISTINCT FROM 'object'
       OR ARRAY(SELECT key FROM pg_catalog.jsonb_object_keys(p_result) AS item(key) ORDER BY key COLLATE "C")
          IS DISTINCT FROM expected_fields
       OR p_result->'terminated_incomplete' IS DISTINCT FROM 'true'::jsonb
       OR p_result->'reconcile_only' IS DISTINCT FROM 'true'::jsonb
       OR p_result->>'outbox_ref' IS DISTINCT FROM p_task.outbox_ref::text
       OR p_result->>'obligation_ref' IS DISTINCT FROM p_task.payload->>'obligation_ref'
       OR NOT COALESCE(p_result->>'backend_state' IN ('running','exited'),false)
       OR NOT COALESCE(p_result->>'gateway_state' IN ('running','exited'),false)
       OR p_result_digest IS DISTINCT FROM pg_catalog.sha256(kb_control.canonical_application_interruption_v1(p_result))
       OR EXISTS(SELECT 1 FROM pg_catalog.jsonb_each(p_result) AS item(key,value)
           WHERE key NOT IN ('reconcile_only','terminated_incomplete','producer_exit_code')
             AND pg_catalog.jsonb_typeof(value)<>'string')
       OR NOT COALESCE(p_result->>'task_input_digest' ~ '^sha256:[0-9a-f]{64}$',false)
       OR NOT COALESCE(p_result->>'application_installation_digest' ~ '^sha256:[0-9a-f]{64}$',false)
       OR NOT COALESCE(p_result->>'elapsed_boottime_ns' ~ '^(0|[1-9][0-9]{0,19})$',false)
       OR (p_result->>'elapsed_boottime_ns')::numeric>18446744073709551615
       OR NOT COALESCE(p_result->>'host_boot_id' ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$',false)
       OR NOT COALESCE(p_result->>'producer_container_id' ~ '^[0-9a-f]{64}$',false)
       OR (native AND (
           NOT COALESCE(p_result->>'backend_service_unit' ~ '^[A-Za-z0-9_.@-]+[.]service$',false)
           OR NOT COALESCE(p_result->>'gateway_service_unit' ~ '^[A-Za-z0-9_.@-]+[.]service$',false)
           OR p_result->>'backend_service_unit' IS NOT DISTINCT FROM p_result->>'gateway_service_unit'
           OR NOT COALESCE(p_result->>'backend_invocation_id' ~ '^[0-9a-f]{32}$',false)
           OR NOT COALESCE(p_result->>'gateway_invocation_id' ~ '^[0-9a-f]{32}$',false)
           OR p_result->>'backend_invocation_id'=pg_catalog.repeat('0',32)
           OR p_result->>'gateway_invocation_id'=pg_catalog.repeat('0',32)))
       OR (NOT native AND (
           EXISTS(SELECT 1 FROM pg_catalog.jsonb_each_text(p_result) AS item(key,value)
               WHERE key IN ('backend_container_id','gateway_container_id')
                 AND NOT COALESCE(value ~ '^[0-9a-f]{64}$',false))
           OR (SELECT pg_catalog.count(DISTINCT value) FROM pg_catalog.jsonb_each_text(p_result) AS item(key,value)
               WHERE key IN ('producer_container_id','backend_container_id','gateway_container_id'))<>3))
       OR NOT COALESCE(p_result->>'observed_at' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[.][0-9]{6}Z$',false)
       OR (p_result->'producer_exit_code'<>'null'::jsonb AND (
           pg_catalog.jsonb_typeof(p_result->'producer_exit_code')<>'number'
           OR NOT COALESCE(p_result->>'producer_exit_code' ~ '^(0|[1-9][0-9]{0,2})$',false)
           OR (p_result->>'producer_exit_code')::integer>255)) THEN
        RAISE EXCEPTION USING MESSAGE='application_interruption_proof_invalid';
    END IF;
    -- 同 registry 行锁核原访问变更或版本删除受理依据，不接受宿主自报治理事实。
    PERFORM kb_control.governed_deletion_context_v1(p_task);
    SELECT current.* INTO STRICT own FROM kb_control.deletion_obligation AS current
     WHERE current.outbox_ref=p_task.outbox_ref AND current.space_ref=p_task.space_ref
       AND current.created_operation_ref=p_task.operation_ref
       AND current.obligation_ref::text=p_result->>'obligation_ref' AND current.state='running';
    IF NOT kb_control.application_deletion_pending_v1(p_task.space_ref) THEN
        RAISE EXCEPTION USING MESSAGE='application_interruption_space_not_blocked';
    END IF;
    observed:=(p_result->>'observed_at')::timestamptz;
    claimed:=(p_task.payload#>>'{reconciliation,claimed_at}')::timestamptz;
    IF claimed IS NULL OR observed<claimed OR observed>pg_catalog.clock_timestamp() THEN
        RAISE EXCEPTION USING MESSAGE='application_interruption_time_invalid';
    END IF;
    IF p_result->>'termination_kind'='deadline_exhausted' THEN
        IF observed<claimed+interval '300 seconds'
           AND (p_result->>'elapsed_boottime_ns')::numeric<300000000000 THEN
            RAISE EXCEPTION USING MESSAGE='application_interruption_deadline_not_reached';
        END IF;
    ELSIF p_result->>'termination_kind'='producer_failed' THEN
        IF pg_catalog.jsonb_typeof(p_result->'producer_exit_code') IS DISTINCT FROM 'number'
           OR (p_result->>'producer_exit_code')::integer NOT BETWEEN 1 AND 255 THEN
            RAISE EXCEPTION USING MESSAGE='application_interruption_failure_unproven';
        END IF;
    ELSE
        RAISE EXCEPTION USING MESSAGE='application_interruption_kind_invalid';
    END IF;
END;
$_$;


ALTER FUNCTION kb_control.require_application_interruption_v1(p_task kb_control.outbox, p_result jsonb, p_result_digest bytea) OWNER TO kb_control_owner;

--
-- Name: require_evaluation_target_v1(jsonb); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.require_evaluation_target_v1(p_target jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    SET "TimeZone" TO 'UTC'
    AS $_$
DECLARE
    registry kb_control.space_registry%ROWTYPE;
    version kb_control.knowledge_version%ROWTYPE;
    attempt kb_control.build_attempt%ROWTYPE;
    operation kb_control.operation%ROWTYPE;
    revoke kb_control.outbox%ROWTYPE;
    manifest jsonb;
    freshness jsonb;
    encoded text;
BEGIN
    IF NOT ((SESSION_USER='kb_query_reader'
          AND pg_catalog.current_setting('transaction_read_only')='on'
          AND pg_catalog.current_setting('transaction_isolation')='repeatable read')
        OR (SESSION_USER='kb_control_service' AND pg_catalog.current_setting('transaction_read_only')='off'))
       OR pg_catalog.jsonb_typeof(p_target) IS DISTINCT FROM 'object'
       OR ARRAY(SELECT key FROM pg_catalog.jsonb_object_keys(p_target) AS item(key) ORDER BY key)
          IS DISTINCT FROM ARRAY['build_input_digest','built_access_revision','evaluation_target_identity_digest',
              'implementation_artifact_digest','implementation_lock_digest','knowledge_version_ref',
              'retrieval_manifest_digest','schema_version','space_ref']::text[]
       OR p_target->>'schema_version' IS DISTINCT FROM 'kb.evaluation-target-binding/1'
       OR EXISTS (SELECT 1 FROM pg_catalog.jsonb_each(p_target) AS item(key,value)
                   WHERE pg_catalog.jsonb_typeof(value)<>'string')
       OR NOT COALESCE(p_target->>'space_ref' ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$',false)
       OR NOT COALESCE(p_target->>'knowledge_version_ref' ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$',false)
       OR NOT COALESCE(p_target->>'built_access_revision' ~ '^[1-9][0-9]{0,19}$',false)
       OR EXISTS (SELECT 1 FROM pg_catalog.jsonb_each_text(p_target) AS item(key,value)
                   WHERE key LIKE '%digest' AND value !~ '^sha256:[0-9a-f]{64}$')
       OR pg_catalog.current_setting('kb_control.space_ref',true) IS DISTINCT FROM p_target->>'space_ref' THEN
        RAISE EXCEPTION USING MESSAGE='evaluation_target_forbidden';
    END IF;
    IF (p_target->>'built_access_revision')::numeric>18446744073709551615 THEN
        RAISE EXCEPTION USING MESSAGE='evaluation_target_revision_invalid';
    END IF;
    -- 本闭集所有值都是已核 ASCII 字符串；jsonb 字符串转义与 RFC8785 相同。
    SELECT '{'||pg_catalog.string_agg(pg_catalog.to_jsonb(key)::text||':'||value::text,','
        ORDER BY pg_catalog.convert_to(key,'UTF8'))||'}' INTO encoded
      FROM pg_catalog.jsonb_each(p_target-'evaluation_target_identity_digest') AS item(key,value);
    IF p_target->>'evaluation_target_identity_digest' IS DISTINCT FROM
       'sha256:'||pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(encoded,'UTF8')),'hex') THEN
        RAISE EXCEPTION USING MESSAGE='evaluation_target_digest_invalid';
    END IF;
    SELECT row.* INTO STRICT registry FROM kb_control.space_registry AS row
     WHERE row.space_ref=(p_target->>'space_ref')::uuid AND row.state='active'
       AND row.pending_access_revision IS NULL AND row.pending_access_change_digest IS NULL
       AND row.pending_access_operation_ref IS NULL
       AND row.access_revision>=(p_target->>'built_access_revision')::bigint;
    -- 开发评测只观察构建已完成的就绪、已启用或已停用版本，不改变正式发布状态。
    SELECT row.* INTO STRICT version FROM kb_control.knowledge_version AS row
     WHERE row.space_ref=registry.space_ref AND row.knowledge_version_ref=(p_target->>'knowledge_version_ref')::uuid
       AND row.state IN ('ready','active','inactive')
       AND row.built_access_revision::text=p_target->>'built_access_revision'
       AND row.accepted_attempt_ref IS NOT NULL
       AND 'sha256:'||pg_catalog.encode(row.build_input_digest,'hex')=p_target->>'build_input_digest';
    SELECT row.* INTO STRICT attempt FROM kb_control.build_attempt AS row
     WHERE (row.space_ref,row.knowledge_version_ref,row.attempt_ref)=
           (version.space_ref,version.knowledge_version_ref,version.accepted_attempt_ref)
       AND row.state='succeeded' AND row.finished_at IS NOT NULL AND row.failure_code IS NULL
       AND row.collection_ref=version.collection_ref AND row.retrieval_manifest_ref IS NOT NULL
       AND row.created_operation_ref=version.created_operation_ref;
    SELECT row.* INTO STRICT operation FROM kb_control.operation AS row
     WHERE row.operation_ref=version.created_operation_ref AND row.space_ref=version.space_ref
       AND row.command_type='knowledge_version.build.v1'
       AND row.state='succeeded'
       AND row.build_request_canonical_bytes IS NOT NULL
       AND pg_catalog.sha256(row.build_request_canonical_bytes)=row.request_digest;
    SELECT row.record INTO STRICT manifest FROM kb_catalog.query_retrieval_metadata_v1 AS row
     WHERE row.space_ref=version.space_ref AND row.record_kind='retrieval_manifest'
       AND row.record_ref=attempt.retrieval_manifest_ref::text
       AND row.record->>'knowledge_version_ref'=version.knowledge_version_ref::text
       AND row.record->>'attempt_ref'=attempt.attempt_ref::text
       AND row.record->>'collection_ref'=version.collection_ref
       AND 'sha256:'||(row.record->>'manifest_digest_hex')=p_target->>'retrieval_manifest_digest';
    SELECT row.record INTO STRICT freshness FROM kb_catalog.query_retrieval_metadata_v1 AS row
     WHERE row.space_ref=version.space_ref AND row.record_kind='freshness_snapshot'
       AND row.record->>'knowledge_version_ref'=version.knowledge_version_ref::text
       AND (row.record->>'access_revision')::bigint BETWEEN version.built_access_revision AND registry.access_revision
       AND (row.record->>'evaluated_at')::timestamptz<=pg_catalog.transaction_timestamp()
       AND (row.record->'valid_through'='null'::jsonb
            OR (row.record->>'valid_through')::timestamptz>pg_catalog.transaction_timestamp());
    SELECT row.* INTO STRICT revoke FROM kb_control.outbox AS row
     WHERE row.space_ref=version.space_ref AND row.operation_ref=operation.operation_ref
       AND row.task_type='kb-qdrant-control-once' AND row.state='succeeded'
       AND row.payload->>'action_code'='writer_credential_revoke'
       AND row.payload->>'attempt_ref'=attempt.attempt_ref::text
       AND row.payload->>'collection_ref'=attempt.collection_ref
       AND row.payload->>'writer_credential_ref'=attempt.writer_credential_ref::text
       AND row.payload->>'terminal_reason_code'='successful_index_finalization'
       AND row.payload#>>'{server_verified_result,writer_credential_ref}'=attempt.writer_credential_ref::text
       AND row.payload#>>'{server_verified_result,attempt_ref}'=attempt.attempt_ref::text
       AND row.payload#>>'{server_verified_result,collection_ref}'=attempt.collection_ref
       AND row.payload#>'{server_verified_result,requested_postcondition_matches}'='true'::jsonb
       AND row.payload#>'{server_verified_result,writer_credential_negative_probe_verified}'='true'::jsonb
       AND row.external_result_digest IS NOT NULL;
    IF attempt.collection_ref IS DISTINCT FROM 'kb_'||pg_catalog.replace(version.space_ref::text,'-','')||'_'||
           pg_catalog.replace(attempt.attempt_ref::text,'-','')
       OR EXISTS(SELECT 1 FROM kb_control.deletion_obligation AS own
                  WHERE own.space_ref=version.space_ref AND (
                      (own.trigger_object_kind='knowledge_version' AND own.trigger_object_ref=version.knowledge_version_ref::text)
                      OR (own.target_kind='qdrant_collection' AND own.target_ref=attempt.collection_ref)))
       OR EXISTS(SELECT 1 FROM kb_control.outbox AS pending
                  WHERE pending.space_ref=version.space_ref AND pending.task_type='kb-qdrant-control-once'
                    AND pending.payload->>'collection_ref'=attempt.collection_ref
                    AND pending.state IN ('pending','running','result_unknown')
                    AND pending.payload->>'action_code' IN ('writer_credential_issue','collection_delete','collection_create')) THEN
        RAISE EXCEPTION USING MESSAGE='evaluation_target_not_sealed';
    END IF;
    PERFORM kb_control.read_build_governance_v1(operation.operation_ref,pg_catalog.transaction_timestamp());
    RETURN pg_catalog.jsonb_build_object(
        'space_ref',version.space_ref,'knowledge_version_ref',version.knowledge_version_ref,
        'state_revision',version.state_revision,'access_revision',registry.access_revision,
        'accepted_attempt_ref',attempt.attempt_ref,'collection_ref',attempt.collection_ref,
        'retrieval_manifest_ref',attempt.retrieval_manifest_ref,'build_operation_ref',operation.operation_ref,
        'writer_revoke_outbox_ref',revoke.outbox_ref,
        'writer_revoke_result_digest','sha256:'||pg_catalog.encode(revoke.external_result_digest,'hex'),
        'index_finalization_record_digest','sha256:'||(manifest->>'index_finalization_record_digest_hex'),
        'freshness_snapshot_ref',freshness->>'freshness_snapshot_ref',
        'freshness_snapshot_digest','sha256:'||(freshness->>'snapshot_digest_hex'),
        'observed_at',pg_catalog.transaction_timestamp()
    );
END;
$_$;


ALTER FUNCTION kb_control.require_evaluation_target_v1(p_target jsonb) OWNER TO kb_control_owner;

--
-- Name: require_governed_deletion_writer_exclusion_v1(uuid); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.space_cleanup_claimed_v1(p_space uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT EXISTS (SELECT 1 FROM kb_control.deletion_obligation own JOIN kb_control.outbox task
      ON task.outbox_ref=own.outbox_ref
      WHERE own.space_ref=p_space AND task.state IN ('running','result_unknown')
        AND own.trigger_object_kind IN ('space','source_version','source_lineage','knowledge_version','operation'));
$$;
ALTER FUNCTION kb_control.space_cleanup_claimed_v1(uuid) OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.space_cleanup_claimed_v1(uuid) FROM PUBLIC;

CREATE FUNCTION kb_control.require_governed_deletion_writer_exclusion_v1(p_space_ref uuid) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
    PERFORM 1 FROM kb_control.space_registry WHERE space_ref=p_space_ref FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='governed_deletion_space_missing'; END IF;
    IF kb_control.space_cleanup_claimed_v1(p_space_ref) THEN
        RAISE EXCEPTION USING MESSAGE='governed_deletion_writer_excluded';
    END IF;
END;
$$;


ALTER FUNCTION kb_control.require_governed_deletion_writer_exclusion_v1(p_space_ref uuid) OWNER TO kb_control_owner;

--
-- Name: require_import_retry_identity_immutable_v1(); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.require_import_retry_identity_immutable_v1() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
    IF NEW.import_retry_previous_operation_ref IS DISTINCT FROM OLD.import_retry_previous_operation_ref THEN
        RAISE EXCEPTION USING MESSAGE='import_retry_previous_operation_immutable';
    END IF;
    RETURN NEW;
END;
$$;


ALTER FUNCTION kb_control.require_import_retry_identity_immutable_v1() OWNER TO kb_control_owner;

--
-- Name: resolve_knowledge_scope_v1(text, text, text); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.resolve_knowledge_scope_v1(requested_audience_kind text, requested_organization_context_ref text, requested_use_context text) RETURNS TABLE(space_ref uuid, state text, access_revision bigint, pending_access_revision bigint, pending_access_change_digest bytea, pending_access_operation_ref uuid, active_knowledge_version_ref uuid, observed_at timestamp with time zone)
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO ''
    AS $$
    SELECT registry.space_ref, registry.state, registry.access_revision,
           registry.pending_access_revision, registry.pending_access_change_digest,
           registry.pending_access_operation_ref, registry.active_knowledge_version_ref,
           pg_catalog.statement_timestamp()
      FROM kb_control.space_registry AS registry
     WHERE registry.audience_kind = requested_audience_kind
       AND registry.organization_context_ref IS NOT DISTINCT FROM requested_organization_context_ref
       AND registry.use_context = requested_use_context
$$;


ALTER FUNCTION kb_control.resolve_knowledge_scope_v1(requested_audience_kind text, requested_organization_context_ref text, requested_use_context text) OWNER TO kb_control_owner;

-- 消息选件按指定空间读取映射，不以目录状态或活动版本替代资料执行准入。
CREATE FUNCTION kb_control.resolve_message_knowledge_scope_v1(p_space_ref uuid, p_organization_context_ref text,
    p_effective_scope_refs text[] DEFAULT '{}'::text[])
RETURNS TABLE(audience_kind text, organization_context_ref text, use_context text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT registry.audience_kind, registry.organization_context_ref, registry.use_context
      FROM kb_control.space_registry AS registry
     WHERE registry.space_ref=p_space_ref
       AND p_organization_context_ref IS NOT NULL AND p_organization_context_ref<>''
       AND ('knowledge.platform.admin'=ANY(p_effective_scope_refs) OR (registry.audience_kind='organization_private'
             AND registry.organization_context_ref=p_organization_context_ref)
            OR (registry.audience_kind='platform_public' AND registry.organization_context_ref IS NULL))
$$;
ALTER FUNCTION kb_control.resolve_message_knowledge_scope_v1(uuid,text,text[]) OWNER TO kb_control_owner;

--
-- Name: route_governed_qdrant_deletions_v1(uuid, uuid); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.route_governed_qdrant_deletions_v1(p_space_ref uuid, p_operation_ref uuid) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE target record; attempt kb_control.build_attempt%ROWTYPE;
BEGIN
    PERFORM 1 FROM kb_control.space_registry WHERE space_ref=p_space_ref FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='governed_qdrant_space_missing'; END IF;
    FOR target IN
        SELECT own.obligation_ref,own.outbox_ref,own.target_ref
          FROM kb_control.deletion_obligation AS own
         WHERE own.space_ref=p_space_ref AND own.created_operation_ref=p_operation_ref
           AND own.trigger_object_kind IN ('space','source_lineage','source_version','knowledge_version')
           AND own.target_kind='qdrant_collection' AND own.state='pending'
         ORDER BY own.obligation_ref
    LOOP
        SELECT current.* INTO STRICT attempt FROM kb_control.build_attempt AS current
         WHERE current.space_ref=p_space_ref AND current.collection_ref=target.target_ref;
        UPDATE kb_control.outbox AS task SET task_type='kb-qdrant-control-once',
            payload=task.payload||pg_catalog.jsonb_build_object('action_code','collection_delete',
                'collection_ref',attempt.collection_ref,'knowledge_version_ref',attempt.knowledge_version_ref,
                'attempt_ref',attempt.attempt_ref)
         WHERE task.outbox_ref=target.outbox_ref AND task.operation_ref=p_operation_ref
           AND task.space_ref=p_space_ref AND task.task_type='kb-deletion-once' AND task.state='pending'
           AND task.payload->>'obligation_ref'=target.obligation_ref::text
           AND task.payload->>'target_kind'='qdrant_collection' AND task.payload->>'target_ref'=attempt.collection_ref;
        IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='governed_qdrant_task_route_conflict'; END IF;
        -- 旧 collection 进入治理即退出可查询状态；合法历史来源与采用元数据仍供重授权和重建。
        UPDATE kb_control.space_registry AS registry SET active_knowledge_version_ref=NULL
         WHERE registry.space_ref=p_space_ref AND registry.active_knowledge_version_ref=attempt.knowledge_version_ref;
        UPDATE kb_control.knowledge_version AS version SET state='inactive',state_revision=version.state_revision+1,
            deactivated_at=pg_catalog.clock_timestamp()
         WHERE version.space_ref=p_space_ref AND version.knowledge_version_ref=attempt.knowledge_version_ref
           AND version.collection_ref=attempt.collection_ref AND version.state IN ('ready','active');
    END LOOP;
END;
$$;


ALTER FUNCTION kb_control.route_governed_qdrant_deletions_v1(p_space_ref uuid, p_operation_ref uuid) OWNER TO kb_control_owner;

--
-- Name: set_query_space_v1(uuid); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.set_query_space_v1(space uuid) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
    IF space IS NULL
       OR pg_catalog.get_byte(pg_catalog.uuid_send(space), 6) >> 4 <> 7
       OR pg_catalog.get_byte(pg_catalog.uuid_send(space), 8) >> 6 <> 2 THEN
        RAISE EXCEPTION USING MESSAGE = 'knowledge_query_space_invalid';
    END IF;
    PERFORM pg_catalog.set_config('kb_control.space_ref', space::text, true);
END;
$$;


ALTER FUNCTION kb_control.set_query_space_v1(space uuid) OWNER TO kb_control_owner;



-- 全文分析目录及采用保护：正文读取、模型调用与 PostgreSQL 事务由各自 owner 执行。
CREATE FUNCTION kb_control.read_analysis_header_v1(
    p_space_ref uuid, p_scope jsonb, p_knowledge_version_ref uuid,
    p_source_refs uuid[]
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
SET "TimeZone" TO 'UTC' AS $$
DECLARE
    registry kb_control.space_registry%ROWTYPE;
    version kb_control.knowledge_version%ROWTYPE;
    attempt kb_control.build_attempt%ROWTYPE;
    build_operation kb_control.operation%ROWTYPE;
    manifest record;
    freshness record;
    degraded jsonb;
    manifest_document jsonb;
    freshness_document jsonb;
    universe_document jsonb;
    selected_versions jsonb;
    selected_count bigint;
    observed_at timestamptz := pg_catalog.transaction_timestamp();
BEGIN
    IF SESSION_USER <> 'kb_query_reader'
       OR pg_catalog.current_setting('transaction_read_only') <> 'on'
       OR pg_catalog.current_setting('transaction_isolation') <> 'repeatable read'
       OR p_space_ref IS NULL OR p_knowledge_version_ref IS NULL
       OR p_source_refs IS NULL OR pg_catalog.cardinality(p_source_refs) NOT BETWEEN 1 AND 50
       OR pg_catalog.array_position(p_source_refs,NULL) IS NOT NULL
       OR pg_catalog.cardinality(p_source_refs) <> (
           SELECT pg_catalog.count(DISTINCT ref) FROM pg_catalog.unnest(p_source_refs) AS refs(ref)
       ) THEN RAISE EXCEPTION USING MESSAGE='analysis_header_forbidden'; END IF;
    PERFORM pg_catalog.set_config('kb_control.space_ref',p_space_ref::text,true);
    SELECT row.* INTO STRICT registry FROM kb_control.space_registry AS row
     WHERE row.space_ref=p_space_ref;
    IF registry.audience_kind IS DISTINCT FROM p_scope->>'audience_kind'
       OR registry.organization_context_ref IS DISTINCT FROM p_scope->>'organization_context_ref'
       OR registry.use_context IS DISTINCT FROM p_scope->>'use_context' THEN
        RAISE EXCEPTION USING MESSAGE='analysis_header_forbidden'; END IF;
    IF registry.state<>'active' OR registry.pending_access_revision IS NOT NULL
       OR registry.pending_access_change_digest IS NOT NULL OR registry.pending_access_operation_ref IS NOT NULL THEN
        RAISE EXCEPTION USING MESSAGE='analysis_space_unavailable'; END IF;
    SELECT row.* INTO STRICT version FROM kb_control.knowledge_version AS row
     WHERE row.space_ref=p_space_ref AND row.knowledge_version_ref=p_knowledge_version_ref;
    IF version.state='deleted' OR EXISTS (
        SELECT 1 FROM kb_control.deletion_obligation AS own
        JOIN kb_control.operation AS operation ON
            (operation.space_ref,operation.operation_ref)=(own.space_ref,own.created_operation_ref)
        WHERE own.space_ref=p_space_ref AND own.trigger_object_kind='knowledge_version'
          AND own.trigger_object_ref=p_knowledge_version_ref::text
          AND operation.command_type='knowledge_version.delete.v1'
    ) THEN RAISE EXCEPTION USING MESSAGE='analysis_version_retired'; END IF;
    IF version.state NOT IN ('ready','active','inactive') OR version.accepted_attempt_ref IS NULL
       OR version.collection_ref IS NULL THEN
        RAISE EXCEPTION USING MESSAGE='analysis_catalog_identity_invalid'; END IF;
    SELECT row.* INTO STRICT attempt FROM kb_control.build_attempt AS row
     WHERE (row.space_ref,row.knowledge_version_ref,row.attempt_ref)=
           (p_space_ref,p_knowledge_version_ref,version.accepted_attempt_ref)
       AND row.state='succeeded' AND row.finished_at IS NOT NULL AND row.failure_code IS NULL
       AND row.collection_ref=version.collection_ref
       AND row.created_operation_ref=version.created_operation_ref;
    SELECT row.* INTO STRICT build_operation FROM kb_control.operation AS row
     WHERE row.operation_ref=version.created_operation_ref AND row.space_ref=p_space_ref
       AND row.command_type='knowledge_version.build.v1' AND row.state='succeeded'
       AND row.build_request_canonical_bytes IS NOT NULL
       AND pg_catalog.sha256(row.build_request_canonical_bytes)=row.request_digest;
    SELECT row.space_ref,row.retrieval_manifest_ref,row.attempt_ref,row.knowledge_version_ref,row.collection_ref,row.point_count,row.evidence_unit_count,row.point_evidence_inventory_digest,row.qdrant_record_inventory_digest,row.collection_schema_digest,row.index_finalization_record_digest,row.manifest_digest,row.non_retrievable_segments INTO STRICT manifest FROM kb_catalog.retrieval_manifest AS row
     WHERE (row.space_ref,row.retrieval_manifest_ref,row.knowledge_version_ref,row.attempt_ref)=
           (p_space_ref,attempt.retrieval_manifest_ref,p_knowledge_version_ref,attempt.attempt_ref)
       AND row.collection_ref=attempt.collection_ref;
    SELECT row.space_ref,row.freshness_snapshot_ref,row.access_revision,row.knowledge_version_ref,row.source_version_universe_digest,row.source_items,row.supersession_digest,row.freshness_policy_digest,row.snapshot_digest,row.evaluated_at,row.valid_through INTO STRICT freshness FROM kb_catalog.freshness_snapshot AS row
     WHERE row.space_ref=p_space_ref AND row.knowledge_version_ref=p_knowledge_version_ref
       AND row.access_revision BETWEEN version.built_access_revision AND registry.access_revision;
    degraded := pg_catalog.convert_from(manifest.non_retrievable_segments,'UTF8')::jsonb;
    IF kb_catalog.canonical_json_v1(degraded) IS DISTINCT FROM manifest.non_retrievable_segments
       OR pg_catalog.jsonb_typeof(degraded->'segments') IS DISTINCT FROM 'array'
       OR degraded->'schema_version' IS DISTINCT FROM '1'::jsonb
       OR ARRAY(SELECT key FROM pg_catalog.jsonb_object_keys(degraded) AS keys(key) ORDER BY key)
          IS DISTINCT FROM ARRAY['schema_version','segments']::text[] THEN
        RAISE EXCEPTION USING MESSAGE='analysis_degraded_manifest_invalid';
    END IF;
    manifest_document := pg_catalog.jsonb_build_object(
        'schema_version',1,'space_ref',p_space_ref,
        'retrieval_manifest_ref',manifest.retrieval_manifest_ref,'attempt_ref',manifest.attempt_ref,
        'knowledge_version_ref',manifest.knowledge_version_ref,'collection_ref',manifest.collection_ref,
        'point_count',manifest.point_count,'evidence_unit_count',manifest.evidence_unit_count,
        'point_evidence_inventory_digest','sha256:'||pg_catalog.encode(manifest.point_evidence_inventory_digest,'hex'),
        'qdrant_record_inventory_digest','sha256:'||pg_catalog.encode(manifest.qdrant_record_inventory_digest,'hex'),
        'collection_schema_digest','sha256:'||pg_catalog.encode(manifest.collection_schema_digest,'hex'),
        'index_finalization_record_digest','sha256:'||pg_catalog.encode(manifest.index_finalization_record_digest,'hex'),
        'non_retrievable_segments',degraded);
    IF pg_catalog.sha256(kb_catalog.canonical_json_v1(manifest_document)) IS DISTINCT FROM manifest.manifest_digest THEN
        RAISE EXCEPTION USING MESSAGE='analysis_manifest_digest_invalid'; END IF;
    SELECT pg_catalog.jsonb_build_object('schema_version',1,'space_ref',p_space_ref,
        'knowledge_version_ref',p_knowledge_version_ref,'source_versions',
        pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object('source_ref',member.value->'source_ref',
            'source_version_ref',member.value->'source_version_ref') ORDER BY member.ordinality))
      INTO universe_document
      FROM pg_catalog.jsonb_array_elements(freshness.source_items) WITH ORDINALITY AS member(value,ordinality);
    IF pg_catalog.sha256(kb_catalog.canonical_json_v1(universe_document)) IS DISTINCT FROM freshness.source_version_universe_digest
       OR freshness.evaluated_at>observed_at OR freshness.valid_through<=freshness.evaluated_at THEN
        RAISE EXCEPTION USING MESSAGE='analysis_source_universe_invalid'; END IF;
    freshness_document := pg_catalog.jsonb_build_object(
        'schema_version',1,'space_ref',p_space_ref,'freshness_snapshot_ref',freshness.freshness_snapshot_ref,
        'access_revision',freshness.access_revision,'knowledge_version_ref',p_knowledge_version_ref,
        'source_version_universe_digest','sha256:'||pg_catalog.encode(freshness.source_version_universe_digest,'hex'),
        'source_items',freshness.source_items,
        'supersession_digest','sha256:'||pg_catalog.encode(freshness.supersession_digest,'hex'),
        'freshness_policy_digest','sha256:'||pg_catalog.encode(freshness.freshness_policy_digest,'hex'),
        'evaluated_at',pg_catalog.to_char(freshness.evaluated_at,'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
        'valid_through',pg_catalog.to_char(freshness.valid_through,'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'));
    IF pg_catalog.sha256(kb_catalog.canonical_json_v1(freshness_document)) IS DISTINCT FROM freshness.snapshot_digest THEN
        RAISE EXCEPTION USING MESSAGE='analysis_freshness_digest_invalid'; END IF;
    SELECT pg_catalog.jsonb_agg(member.value ORDER BY member.ordinality),
           pg_catalog.count(DISTINCT member.value->>'source_ref')
      INTO selected_versions,selected_count
      FROM pg_catalog.jsonb_array_elements(freshness.source_items) WITH ORDINALITY AS member(value,ordinality)
     WHERE (member.value->>'source_ref')::uuid=ANY(p_source_refs);
    IF selected_count IS DISTINCT FROM pg_catalog.cardinality(p_source_refs) THEN
        RAISE EXCEPTION USING MESSAGE='analysis_selected_source_missing'; END IF;
    RETURN pg_catalog.jsonb_build_object(
        'observed_at',observed_at,'access_revision',registry.access_revision,
        'version',pg_catalog.to_jsonb(version)-'build_input_digest'||pg_catalog.jsonb_build_object(
            'build_input_digest_hex',pg_catalog.encode(version.build_input_digest,'hex')),
        'attempt_ref',attempt.attempt_ref,
        'manifest',manifest_document,'manifest_digest','sha256:'||pg_catalog.encode(manifest.manifest_digest,'hex'),
        'freshness',freshness_document,'freshness_digest','sha256:'||pg_catalog.encode(freshness.snapshot_digest,'hex'),
        'selected_source_versions',selected_versions,
        'original_governance_sources',build_operation.build_governance_snapshot->'sources');
EXCEPTION WHEN NO_DATA_FOUND OR TOO_MANY_ROWS THEN
    RAISE EXCEPTION USING MESSAGE='analysis_catalog_identity_invalid';
END;
$$;

CREATE FUNCTION kb_control.read_analysis_material_page_v1(
    p_space_ref uuid,p_knowledge_version_ref uuid,p_freshness_ref uuid,
    p_source_version_refs uuid[],p_after jsonb,p_limit integer,p_material_refs uuid[]
) RETURNS TABLE(next_key jsonb,record jsonb)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' SET "TimeZone" TO 'UTC' AS $$
DECLARE freshness record;
BEGIN
    IF SESSION_USER<>'kb_query_reader' OR pg_catalog.current_setting('transaction_read_only')<>'on'
       OR pg_catalog.current_setting('transaction_isolation')<>'repeatable read'
       OR p_limit IS NULL OR p_limit NOT BETWEEN 1 AND 20
       OR p_source_version_refs IS NULL OR pg_catalog.cardinality(p_source_version_refs)<1
       OR pg_catalog.array_position(p_source_version_refs,NULL) IS NOT NULL THEN
        RAISE EXCEPTION USING MESSAGE='analysis_material_page_forbidden'; END IF;
    PERFORM pg_catalog.set_config('kb_control.space_ref',p_space_ref::text,true);
    SELECT row.space_ref,row.freshness_snapshot_ref,row.access_revision,row.knowledge_version_ref,row.source_version_universe_digest,row.source_items,row.supersession_digest,row.freshness_policy_digest,row.snapshot_digest,row.evaluated_at,row.valid_through INTO STRICT freshness FROM kb_catalog.freshness_snapshot AS row
     WHERE (row.space_ref,row.knowledge_version_ref,row.freshness_snapshot_ref)=
           (p_space_ref,p_knowledge_version_ref,p_freshness_ref);
    IF EXISTS(SELECT 1 FROM pg_catalog.unnest(p_source_version_refs) AS selected(ref)
        WHERE NOT EXISTS(SELECT 1 FROM pg_catalog.jsonb_array_elements(freshness.source_items) AS item(value)
            WHERE (item.value->>'source_version_ref')::uuid=selected.ref)) THEN
        RAISE EXCEPTION USING MESSAGE='analysis_material_source_unbound'; END IF;
    RETURN QUERY
    WITH page AS MATERIALIZED (
        SELECT material.space_ref,material.material_ref,material.source_version_ref,material.canonical_document_ref,material.material_kind,material.stable_locator_ref,material.content_digest,material.derivation_digest,material.metadata,version.source_ref,
               (material.metadata#>>'{parent_locator,node_ordinal}')::bigint AS node_ordinal
          FROM kb_catalog.material AS material
          JOIN kb_catalog.source_version AS version
            ON (version.space_ref,version.source_version_ref)=(material.space_ref,material.source_version_ref)
         WHERE material.space_ref=p_space_ref AND material.source_version_ref=ANY(p_source_version_refs)
           AND (p_material_refs IS NULL OR material.material_ref=ANY(p_material_refs))
           AND (p_after IS NULL OR
             (material.source_version_ref,material.canonical_document_ref,
              (material.metadata#>>'{parent_locator,node_ordinal}')::bigint,material.material_ref)>
             ((p_after->>'source_version_ref')::uuid,
              (p_after->>'canonical_document_ref')::uuid,(p_after->>'node_ordinal')::bigint,
              (p_after->>'material_ref')::uuid))
         ORDER BY material.source_version_ref,material.canonical_document_ref,
                  (material.metadata#>>'{parent_locator,node_ordinal}')::bigint,material.material_ref
         LIMIT p_limit
    )
    SELECT pg_catalog.jsonb_build_object('source_ref',item.source_ref,'source_version_ref',item.source_version_ref,
               'canonical_document_ref',item.canonical_document_ref,'node_ordinal',item.node_ordinal,
               'material_ref',item.material_ref),
           pg_catalog.jsonb_build_object(
               'material',pg_catalog.jsonb_build_object('material_ref',item.material_ref,
                  'source_version_ref',item.source_version_ref,'canonical_document_ref',item.canonical_document_ref,
                  'material_kind',item.material_kind,'stable_locator_ref',item.stable_locator_ref,
                  'content_digest_hex',pg_catalog.encode(item.content_digest,'hex'),
                  'derivation_digest_hex',pg_catalog.encode(item.derivation_digest,'hex'),'metadata',item.metadata),
               'document',document_record.record,'source',source_record.record,'version',version_record.record,
               'binding',binding_record.record,'policy',policy_record.record,
               'rights',rights_record.record,'declaration',declaration_record.record)
      FROM page AS item
      LEFT JOIN kb_catalog.query_evidence_metadata_v1 AS document_record
        ON document_record.record_kind='canonical_document' AND document_record.record_ref=item.canonical_document_ref::text
      LEFT JOIN kb_catalog.query_evidence_metadata_v1 AS source_record
        ON source_record.record_kind='source' AND source_record.record_ref=item.source_ref::text
      LEFT JOIN kb_catalog.query_evidence_metadata_v1 AS version_record
        ON version_record.record_kind='source_version' AND version_record.record_ref=item.source_version_ref::text
      LEFT JOIN kb_catalog.query_evidence_metadata_v1 AS binding_record
        ON binding_record.record_kind='material_acl_binding' AND binding_record.record_ref=item.material_ref::text
      LEFT JOIN kb_control.query_space_access_v1 AS policy_record
        ON policy_record.record_kind='acl_policy' AND policy_record.record_ref=
           (binding_record.record->>'acl_policy_ref')||':'||(binding_record.record->>'acl_policy_version')
      LEFT JOIN LATERAL (
        SELECT DISTINCT basis.record FROM kb_catalog.query_evidence_metadata_v1 AS basis
        WHERE basis.record_kind='source_rights_basis'
          AND basis.record_ref=version_record.record->>'rights_basis_ref'
          AND basis.record->>'import_package_ref'=version_record.record->>'import_package_ref'
      ) AS rights_record ON true
      LEFT JOIN kb_catalog.query_evidence_metadata_v1 AS declaration_record
        ON declaration_record.record_kind='source_rights_declaration'
       AND declaration_record.record_ref=version_record.record->>'rights_declaration_ref'
       AND declaration_record.record->>'source_version_ref'=item.source_version_ref::text
     ORDER BY item.source_version_ref,item.canonical_document_ref,item.node_ordinal,item.material_ref;
EXCEPTION WHEN NO_DATA_FOUND OR TOO_MANY_ROWS THEN
    RAISE EXCEPTION USING MESSAGE='analysis_catalog_identity_invalid';
END;
$$;

CREATE FUNCTION kb_control.guard_analysis_authority_v1(
    p_space_ref uuid,p_scope jsonb,p_knowledge_version_ref uuid,p_attempt_ref uuid,
    p_manifest_ref uuid,p_manifest_digest bytea,p_freshness_ref uuid,p_freshness_digest bytea,
    p_accepted_access_revision bigint,p_authorized_at timestamptz,p_license_expires_at timestamptz,
    p_source_refs uuid[],p_source_version_refs uuid[],p_material_refs uuid[],p_report_material_refs uuid[]
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' SET "TimeZone" TO 'UTC' AS $$
DECLARE registry kb_control.space_registry%ROWTYPE;
    version kb_control.knowledge_version%ROWTYPE;
    observed_at timestamptz;
    revocation jsonb;
    policy_changes jsonb;
    report_policies jsonb;
BEGIN
    IF SESSION_USER<>'kb_query_reader' OR pg_catalog.current_setting('transaction_read_only')<>'off'
       OR pg_catalog.current_setting('transaction_isolation')<>'read committed'
       OR p_accepted_access_revision IS NULL OR p_accepted_access_revision<1
       OR p_authorized_at IS NULL
       OR p_source_refs IS NULL OR p_source_version_refs IS NULL OR p_material_refs IS NULL
       OR pg_catalog.cardinality(p_source_refs)<1 OR pg_catalog.cardinality(p_source_version_refs)<1
       OR pg_catalog.cardinality(p_material_refs)<1 THEN
        RAISE EXCEPTION USING MESSAGE='analysis_guard_forbidden'; END IF;
    PERFORM pg_catalog.set_config('kb_control.space_ref',p_space_ref::text,true);
    SELECT row.* INTO STRICT registry FROM kb_control.space_registry AS row
     WHERE row.space_ref=p_space_ref FOR SHARE;
    observed_at:=pg_catalog.clock_timestamp();
    IF registry.audience_kind IS DISTINCT FROM p_scope->>'audience_kind'
       OR registry.organization_context_ref IS DISTINCT FROM p_scope->>'organization_context_ref'
       OR registry.use_context IS DISTINCT FROM p_scope->>'use_context'
       OR p_accepted_access_revision>registry.access_revision OR p_authorized_at>observed_at THEN
        RAISE EXCEPTION USING MESSAGE='analysis_guard_identity_invalid'; END IF;
    -- 原访问修订日志必须连续且与规范字节一致，损坏记录不能被筛掉后当作没有撤回。
    BEGIN
    IF (SELECT pg_catalog.count(*) FROM kb_control.access_change AS change
        WHERE change.space_ref=p_space_ref AND change.access_revision>p_accepted_access_revision
          AND change.access_revision<=registry.access_revision)
       IS DISTINCT FROM registry.access_revision-p_accepted_access_revision
       OR EXISTS (
        SELECT 1 FROM kb_control.access_change AS change
        CROSS JOIN LATERAL (SELECT pg_catalog.convert_from(change.change_canonical_bytes,'UTF8')::jsonb AS doc) AS wire
        WHERE change.space_ref=p_space_ref AND change.access_revision>p_accepted_access_revision
          AND change.access_revision<=registry.access_revision
          AND (change.changed_at>observed_at OR change.adopted_at>observed_at
            OR pg_catalog.sha256(change.change_canonical_bytes) IS DISTINCT FROM change.change_digest
            OR kb_control.canonical_access_change_record_v1(wire.doc) IS DISTINCT FROM change.change_canonical_bytes
            OR wire.doc->>'space_ref' IS DISTINCT FROM change.space_ref::text
            OR wire.doc->>'operation_ref' IS DISTINCT FROM change.operation_ref::text
            OR wire.doc->>'change_ref' IS DISTINCT FROM change.change_ref::text
            OR (wire.doc->>'access_revision')::bigint IS DISTINCT FROM change.access_revision
            OR wire.doc->>'change_type' IS DISTINCT FROM change.change_type
            OR wire.doc->>'object_kind' IS DISTINCT FROM change.object_kind
            OR wire.doc->>'object_ref' IS DISTINCT FROM change.object_ref
            OR wire.doc->'details' IS DISTINCT FROM change.details
            OR (wire.doc->>'changed_at')::timestamptz IS DISTINCT FROM change.changed_at)
    ) THEN RAISE EXCEPTION USING MESSAGE='analysis_guard_identity_invalid'; END IF;
    EXCEPTION WHEN data_exception OR raise_exception THEN
        RAISE EXCEPTION USING MESSAGE='analysis_guard_identity_invalid';
    END;
    SELECT pg_catalog.jsonb_build_object('reason',change.change_type,'operation_ref',change.operation_ref,
        'change_ref',change.change_ref,'access_revision',change.access_revision,
        'effective_at',change.adopted_at,'object_kind',change.object_kind,'object_ref',change.object_ref)
      INTO revocation FROM kb_control.access_change AS change
      JOIN kb_control.operation AS operation
        ON (operation.space_ref,operation.operation_ref)=(change.space_ref,change.operation_ref)
     WHERE change.space_ref=p_space_ref
       AND change.access_revision>p_accepted_access_revision AND change.access_revision<=registry.access_revision
       AND change.adopted_at<=observed_at
       AND pg_catalog.sha256(change.change_canonical_bytes)=change.change_digest
       AND ((change.change_type IN ('space_closing','space_closed') AND operation.command_type='space.close.v1'
             AND change.object_kind='space' AND change.object_ref=p_space_ref::text)
         OR (change.change_type='source_revoked' AND operation.command_type='source.revoke.v1'
             AND change.object_kind='source' AND change.object_ref::uuid=ANY(p_source_refs))
         OR (change.change_type='source_recycled' AND operation.command_type='source.recycle.v1'
             AND change.object_kind='source' AND change.object_ref::uuid=ANY(p_source_refs)
             AND change.details->>'recycle_operation_ref'=change.operation_ref::text
             AND change.details->>'source_ref'=change.object_ref)
         OR (change.change_type='source_rights_expired' AND operation.command_type='source.rights_expire.internal.v1'
             AND change.object_kind='source' AND change.object_ref::uuid=ANY(p_source_refs)
             AND (change.details->>'source_version_ref')::uuid=ANY(p_source_version_refs)))
     ORDER BY change.access_revision LIMIT 1;
    IF revocation IS NOT NULL THEN RETURN pg_catalog.jsonb_build_object(
        'status','revoked','observed_at',observed_at,'revocation',revocation); END IF;
    SELECT pg_catalog.jsonb_build_object('reason','knowledge_version_deleted','operation_ref',operation.operation_ref,
        'obligation_ref',own.obligation_ref,'effective_at',operation.accepted_at)
      INTO revocation FROM kb_control.deletion_obligation AS own
      JOIN kb_control.operation AS operation
        ON (operation.space_ref,operation.operation_ref)=(own.space_ref,own.created_operation_ref)
     WHERE own.space_ref=p_space_ref AND own.trigger_object_kind='knowledge_version'
       AND own.trigger_object_ref=p_knowledge_version_ref::text
       AND operation.command_type='knowledge_version.delete.v1'
     ORDER BY operation.accepted_at,own.obligation_ref LIMIT 1;
    IF revocation IS NOT NULL THEN RETURN pg_catalog.jsonb_build_object(
        'status','revoked','observed_at',observed_at,'revocation',revocation); END IF;
    SELECT row.* INTO STRICT version FROM kb_control.knowledge_version AS row
     WHERE (row.space_ref,row.knowledge_version_ref)=(p_space_ref,p_knowledge_version_ref);
    IF version.state='deleted' THEN RETURN pg_catalog.jsonb_build_object(
        'status','revoked','reason','knowledge_version_deleted','observed_at',observed_at,
        'effective_at',version.deleted_at); END IF;
    IF registry.state<>'active' OR registry.pending_access_revision IS NOT NULL
       OR registry.pending_access_change_digest IS NOT NULL OR registry.pending_access_operation_ref IS NOT NULL THEN
        RETURN pg_catalog.jsonb_build_object('status','unavailable','observed_at',observed_at); END IF;
    IF p_license_expires_at<=observed_at THEN RETURN pg_catalog.jsonb_build_object(
        'status','revoked','reason','accepted_license_expired','observed_at',observed_at,
        'effective_at',p_license_expires_at); END IF;
    IF version.state NOT IN ('ready','active','inactive') OR version.accepted_attempt_ref IS DISTINCT FROM p_attempt_ref
       OR NOT EXISTS(SELECT 1 FROM kb_catalog.retrieval_manifest AS row
           WHERE (row.space_ref,row.knowledge_version_ref,row.attempt_ref,row.retrieval_manifest_ref)=
                 (p_space_ref,p_knowledge_version_ref,p_attempt_ref,p_manifest_ref)
             AND row.manifest_digest=p_manifest_digest)
       OR NOT EXISTS(SELECT 1 FROM kb_catalog.freshness_snapshot AS row
           WHERE (row.space_ref,row.knowledge_version_ref,row.freshness_snapshot_ref)=
                 (p_space_ref,p_knowledge_version_ref,p_freshness_ref)
             AND row.snapshot_digest=p_freshness_digest) THEN
        RAISE EXCEPTION USING MESSAGE='analysis_guard_frozen_version_changed'; END IF;
    IF pg_catalog.array_position(p_source_refs,NULL) IS NOT NULL
       OR pg_catalog.array_position(p_source_version_refs,NULL) IS NOT NULL
       OR pg_catalog.array_position(p_material_refs,NULL) IS NOT NULL
       OR pg_catalog.cardinality(p_source_refs)>50
       OR (SELECT pg_catalog.count(DISTINCT ref) FROM pg_catalog.unnest(p_material_refs) AS selected(ref))
          <>pg_catalog.cardinality(p_material_refs)
       OR (SELECT ARRAY(SELECT DISTINCT material.source_version_ref FROM kb_catalog.material AS material
            WHERE material.space_ref=p_space_ref AND material.material_ref=ANY(p_material_refs)
            ORDER BY material.source_version_ref)) IS DISTINCT FROM
          ARRAY(SELECT DISTINCT ref FROM pg_catalog.unnest(p_source_version_refs) AS selected(ref) ORDER BY ref)
       OR (SELECT ARRAY(SELECT DISTINCT source.source_ref FROM kb_catalog.source_version AS source
            WHERE source.space_ref=p_space_ref AND source.source_version_ref=ANY(p_source_version_refs)
            ORDER BY source.source_ref)) IS DISTINCT FROM
          ARRAY(SELECT DISTINCT ref FROM pg_catalog.unnest(p_source_refs) AS selected(ref) ORDER BY ref)
       OR (SELECT pg_catalog.count(*) FROM kb_catalog.material AS material
            WHERE material.space_ref=p_space_ref AND material.material_ref=ANY(p_material_refs))
          <>pg_catalog.cardinality(p_material_refs)
       OR EXISTS(SELECT 1 FROM kb_catalog.material AS material
            WHERE material.space_ref=p_space_ref AND material.source_version_ref=ANY(p_source_version_refs)
               AND material.canonical_document_ref IN (
                   SELECT selected.canonical_document_ref FROM kb_catalog.material AS selected
                    WHERE selected.space_ref=p_space_ref AND selected.material_ref=ANY(p_material_refs))
              AND NOT material.material_ref=ANY(p_material_refs))
       OR EXISTS(SELECT 1 FROM pg_catalog.unnest(p_source_version_refs) AS selected(ref)
            WHERE NOT EXISTS(SELECT 1 FROM kb_catalog.freshness_snapshot AS snapshot
                CROSS JOIN LATERAL pg_catalog.jsonb_array_elements(snapshot.source_items) AS item(value)
                WHERE (snapshot.space_ref,snapshot.knowledge_version_ref,snapshot.freshness_snapshot_ref)=
                      (p_space_ref,p_knowledge_version_ref,p_freshness_ref)
                  AND (item.value->>'source_version_ref')::uuid=selected.ref)) THEN
        RAISE EXCEPTION USING MESSAGE='analysis_guard_identity_invalid'; END IF;
    WITH assignments AS (
        SELECT change.*,selected.material_ref::text AS affected_material_ref,
               pg_catalog.lead(change.adopted_at) OVER (
                   PARTITION BY selected.material_ref ORDER BY change.access_revision) AS next_assignment_at
          FROM kb_control.access_change change JOIN kb_control.operation operation
            ON (operation.space_ref,operation.operation_ref)=(change.space_ref,change.operation_ref)
          JOIN kb_catalog.material selected ON selected.space_ref=change.space_ref
            AND selected.material_ref=ANY(p_material_refs)
          JOIN kb_catalog.source_version source_version
            ON (source_version.space_ref,source_version.source_version_ref)=(selected.space_ref,selected.source_version_ref)
         WHERE change.space_ref=p_space_ref AND (
             (change.change_type='material_policy_assigned' AND operation.command_type='material_access.assign.v1'
              AND change.object_kind='material' AND change.object_ref=change.details->>'material_ref'
              AND change.object_ref=selected.material_ref::text)
             OR (change.change_type='source_policy_assigned' AND operation.command_type='source_access.assign.v1'
              AND change.object_kind='source' AND change.object_ref=change.details->>'source_ref'
              AND change.object_ref=source_version.source_ref::text))
           AND change.access_revision>p_accepted_access_revision AND change.access_revision<=registry.access_revision
           AND change.adopted_at<=observed_at
           AND pg_catalog.sha256(change.change_canonical_bytes)=change.change_digest
    )
    SELECT COALESCE(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
        'material_ref',assignment.affected_material_ref,'change_ref',assignment.change_ref,
        'operation_ref',assignment.operation_ref,'access_revision',assignment.access_revision,
        'effective_at',assignment.adopted_at,'next_assignment_at',assignment.next_assignment_at,
        'policy',policy.record) ORDER BY assignment.access_revision),'[]'::jsonb)
      INTO policy_changes FROM assignments AS assignment
      LEFT JOIN kb_control.query_space_access_v1 AS policy
        ON policy.record_kind='acl_policy' AND policy.record_ref=
           (assignment.details->>'acl_policy_ref')||':'||(assignment.details->>'acl_policy_version');
    IF p_report_material_refs IS NOT NULL THEN
        IF pg_catalog.cardinality(p_report_material_refs) NOT BETWEEN 1 AND 20
           OR pg_catalog.array_position(p_report_material_refs,NULL) IS NOT NULL
           OR pg_catalog.cardinality(p_report_material_refs)<>
              (SELECT pg_catalog.count(DISTINCT ref) FROM pg_catalog.unnest(p_report_material_refs) AS refs(ref))
           OR NOT p_report_material_refs<@p_material_refs THEN
            RAISE EXCEPTION USING MESSAGE='analysis_guard_identity_invalid'; END IF;
        SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
            'material_ref',binding.record_ref,'binding',binding.record,'policy',policy.record)
            ORDER BY binding.record_ref)
          INTO report_policies FROM kb_catalog.query_evidence_metadata_v1 AS binding
          LEFT JOIN kb_control.query_space_access_v1 AS policy
            ON policy.record_kind='acl_policy' AND policy.record_ref=
               (binding.record->>'acl_policy_ref')||':'||(binding.record->>'acl_policy_version')
         WHERE binding.record_kind='material_acl_binding'
           AND binding.record_ref=ANY(p_report_material_refs::text[]);
        IF pg_catalog.jsonb_array_length(report_policies) IS DISTINCT FROM pg_catalog.cardinality(p_report_material_refs) THEN
            RAISE EXCEPTION USING MESSAGE='analysis_guard_identity_invalid'; END IF;
    END IF;
    RETURN pg_catalog.jsonb_build_object('status','guarded','observed_at',observed_at,
        'access_revision',registry.access_revision,'policy_changes',policy_changes,'report_policies',report_policies);
EXCEPTION WHEN NO_DATA_FOUND OR TOO_MANY_ROWS THEN
    RAISE EXCEPTION USING MESSAGE='analysis_catalog_identity_invalid';
END;
$$;
ALTER FUNCTION kb_control.read_analysis_header_v1(uuid, jsonb, uuid, uuid[]) OWNER TO kb_control_owner;
ALTER FUNCTION kb_control.read_analysis_material_page_v1(uuid, uuid, uuid, uuid[], jsonb, integer, uuid[]) OWNER TO kb_control_owner;
ALTER FUNCTION kb_control.guard_analysis_authority_v1(uuid, jsonb, uuid, uuid, uuid, bytea, uuid, bytea, bigint, timestamp with time zone, timestamp with time zone, uuid[], uuid[], uuid[], uuid[]) OWNER TO kb_control_owner;

SET LOCAL ROLE kb_catalog_owner;
--
