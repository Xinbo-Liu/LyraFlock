-- Name: canonical_access_change_record_v1(jsonb); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.canonical_access_change_record_v1(document jsonb) RETURNS bytea
    LANGUAGE plpgsql IMMUTABLE STRICT SECURITY DEFINER
    SET search_path TO ''
    AS $_$
DECLARE
    expected_details text[];
    details_json text;
    encoded text;
BEGIN
    IF pg_catalog.jsonb_typeof(document) IS DISTINCT FROM 'object'
       OR ARRAY(SELECT key FROM pg_catalog.jsonb_object_keys(document) AS item(key)
                ORDER BY pg_catalog.convert_to(key, 'UTF8')) IS DISTINCT FROM ARRAY[
            'access_revision','change_ref','change_type','changed_at','details',
            'object_kind','object_ref','operation_ref','schema_version','space_ref'
       ]::text[]
       OR document -> 'schema_version' IS DISTINCT FROM '1'::jsonb
       OR pg_catalog.jsonb_typeof(document -> 'access_revision') IS DISTINCT FROM 'number'
       OR (document ->> 'access_revision') !~ '^[1-9][0-9]*$'
       OR (document ->> 'access_revision')::numeric > 9007199254740991
       OR pg_catalog.jsonb_typeof(document -> 'details') IS DISTINCT FROM 'object'
       OR EXISTS (
           SELECT 1 FROM pg_catalog.jsonb_each(document) AS item(key,value)
            WHERE key NOT IN ('schema_version','access_revision','details')
              AND pg_catalog.jsonb_typeof(value) IS DISTINCT FROM 'string'
       ) THEN
        RAISE EXCEPTION USING MESSAGE = 'access_change_canonical_record_invalid';
    END IF;
    expected_details := CASE document ->> 'change_type'
        WHEN 'space_created' THEN ARRAY['audience_kind','organization_context_ref','use_context']
        WHEN 'space_closing' THEN ARRAY[]::text[]
        WHEN 'space_closed' THEN ARRAY['closing_operation_ref']
        WHEN 'source_revoked' THEN ARRAY['source_ref']
        WHEN 'source_recycled' THEN ARRAY['purge_after','recycle_operation_ref','recycled_at','source_ref']
        WHEN 'source_restored' THEN ARRAY['source_ref']
        WHEN 'source_rights_confirmed' THEN ARRAY['operator_identity_source','operator_ref','rule_revision','source_refs','source_version_refs']
        WHEN 'source_rights_expired' THEN ARRAY[
            'database_observed_at','rights_expires_at','source_ref','source_version_ref'
        ]
        WHEN 'material_policy_assigned' THEN ARRAY['acl_policy_ref','acl_policy_version','material_ref']
        WHEN 'source_policy_assigned' THEN ARRAY['acl_policy_ref','acl_policy_version','source_ref']
        WHEN 'import_package_accepted' THEN ARRAY[
            'catalog_graph_digest','import_package_ref','source_refs','source_version_refs'
        ]
    END;
    IF expected_details IS NULL
       OR ARRAY(SELECT key FROM pg_catalog.jsonb_object_keys(document -> 'details') AS item(key)
                ORDER BY pg_catalog.convert_to(key, 'UTF8')) IS DISTINCT FROM expected_details
       OR EXISTS (
           SELECT 1 FROM pg_catalog.jsonb_each(document -> 'details') AS item(key,value)
            WHERE CASE
                WHEN key IN ('source_refs','source_version_refs') THEN
                    pg_catalog.jsonb_typeof(value) IS DISTINCT FROM 'array'
                WHEN key = 'acl_policy_version' THEN
                    pg_catalog.jsonb_typeof(value) IS DISTINCT FROM 'number'
                    OR value::text !~ '^[1-9][0-9]*$'
                    OR value::text::numeric > 9007199254740991
                WHEN key = 'organization_context_ref' THEN
                    pg_catalog.jsonb_typeof(value) NOT IN ('string','null')
                ELSE pg_catalog.jsonb_typeof(value) IS DISTINCT FROM 'string'
            END
       ) THEN
        RAISE EXCEPTION USING MESSAGE = 'access_change_canonical_details_invalid';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.jsonb_each(document -> 'details') AS item(key,value)
        CROSS JOIN LATERAL pg_catalog.jsonb_array_elements(
            CASE WHEN key IN ('source_refs','source_version_refs') THEN value ELSE '[]'::jsonb END
        ) AS member(value)
        WHERE pg_catalog.jsonb_typeof(member.value) IS DISTINCT FROM 'string'
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'access_change_canonical_members_invalid';
    END IF;
    SELECT '{' || COALESCE(pg_catalog.string_agg(
        pg_catalog.to_jsonb(item.key)::text || ':' || CASE
            WHEN item.key IN ('source_refs','source_version_refs') THEN (
                SELECT '[' || COALESCE(pg_catalog.string_agg(member.value::text, ','
                    ORDER BY member.ordinality), '') || ']'
                  FROM pg_catalog.jsonb_array_elements(item.value)
                       WITH ORDINALITY AS member(value,ordinality)
            )
            ELSE item.value::text
        END, ',' ORDER BY pg_catalog.convert_to(item.key, 'UTF8')), '') || '}'
      INTO details_json FROM pg_catalog.jsonb_each(document -> 'details') AS item(key,value);
    SELECT '{' || pg_catalog.string_agg(
        pg_catalog.to_jsonb(item.key)::text || ':' || CASE
            WHEN item.key = 'details' THEN details_json ELSE item.value::text
        END, ',' ORDER BY pg_catalog.convert_to(item.key, 'UTF8')) || '}'
      INTO encoded FROM pg_catalog.jsonb_each(document) AS item(key,value);
    RETURN pg_catalog.convert_to(encoded, 'UTF8');
END;
$_$;


ALTER FUNCTION kb_control.canonical_access_change_record_v1(document jsonb) OWNER TO kb_control_owner;

--
-- Name: canonical_application_deletion_result_v1(jsonb); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.canonical_application_deletion_result_v1(document jsonb) RETURNS bytea
    LANGUAGE plpgsql IMMUTABLE STRICT SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE encoded text;
BEGIN
    IF pg_catalog.jsonb_typeof(document)<>'object'
       OR ARRAY(SELECT key FROM pg_catalog.jsonb_object_keys(document) AS item(key) ORDER BY key COLLATE "C")
          IS DISTINCT FROM ARRAY['application_database_identity_digest','cleanup_revision','completed_at','deletion_obligation_ref','external_record_inventory_digest','logical_record_inventory_digest','new_backup_safe_after','physical_inventory_digest','relation_rewrite_inventory_digest','wal_retired_through']::text[]
       OR EXISTS(SELECT 1 FROM pg_catalog.jsonb_each(document) AS item(key,value)
           WHERE (key<>'cleanup_revision' AND pg_catalog.jsonb_typeof(value)<>'string')
              OR (key='cleanup_revision' AND (pg_catalog.jsonb_typeof(value)<>'number'
                  OR value::text !~ '^[1-9][0-9]{0,15}$'
                  OR value::numeric>9007199254740991))) THEN
        RAISE EXCEPTION USING MESSAGE='application_result_canonical_shape_invalid';
    END IF;
    SELECT '{'||pg_catalog.string_agg(pg_catalog.to_jsonb(key)::text||':'||value::text,
        ',' ORDER BY pg_catalog.convert_to(key,'UTF8'))||'}' INTO encoded FROM pg_catalog.jsonb_each(document);
    RETURN pg_catalog.convert_to(encoded,'UTF8');
END;
$$;


ALTER FUNCTION kb_control.canonical_application_deletion_result_v1(document jsonb) OWNER TO kb_control_owner;

--
-- Name: canonical_application_interruption_v1(jsonb); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.canonical_application_interruption_v1(document jsonb) RETURNS bytea
    LANGUAGE plpgsql IMMUTABLE STRICT SECURITY DEFINER
    SET search_path TO ''
    AS $_$
DECLARE encoded text; native boolean; expected_fields text[];
BEGIN
    native:=pg_catalog.jsonb_exists(document,'backend_service_unit');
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
    IF pg_catalog.jsonb_typeof(document)<>'object'
       OR ARRAY(SELECT key FROM pg_catalog.jsonb_object_keys(document) AS item(key) ORDER BY key COLLATE "C")
          IS DISTINCT FROM expected_fields
       OR EXISTS(SELECT 1 FROM pg_catalog.jsonb_each(document) AS item(key,value)
           WHERE pg_catalog.jsonb_typeof(value) NOT IN ('string','boolean','null','number')
              OR (pg_catalog.jsonb_typeof(value)='number' AND
                  (key<>'producer_exit_code' OR value::text !~ '^(0|[1-9][0-9]{0,2})$' OR value::text::numeric>255))) THEN
        RAISE EXCEPTION USING MESSAGE='application_interruption_canonical_shape_invalid';
    END IF;
    SELECT '{'||pg_catalog.string_agg(pg_catalog.to_jsonb(key)::text||':'||value::text,
        ',' ORDER BY pg_catalog.convert_to(key,'UTF8'))||'}' INTO encoded FROM pg_catalog.jsonb_each(document);
    RETURN pg_catalog.convert_to(encoded,'UTF8');
END;
$_$;


ALTER FUNCTION kb_control.canonical_application_interruption_v1(document jsonb) OWNER TO kb_control_owner;

--
-- Name: claim_build_attempt(text, uuid, uuid, uuid, uuid, bigint, uuid); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.claim_build_attempt(p_action_code text, p_operation_ref uuid, p_space_ref uuid, p_attempt_ref uuid, p_worker_start_ref uuid, p_heartbeat_boottime_ns bigint, p_after_material_ref uuid) RETURNS TABLE(result_space_ref uuid, result_attempt_ref uuid, result_knowledge_version_ref uuid, result_state text, result_collection_ref text, result_writer_credential_ref uuid, result_credential_expires_at timestamp with time zone, result_worker_start_ref uuid, result_heartbeat_boottime_ns bigint, result_retrieval_manifest_ref uuid, result_failure_code text, result_created_operation_ref uuid, result_started_at timestamp with time zone, result_finished_at timestamp with time zone, source_snapshot_ref text, build_input_digest bytea, built_access_revision bigint, operation_accepted_at timestamp with time zone, input_knowledge_version_ref uuid, material_ref uuid, source_ref uuid, source_version_ref uuid, source_version_digest bytea, rights_effective_at timestamp with time zone, rights_expires_at timestamp with time zone, business_effective_at timestamp with time zone, business_timezone text, source_label text, version_label text, classification_ref text, canonical_document_ref uuid, content_object_ref text, canonical_digest bytea, canonical_size_bytes bigint, material_kind text, stable_locator_ref text, material_content_digest bytea, material_derivation_digest bytea, material_metadata jsonb, acl_policy_ref uuid, acl_policy_version bigint)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    SET "TimeZone" TO 'UTC'
    AS $_$
DECLARE
    attempt_row kb_control.build_attempt%ROWTYPE;
    now_at timestamptz(6) := pg_catalog.clock_timestamp();
    operation_row kb_control.operation%ROWTYPE;
    registry_row kb_control.space_registry%ROWTYPE;
    version_row kb_control.knowledge_version%ROWTYPE;
    input_row record;
    previous_space_setting text;
    capture_mode boolean;
    bound_mode boolean;
    snapshot_chain bytea;
    governance_snapshot jsonb;
    governance_review jsonb;
    resolved_lineages jsonb;
    readable_current_members bigint;
    snapshot_row_count bigint := 0;
    after_material_seen boolean := p_after_material_ref IS NULL;
    derived_source_snapshot_ref text;
    derived_build_input_digest bytea;
    bound_knowledge_version_ref uuid;
    space_setting_changed boolean := false;
    read_observed_at timestamptz(6) := pg_catalog.clock_timestamp();
    build_profile_digest constant bytea := pg_catalog.decode(
        'c921ccf4d634206e2e2edf902d6d302483bc164ff24020022ed5f10c44b72f21',
        'hex'
    );
BEGIN
    IF p_action_code = 'claim_or_heartbeat' THEN
        IF SESSION_USER IS DISTINCT FROM 'kb_import_build_service'
           OR p_operation_ref IS NOT NULL
           OR p_space_ref IS NULL
           OR p_attempt_ref IS NULL
           OR p_worker_start_ref IS NULL
           OR p_heartbeat_boottime_ns IS NULL
           OR p_after_material_ref IS NOT NULL THEN
            RAISE EXCEPTION USING MESSAGE = 'build_attempt_claim_action_forbidden';
        END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock_shared(1230263115, 1112944691);
    IF EXISTS (
        SELECT 1 FROM kb_control.backup_set AS active_backup
         WHERE active_backup.state = 'creating'
           AND NOT EXISTS (
               SELECT 1 FROM kb_control.outbox AS release_task
                WHERE release_task.operation_ref = active_backup.created_operation_ref
                  AND release_task.task_type = 'kb-backup-once'
           )
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'backup_member_freeze_active';
    END IF;

    PERFORM kb_control.require_governed_deletion_writer_exclusion_v1(p_space_ref);
    IF p_worker_start_ref IS NULL
       OR pg_catalog.get_byte(pg_catalog.uuid_send(p_worker_start_ref), 6) >> 4 <> 7
       OR pg_catalog.get_byte(pg_catalog.uuid_send(p_worker_start_ref), 8) >> 6 <> 2 THEN
        RAISE EXCEPTION USING MESSAGE = 'build_worker_start_ref_invalid';
    END IF;
    IF p_heartbeat_boottime_ns IS NULL OR p_heartbeat_boottime_ns <= 0 THEN
        RAISE EXCEPTION USING MESSAGE = 'build_heartbeat_boottime_invalid';
    END IF;

    SELECT attempt.* INTO attempt_row
      FROM kb_control.build_attempt AS attempt
     WHERE attempt.space_ref = p_space_ref
       AND attempt.attempt_ref = p_attempt_ref
     FOR UPDATE;
    IF NOT FOUND OR attempt_row.state <> 'running' THEN
        RAISE EXCEPTION USING MESSAGE = 'build_attempt_claim_conflict';
    END IF;

    IF attempt_row.worker_start_ref IS NULL THEN
        IF attempt_row.heartbeat_boottime_ns IS NOT NULL THEN
            RAISE EXCEPTION USING MESSAGE = 'build_attempt_worker_identity_mismatch';
        END IF;
        IF now_at >= attempt_row.started_at + interval '20 hours'
           OR now_at >= attempt_row.credential_expires_at THEN
            RAISE EXCEPTION USING MESSAGE = 'build_attempt_runtime_expired';
        END IF;
        IF NOT (
            SELECT coalesce(bool_and(setup.state = 'succeeded'), false) AND (
                (array_agg(setup.payload->>'action_code' ORDER BY setup.payload->>'action_code')
                    = ARRAY['build_collection_create', 'writer_credential_issue']
                 AND NOT bool_or(setup.payload ? 'prepare_collection'))
                OR (count(*) = 1 AND bool_and(
                    setup.payload->>'action_code' = 'writer_credential_issue'
                    AND setup.payload->'prepare_collection' IS NOT DISTINCT FROM 'true'::jsonb
                    AND (setup.payload->>'attempt_ref', setup.payload->>'collection_ref', setup.payload->>'writer_credential_ref')
                        IS NOT DISTINCT FROM (attempt_row.attempt_ref::text, attempt_row.collection_ref,
                                              attempt_row.writer_credential_ref::text)
                ))
            )
              FROM kb_control.outbox setup
             WHERE setup.space_ref=attempt_row.space_ref AND setup.operation_ref=attempt_row.created_operation_ref
               AND setup.task_type='kb-qdrant-control-once'
               AND setup.payload->>'action_code' IN ('build_collection_create','writer_credential_issue')
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'build_qdrant_setup_incomplete';
        END IF;
        UPDATE kb_control.build_attempt AS attempt
           SET worker_start_ref = p_worker_start_ref,
               heartbeat_boottime_ns = p_heartbeat_boottime_ns
         WHERE attempt.space_ref = p_space_ref
           AND attempt.attempt_ref = p_attempt_ref
           AND attempt.state = 'running'
           AND attempt.worker_start_ref IS NULL
           AND attempt.heartbeat_boottime_ns IS NULL;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'build_attempt_claim_conflict';
        END IF;
    ELSE
        IF attempt_row.worker_start_ref <> p_worker_start_ref THEN
            RAISE EXCEPTION USING MESSAGE = 'build_attempt_worker_takeover_forbidden';
        END IF;
        IF p_heartbeat_boottime_ns <= attempt_row.heartbeat_boottime_ns THEN
            RAISE EXCEPTION USING MESSAGE = 'build_heartbeat_not_increasing';
        END IF;
        IF p_heartbeat_boottime_ns - attempt_row.heartbeat_boottime_ns < 30000000000 THEN
            RAISE EXCEPTION USING MESSAGE = 'build_heartbeat_before_fixed_interval';
        END IF;
        IF p_heartbeat_boottime_ns - attempt_row.heartbeat_boottime_ns >= 300000000000
           OR now_at >= attempt_row.started_at + interval '20 hours'
           OR now_at >= attempt_row.credential_expires_at THEN
            UPDATE kb_control.build_attempt AS attempt
               SET state = 'revoking'
             WHERE attempt.space_ref = p_space_ref
               AND attempt.attempt_ref = p_attempt_ref
               AND attempt.state = 'running'
               AND attempt.worker_start_ref = p_worker_start_ref
               AND attempt.heartbeat_boottime_ns = attempt_row.heartbeat_boottime_ns;
            IF NOT FOUND THEN
                RAISE EXCEPTION USING MESSAGE = 'build_attempt_heartbeat_conflict';
            END IF;
            INSERT INTO kb_control.outbox (
                outbox_ref, space_ref, operation_ref, task_type, payload, state
            )
            SELECT pg_catalog.uuidv7(), attempt_row.space_ref, attempt_row.created_operation_ref,
                   'kb-qdrant-control-once',
                   pg_catalog.jsonb_build_object(
                       'action_code', 'writer_credential_revoke',
                       'attempt_ref', attempt_row.attempt_ref,
                       'collection_ref', attempt_row.collection_ref,
                       'writer_credential_ref', attempt_row.writer_credential_ref,
                       'target_ref', attempt_row.writer_credential_ref,
                       'terminal_reason_code', 'orphaned'
                   ),
                   'pending'
             WHERE NOT EXISTS (
                 SELECT 1 FROM kb_control.outbox AS existing_task
                  WHERE existing_task.space_ref = attempt_row.space_ref
                    AND existing_task.operation_ref = attempt_row.created_operation_ref
                    AND existing_task.task_type = 'kb-qdrant-control-once'
                    AND existing_task.payload ->> 'action_code' = 'writer_credential_revoke'
                    AND existing_task.payload ->> 'attempt_ref' = attempt_row.attempt_ref::text
             );
        ELSE
            UPDATE kb_control.build_attempt AS attempt
               SET heartbeat_boottime_ns = p_heartbeat_boottime_ns
             WHERE attempt.space_ref = p_space_ref
               AND attempt.attempt_ref = p_attempt_ref
               AND attempt.state = 'running'
               AND attempt.worker_start_ref = p_worker_start_ref
               AND attempt.heartbeat_boottime_ns = attempt_row.heartbeat_boottime_ns;
            IF NOT FOUND THEN
                RAISE EXCEPTION USING MESSAGE = 'build_attempt_heartbeat_conflict';
            END IF;
        END IF;
    END IF;

    RETURN QUERY
    SELECT attempt.space_ref, attempt.attempt_ref, attempt.knowledge_version_ref,
           attempt.state, attempt.collection_ref, attempt.writer_credential_ref,
           attempt.credential_expires_at, attempt.worker_start_ref,
           attempt.heartbeat_boottime_ns, attempt.retrieval_manifest_ref,
           attempt.failure_code, attempt.created_operation_ref,
           attempt.started_at, attempt.finished_at,
           NULL::text, NULL::bytea, NULL::bigint, NULL::timestamptz, NULL::uuid,
           NULL::uuid, NULL::uuid, NULL::uuid, NULL::bytea,
           NULL::timestamptz, NULL::timestamptz, NULL::timestamptz,
           NULL::text, NULL::text, NULL::text, NULL::text, NULL::uuid,
           NULL::text, NULL::bytea, NULL::bigint, NULL::text, NULL::text,
           NULL::bytea, NULL::bytea, NULL::jsonb, NULL::uuid, NULL::bigint
      FROM kb_control.build_attempt AS attempt
     WHERE attempt.space_ref = p_space_ref
       AND attempt.attempt_ref = p_attempt_ref;
        RETURN;
    ELSIF p_action_code NOT IN ('capture_build_input', 'read_build_input_page') THEN
        RAISE EXCEPTION USING MESSAGE = 'build_attempt_action_invalid';
    END IF;
    capture_mode := p_action_code = 'capture_build_input'
        AND SESSION_USER IN ('kb_control_service', 'kb_migrator')
        AND p_operation_ref IS NOT NULL
        AND p_space_ref IS NULL
        AND p_attempt_ref IS NULL
        AND p_worker_start_ref IS NULL
        AND p_heartbeat_boottime_ns IS NULL
        AND p_after_material_ref IS NULL;
    bound_mode := p_action_code = 'read_build_input_page'
        AND SESSION_USER IN ('kb_control_service', 'kb_import_build_service')
        AND p_operation_ref IS NOT NULL
        AND p_space_ref IS NULL
        AND p_attempt_ref IS NOT NULL
        AND p_worker_start_ref IS NOT NULL
        AND p_heartbeat_boottime_ns IS NULL;
    IF NOT capture_mode AND NOT bound_mode THEN
        RAISE EXCEPTION USING MESSAGE = 'build_input_action_or_role_forbidden';
    END IF;
    IF SESSION_USER = 'kb_import_build_service'
       AND (
           pg_catalog.current_setting('transaction_read_only') <> 'on'
           OR pg_catalog.current_setting('transaction_isolation')
              NOT IN ('repeatable read', 'serializable')
       ) THEN
        -- 每一页都必须在只读一致性快照内完成目录校验；跨页再由访问修订与构建摘要绑定。
        RAISE EXCEPTION USING MESSAGE = 'build_input_reader_transaction_invalid';
    END IF;
    IF p_after_material_ref IS NOT NULL AND (
        pg_catalog.get_byte(pg_catalog.uuid_send(p_after_material_ref), 6) >> 4 <> 7
        OR pg_catalog.get_byte(pg_catalog.uuid_send(p_after_material_ref), 8) >> 6 <> 2
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'build_input_after_material_ref_invalid';
    END IF;

    SELECT operation.* INTO operation_row
      FROM kb_control.operation AS operation
     WHERE operation.operation_ref = p_operation_ref
       AND operation.command_type = 'knowledge_version.build.v1'
       AND operation.state IN ('accepted', 'running');
    IF NOT FOUND THEN
        RAISE EXCEPTION USING MESSAGE = 'build_input_operation_missing';
    END IF;
    IF capture_mode THEN
        PERFORM kb_control.require_governed_deletion_writer_exclusion_v1(operation_row.space_ref);
    END IF;
    IF pg_catalog.current_setting('transaction_read_only') = 'off' THEN
        SELECT registry.* INTO registry_row
          FROM kb_control.space_registry AS registry
         WHERE registry.space_ref = operation_row.space_ref
         FOR SHARE;
    ELSE
        SELECT registry.* INTO registry_row
          FROM kb_control.space_registry AS registry
         WHERE registry.space_ref = operation_row.space_ref;
    END IF;
    IF NOT FOUND
       OR registry_row.state <> 'active'
       OR registry_row.pending_access_revision IS NOT NULL THEN
        RAISE EXCEPTION USING MESSAGE = 'build_input_space_not_readable';
    END IF;

    IF bound_mode THEN
        SELECT attempt.* INTO attempt_row
          FROM kb_control.build_attempt AS attempt
         WHERE attempt.space_ref = operation_row.space_ref
           AND attempt.attempt_ref = p_attempt_ref
           AND attempt.created_operation_ref = p_operation_ref;
        IF NOT FOUND
           OR attempt_row.worker_start_ref IS DISTINCT FROM p_worker_start_ref
           OR (
               SESSION_USER = 'kb_import_build_service'
               AND (
                   attempt_row.state <> 'running'
                   OR pg_catalog.clock_timestamp() >= attempt_row.started_at + interval '20 hours'
                   OR pg_catalog.clock_timestamp() >= attempt_row.credential_expires_at
               )
           )
           OR (
               SESSION_USER = 'kb_control_service'
               AND attempt_row.state NOT IN ('running', 'revoking')
           ) THEN
            RAISE EXCEPTION USING MESSAGE = 'build_input_attempt_binding_conflict';
        END IF;
        SELECT version.* INTO version_row
          FROM kb_control.knowledge_version AS version
         WHERE version.space_ref = attempt_row.space_ref
           AND version.knowledge_version_ref = attempt_row.knowledge_version_ref
           AND version.created_operation_ref = p_operation_ref
           AND version.state = 'building';
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'build_input_version_binding_conflict';
        END IF;
        bound_knowledge_version_ref := version_row.knowledge_version_ref;
        derived_source_snapshot_ref := version_row.source_snapshot_ref;
        derived_build_input_digest := version_row.build_input_digest;
        IF derived_source_snapshot_ref IS NULL
           OR derived_source_snapshot_ref !~ '^sha256:[0-9a-f]{64}$'
           OR derived_build_input_digest IS NULL
           OR pg_catalog.octet_length(derived_build_input_digest) <> 32 THEN
            RAISE EXCEPTION USING MESSAGE = 'build_input_snapshot_mismatch';
        END IF;
    END IF;

    previous_space_setting := pg_catalog.current_setting('kb_control.space_ref', true);
    PERFORM pg_catalog.set_config(
        'kb_control.space_ref', operation_row.space_ref::text, true
    );
    space_setting_changed := true;
    IF operation_row.build_request_canonical_bytes IS NULL THEN
        RAISE EXCEPTION USING MESSAGE = 'build_governance_review_missing';
    END IF;
    governance_review := pg_catalog.convert_from(operation_row.build_request_canonical_bytes,'UTF8')::jsonb
        #> '{payload,source_governance_review}';
    IF capture_mode THEN
        -- 普通构建从受理快照反查当前可读版本；文档诊断限定在所选文档。
        -- 发布子操作的范围由已验证的父发布快照和固定请求确定。
        IF (pg_catalog.convert_from(operation_row.build_request_canonical_bytes,'UTF8')::jsonb
                #>> '{payload,build_scope}') = 'document'
           AND (SELECT pg_catalog.count(DISTINCT version.record->>'source_ref')
                  FROM pg_catalog.jsonb_array_elements(governance_review) AS selected(value)
                  JOIN kb_catalog.query_evidence_metadata_v1 AS version
                    ON version.space_ref=operation_row.space_ref
                   AND version.record_kind='source_version'
                   AND version.record_ref=selected.value->>'source_version_ref') <> 1 THEN
            RAISE EXCEPTION USING MESSAGE='build_document_scope_invalid';
        END IF;
        IF NOT kb_control.publication_build_scope_matches_v1(p_operation_ref) AND EXISTS (
            SELECT 1 FROM kb_catalog.resolve_source_currentness_v1(
                operation_row.space_ref,operation_row.accepted_at) AS required
             WHERE required.currentness='current' AND required.access_state='readable'
               AND ((pg_catalog.convert_from(operation_row.build_request_canonical_bytes,'UTF8')::jsonb
                    #>> '{payload,build_scope}') IS DISTINCT FROM 'document'
                 OR required.source_ref=(SELECT (version.record->>'source_ref')::uuid
                      FROM pg_catalog.jsonb_array_elements(governance_review) AS first_review(value)
                      JOIN kb_catalog.query_evidence_metadata_v1 AS version
                        ON version.space_ref=operation_row.space_ref
                       AND version.record_kind='source_version'
                       AND version.record_ref=first_review.value->>'source_version_ref'
                     LIMIT 1))
               AND NOT EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements(governance_review) AS selected(value)
                    WHERE selected.value->>'source_version_ref'=required.source_version_ref::text)
        ) THEN
            RAISE EXCEPTION USING MESSAGE='build_source_set_incomplete';
        END IF;
        IF operation_row.build_governance_snapshot IS NOT NULL THEN
            RAISE EXCEPTION USING MESSAGE='build_governance_already_captured';
        END IF;
        SELECT pg_catalog.jsonb_build_object('access_revision',registry_row.access_revision,'sources',
                   pg_catalog.jsonb_agg(metadata.record || pg_catalog.jsonb_build_object(
                       'rights_effective_at',basis.record->'rights_effective_at',
                       'current_source_version_ref',reviewed.value->'source_version_ref',
                       'currentness','current','conflict_group_ref',reviewed.value->'conflict_group_ref'
                   ) ORDER BY metadata.record_ref::uuid)) INTO governance_snapshot
          FROM pg_catalog.jsonb_array_elements(governance_review) AS reviewed(value)
          JOIN kb_catalog.query_evidence_metadata_v1 AS metadata ON metadata.space_ref=operation_row.space_ref
           AND metadata.record_kind='source_version' AND metadata.record_ref=reviewed.value->>'source_version_ref'
          JOIN kb_catalog.query_evidence_metadata_v1 AS basis ON basis.space_ref=metadata.space_ref
           AND basis.record_kind='source_rights_basis' AND basis.record->>'basis_ref'=metadata.record->>'rights_basis_ref'
           AND basis.record->>'import_package_ref'=metadata.record->>'import_package_ref';
        IF pg_catalog.jsonb_array_length(governance_snapshot->'sources') IS DISTINCT FROM
               pg_catalog.jsonb_array_length(governance_review) THEN
            RAISE EXCEPTION USING MESSAGE='build_governance_snapshot_incomplete';
        END IF;
        -- 复用同一次来源图解析验证每个所选版本，不能把历史版伪写为 current。
        WITH resolved AS MATERIALIZED (
            SELECT item.* FROM kb_catalog.resolve_source_currentness_v1(
                operation_row.space_ref,operation_row.accepted_at) AS item
             WHERE EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements(governance_snapshot->'sources') AS selected(value)
                            WHERE selected.value->>'source_ref'=item.source_ref::text)
        )
        SELECT pg_catalog.jsonb_agg(resolved.lineage_record ORDER BY resolved.source_version_ref),
               pg_catalog.count(*) FILTER (
                   WHERE resolved.currentness='current' AND resolved.access_state='readable'
                     AND EXISTS (
                         SELECT 1 FROM pg_catalog.jsonb_array_elements(governance_snapshot->'sources') AS selected(value)
                          WHERE selected.value->>'source_ref'=resolved.source_ref::text
                            AND selected.value->>'source_version_ref'=resolved.source_version_ref::text
                     )
               )
          INTO resolved_lineages,readable_current_members FROM resolved;
        IF readable_current_members IS DISTINCT FROM pg_catalog.jsonb_array_length(governance_snapshot->'sources') THEN
            RAISE EXCEPTION USING MESSAGE='build_selected_source_not_current';
        END IF;
        governance_snapshot := governance_snapshot || pg_catalog.jsonb_build_object('lineages',resolved_lineages);
        UPDATE kb_control.operation AS operation SET build_governance_snapshot=governance_snapshot
         WHERE operation.operation_ref=p_operation_ref AND operation.build_governance_snapshot IS NULL;
        PERFORM kb_control.read_build_governance_v1(p_operation_ref,read_observed_at);
        snapshot_chain := pg_catalog.sha256(
            pg_catalog.convert_to('knowledge_source_snapshot_chain_v1','UTF8')
            || pg_catalog.uuid_send(operation_row.space_ref)
        );
    ELSE
        governance_snapshot := operation_row.build_governance_snapshot;
    END IF;

    -- 捕获只读取本次确认的版本，后续分页仍按这些版本过滤，再从材料主键取窗口。
    -- 逐行摘要避免把完整材料目录聚合成大 JSON；来源关系由受理时的快照保存。
    FOR input_row IN
        SELECT catalog_row.*,
               policy.effective_at AS acl_effective_at,
               policy.expires_at AS acl_expires_at,
               policy.canonical_digest AS acl_canonical_digest
          FROM (
              SELECT (metadata.record ->> 'material_ref')::uuid AS material_ref,
                     (metadata.record ->> 'source_ref')::uuid AS source_ref,
                     (metadata.record ->> 'source_version_ref')::uuid
                          AS source_version_ref,
                     pg_catalog.decode(
                         metadata.record ->> 'source_version_digest_hex', 'hex'
                     ) AS source_version_digest,
                     (metadata.record ->> 'rights_effective_at')::timestamptz
                          AS rights_effective_at,
                     (metadata.record ->> 'rights_expires_at')::timestamptz
                          AS rights_expires_at,
                     (metadata.record ->> 'business_effective_at')::timestamptz
                          AS business_effective_at,
                     metadata.record ->> 'business_timezone' AS business_timezone,
                     metadata.record ->> 'source_label' AS source_label,
                     metadata.record ->> 'version_label' AS version_label,
                     metadata.record ->> 'citation_as_of_visibility'
                          AS citation_as_of_visibility,
                     metadata.record ->> 'classification_ref' AS classification_ref,
                     (metadata.record ->> 'canonical_document_ref')::uuid
                          AS canonical_document_ref,
                     metadata.record ->> 'content_object_ref' AS content_object_ref,
                     pg_catalog.decode(
                         metadata.record ->> 'canonical_digest_hex', 'hex'
                     ) AS canonical_digest,
                     pg_catalog.decode(
                         metadata.record ->> 'structural_inventory_digest_hex', 'hex'
                     ) AS structural_inventory_digest,
                     (metadata.record ->> 'canonical_size_bytes')::bigint
                          AS canonical_size_bytes,
                     metadata.record ->> 'material_kind' AS material_kind,
                     metadata.record ->> 'stable_locator_ref' AS stable_locator_ref,
                     pg_catalog.decode(
                         metadata.record ->> 'material_content_digest_hex', 'hex'
                     ) AS material_content_digest,
                     pg_catalog.decode(
                         metadata.record ->> 'material_derivation_digest_hex', 'hex'
                     ) AS material_derivation_digest,
                     metadata.record -> 'material_metadata' AS material_metadata,
                     (metadata.record ->> 'acl_policy_ref')::uuid AS acl_policy_ref,
                     (metadata.record ->> 'acl_policy_version')::bigint
                          AS acl_policy_version,
                     (metadata.record ->> 'binding_access_revision')::bigint
                          AS binding_access_revision,
                     (metadata.record ->> 'import_package_ref')::uuid
                          AS import_package_ref,
                     metadata.record ->> 'import_package_state' AS import_package_state
                FROM kb_catalog.query_evidence_metadata_v1 AS metadata
               WHERE metadata.space_ref = operation_row.space_ref
                 AND metadata.record_kind = 'build_input_material'
                 AND EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements(governance_review) AS selected(value)
                              WHERE selected.value->>'source_version_ref'=metadata.record->>'source_version_ref')
                 AND (
                     capture_mode
                     OR (
                         metadata.record ->> 'material_ref' IS NOT NULL
                         AND (
                             p_after_material_ref IS NULL
                             OR (metadata.record ->> 'material_ref')::uuid
                                >= p_after_material_ref
                         )
                     )
                 )
               ORDER BY (metadata.record ->> 'material_ref')::uuid NULLS FIRST
               LIMIT CASE
                   WHEN capture_mode THEN NULL
                   WHEN p_after_material_ref IS NULL THEN 256
                   ELSE 257
               END
          ) AS catalog_row
          LEFT JOIN kb_control.acl_policy AS policy
            ON (policy.space_ref, policy.acl_policy_ref, policy.policy_version)
             = (
                 operation_row.space_ref,
                 catalog_row.acl_policy_ref,
                 catalog_row.acl_policy_version
             )
         ORDER BY catalog_row.material_ref NULLS FIRST
    LOOP
        IF input_row.material_ref IS NULL
           OR input_row.source_ref IS NULL
           OR input_row.source_version_ref IS NULL
           OR input_row.source_version_digest IS NULL
           OR pg_catalog.octet_length(input_row.source_version_digest) <> 32
           OR input_row.rights_effective_at IS NULL
           OR input_row.business_timezone IS NULL
           OR input_row.business_timezone = ''
           OR input_row.source_label IS NULL
           OR input_row.source_label = ''
           OR input_row.version_label IS NULL
           OR input_row.version_label = ''
           OR input_row.citation_as_of_visibility IS NULL
           OR input_row.classification_ref IS NULL
           OR input_row.classification_ref = ''
           OR input_row.canonical_document_ref IS NULL
           OR input_row.content_object_ref IS NULL
           OR input_row.content_object_ref !~ '^sha256:[0-9a-f]{64}$'
           OR input_row.canonical_digest IS NULL
           OR pg_catalog.octet_length(input_row.canonical_digest) <> 32
           OR input_row.structural_inventory_digest IS NULL
           OR pg_catalog.octet_length(input_row.structural_inventory_digest) <> 32
           OR input_row.canonical_size_bytes IS NULL
           OR input_row.canonical_size_bytes <= 0
           OR input_row.material_kind NOT IN ('prose', 'table')
           OR input_row.stable_locator_ref IS NULL
           OR input_row.stable_locator_ref = ''
           OR input_row.material_content_digest IS NULL
           OR pg_catalog.octet_length(input_row.material_content_digest) <> 32
           OR input_row.material_derivation_digest IS NULL
           OR pg_catalog.octet_length(input_row.material_derivation_digest) <> 32
           OR pg_catalog.jsonb_typeof(input_row.material_metadata) IS DISTINCT FROM 'object'
           OR input_row.acl_policy_ref IS NULL
           OR input_row.acl_policy_version IS NULL
           OR input_row.acl_policy_version <= 0
           OR input_row.binding_access_revision IS NULL
           OR input_row.binding_access_revision <= 0
           OR input_row.binding_access_revision > (CASE WHEN capture_mode
               THEN (pg_catalog.convert_from(operation_row.build_request_canonical_bytes,'UTF8')::jsonb->>'expected_access_revision')::bigint
               ELSE (governance_snapshot->>'access_revision')::bigint END)
           OR input_row.acl_effective_at IS NULL
           OR input_row.acl_canonical_digest IS NULL
           OR pg_catalog.octet_length(input_row.acl_canonical_digest) <> 32
           OR input_row.import_package_ref IS NULL
           OR input_row.import_package_state IS DISTINCT FROM 'accepted' THEN
            RAISE EXCEPTION USING MESSAGE = 'build_input_catalog_incomplete';
        END IF;
        IF NOT (
            input_row.rights_effective_at <= operation_row.accepted_at
            AND (input_row.rights_expires_at IS NULL OR operation_row.accepted_at < input_row.rights_expires_at)
        ) OR input_row.acl_effective_at > operation_row.accepted_at
          OR (
              input_row.acl_expires_at IS NOT NULL
              AND operation_row.accepted_at >= input_row.acl_expires_at
          ) OR read_observed_at >= input_row.rights_expires_at
          OR (
              input_row.acl_expires_at IS NOT NULL
              AND read_observed_at >= input_row.acl_expires_at
          ) THEN
            RAISE EXCEPTION USING MESSAGE = 'build_input_material_time_disallowed';
        END IF;

        IF capture_mode THEN
            snapshot_chain := pg_catalog.sha256(
                snapshot_chain
                || pg_catalog.uuid_send(input_row.material_ref)
                || pg_catalog.uuid_send(input_row.source_ref)
                || pg_catalog.uuid_send(input_row.source_version_ref)
                || input_row.source_version_digest
                || pg_catalog.timestamptz_send(input_row.rights_effective_at)
                || COALESCE(pg_catalog.timestamptz_send(input_row.rights_expires_at),pg_catalog.decode('00','hex'))
                || CASE WHEN input_row.business_effective_at IS NULL
                        THEN pg_catalog.decode('00', 'hex')
                        ELSE pg_catalog.decode('01', 'hex')
                             || pg_catalog.timestamptz_send(input_row.business_effective_at)
                   END
                || pg_catalog.sha256(pg_catalog.convert_to(input_row.business_timezone, 'UTF8'))
                || pg_catalog.sha256(pg_catalog.convert_to(input_row.source_label, 'UTF8'))
                || pg_catalog.sha256(pg_catalog.convert_to(input_row.version_label, 'UTF8'))
                || pg_catalog.sha256(
                    pg_catalog.convert_to(input_row.citation_as_of_visibility, 'UTF8')
                   )
                || pg_catalog.sha256(pg_catalog.convert_to(input_row.classification_ref, 'UTF8'))
                || pg_catalog.uuid_send(input_row.canonical_document_ref)
                || pg_catalog.sha256(pg_catalog.convert_to(input_row.content_object_ref, 'UTF8'))
                || input_row.canonical_digest
                || input_row.structural_inventory_digest
                || pg_catalog.int8send(input_row.canonical_size_bytes)
                || pg_catalog.sha256(pg_catalog.convert_to(input_row.material_kind, 'UTF8'))
                || pg_catalog.sha256(pg_catalog.convert_to(input_row.stable_locator_ref, 'UTF8'))
                || input_row.material_content_digest
                || input_row.material_derivation_digest
                || pg_catalog.sha256(pg_catalog.jsonb_send(input_row.material_metadata))
                || pg_catalog.uuid_send(input_row.acl_policy_ref)
                || pg_catalog.int8send(input_row.acl_policy_version)
                || pg_catalog.int8send(input_row.binding_access_revision)
                || input_row.acl_canonical_digest
                || pg_catalog.timestamptz_send(input_row.acl_effective_at)
                || CASE WHEN input_row.acl_expires_at IS NULL
                        THEN pg_catalog.decode('00', 'hex')
                        ELSE pg_catalog.decode('01', 'hex')
                             || pg_catalog.timestamptz_send(input_row.acl_expires_at)
                   END
                || pg_catalog.uuid_send(input_row.import_package_ref)
            );
        END IF;
        snapshot_row_count := snapshot_row_count + 1;
        IF input_row.material_ref = p_after_material_ref THEN
            after_material_seen := true;
        END IF;
        IF bound_mode
           AND input_row.material_ref IS DISTINCT FROM p_after_material_ref THEN
            RETURN QUERY
            SELECT NULL::uuid, NULL::uuid, NULL::uuid, NULL::text, NULL::text,
                   NULL::uuid, NULL::timestamptz, NULL::uuid, NULL::bigint,
                   NULL::uuid, NULL::text, NULL::uuid,
                   NULL::timestamptz, NULL::timestamptz,
                   derived_source_snapshot_ref,
                   derived_build_input_digest,
                   version_row.built_access_revision,
                   operation_row.accepted_at,
                   bound_knowledge_version_ref,
                   input_row.material_ref,
                   input_row.source_ref,
                   input_row.source_version_ref,
                   input_row.source_version_digest,
                   input_row.rights_effective_at,
                   input_row.rights_expires_at,
                   input_row.business_effective_at,
                   input_row.business_timezone,
                   input_row.source_label,
                   input_row.version_label,
                   input_row.classification_ref,
                   input_row.canonical_document_ref,
                   input_row.content_object_ref,
                   input_row.canonical_digest,
                   input_row.canonical_size_bytes,
                   input_row.material_kind,
                   input_row.stable_locator_ref,
                   input_row.material_content_digest,
                   input_row.material_derivation_digest,
                   input_row.material_metadata,
                   input_row.acl_policy_ref,
                   input_row.acl_policy_version;
        END IF;
    END LOOP;
    IF snapshot_row_count = 0 THEN
        IF p_after_material_ref IS NOT NULL THEN
            RAISE EXCEPTION USING MESSAGE = 'build_input_after_material_ref_invalid';
        END IF;
        RAISE EXCEPTION USING MESSAGE = 'build_input_material_inventory_empty';
    END IF;
    IF NOT after_material_seen THEN
        RAISE EXCEPTION USING MESSAGE = 'build_input_after_material_ref_invalid';
    END IF;
    IF capture_mode THEN
        snapshot_chain := pg_catalog.sha256(
            snapshot_chain || pg_catalog.int8send(snapshot_row_count)
        );
        derived_source_snapshot_ref := 'sha256:' || pg_catalog.encode(snapshot_chain, 'hex');
        derived_build_input_digest := pg_catalog.sha256(
            pg_catalog.convert_to('knowledge_build_input_v4', 'UTF8')
            || snapshot_chain
            || pg_catalog.sha256(kb_catalog.canonical_json_v1(governance_snapshot-'access_revision'))
            || build_profile_digest
            || pg_catalog.sha256(kb_catalog.canonical_json_v1(
                pg_catalog.convert_from(operation_row.build_request_canonical_bytes, 'UTF8')::jsonb
                    -> 'payload'
            ))
        );
    END IF;

    IF capture_mode THEN
        -- 管理函数只消费完整快照身份；目录材料已在上方全部验证，无需再返回一页并重读目录。
        source_snapshot_ref := derived_source_snapshot_ref;
        build_input_digest := derived_build_input_digest;
        built_access_revision := registry_row.access_revision;
        operation_accepted_at := operation_row.accepted_at;
        input_knowledge_version_ref := NULL;
        RETURN NEXT;
    END IF;
    PERFORM pg_catalog.set_config(
        'kb_control.space_ref', COALESCE(previous_space_setting, ''), true
    );
    space_setting_changed := false;
EXCEPTION
    WHEN OTHERS THEN
        IF space_setting_changed THEN
            PERFORM pg_catalog.set_config(
                'kb_control.space_ref', COALESCE(previous_space_setting, ''), true
            );
        END IF;
        RAISE;
END;
$_$;


ALTER FUNCTION kb_control.claim_build_attempt(p_action_code text, p_operation_ref uuid, p_space_ref uuid, p_attempt_ref uuid, p_worker_start_ref uuid, p_heartbeat_boottime_ns bigint, p_after_material_ref uuid) OWNER TO kb_control_owner;

--
-- Name: claim_import_package(uuid, uuid, bytea, bytea, bytea, uuid, timestamp with time zone, uuid); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.finish_expired_import_v1(p_ref uuid) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $$
    UPDATE kb_control.operation SET state='failed_retryable',
           result_digest=kb_control.import_failure_digest_v1(request_digest,'failed_retryable',
               'import_processing_claim_expired',import_diagnostics),
           failure_code='import_processing_claim_expired',completed_at=pg_catalog.clock_timestamp()
     WHERE operation_ref=p_ref AND command_type='import_package.accept.v1' AND state='running';
    DELETE FROM kb_control.import_cleanup_wait w USING kb_control.operation op WHERE w.operation_ref=p_ref
       AND op.operation_ref=w.operation_ref AND op.state='failed_retryable';
$$;
ALTER FUNCTION kb_control.finish_expired_import_v1(uuid) OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.finish_expired_import_v1(uuid) FROM PUBLIC;

-- 工作台重启后按原受理顺序领取空余名额。包租约到期时逐一终结原操作。
CREATE FUNCTION kb_control.next_workbench_imports_v1() RETURNS SETOF uuid
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE expired uuid; available integer;
BEGIN
    PERFORM pg_catalog.pg_advisory_xact_lock_shared(1230263115, 1112944691);
    IF kb_control.backup_member_freeze_active_v1() THEN RETURN; END IF;
    FOR expired IN SELECT terminal_operation_ref FROM kb_catalog.expire_import_claim_v1() LOOP
        PERFORM kb_control.finish_expired_import_v1(expired);
    END LOOP;
    available := kb_catalog.available_import_slots_v1();
    IF available = 0 THEN RETURN; END IF;
    -- 空间关闭时治理任务可先清除包。此时原操作已不能提交，队列应释放原上传。
    WITH closed AS (UPDATE kb_control.operation op SET state='failed_terminal', failure_code='import_package_space_not_writable',
           result_digest=pg_catalog.sha256(op.request_digest || pg_catalog.convert_to(
               '|operation_failure_v1|failed_terminal|import_package_space_not_writable','UTF8')),
           completed_at=pg_catalog.clock_timestamp()
      FROM kb_control.space_registry space
     WHERE op.space_ref=space.space_ref AND space.state IN ('closing','closed')
       AND op.command_type='import_package.accept.v1' AND op.state IN ('accepted','running')
       AND op.accepted_authority#>>'{actor,identity_source}'='workbench' RETURNING op.operation_ref)
    DELETE FROM kb_control.import_cleanup_wait waiting USING closed WHERE waiting.operation_ref=closed.operation_ref;
    RETURN QUERY SELECT op.operation_ref FROM kb_control.operation op JOIN kb_control.space_registry space
                ON space.space_ref=op.space_ref AND space.state='active' AND space.pending_access_revision IS NULL
             LEFT JOIN kb_control.import_cleanup_wait blocked ON blocked.operation_ref=op.operation_ref
             WHERE op.command_type='import_package.accept.v1' AND op.state='accepted'
               AND op.accepted_authority#>>'{actor,identity_source}'='workbench'
               AND NOT kb_control.space_cleanup_claimed_v1(op.space_ref)
               AND kb_control.pending_cas_cleanup_v1(op.space_ref,blocked.object_digests) IS NULL
             ORDER BY op.accepted_at, op.operation_ref LIMIT available;
END;
$$;
ALTER FUNCTION kb_control.next_workbench_imports_v1() OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.next_workbench_imports_v1() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.next_workbench_imports_v1() TO kb_control_service;

-- 只验证指定修订区间中每次推进的归属，受理仍按最新修订进行原子比较。
CREATE FUNCTION kb_control.import_batch_owns_revisions_v1(p_space uuid, p_base bigint, p_current bigint, p_siblings uuid[])
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    WITH RECURSIVE batch AS (
        SELECT op.operation_ref, op.accepted_authority->'actor' AS actor FROM kb_control.operation op
         WHERE op.space_ref=p_space AND op.command_type='import_package.accept.v1' AND op.operation_ref=ANY(p_siblings)
        UNION
        SELECT retry.operation_ref, batch.actor FROM batch JOIN kb_control.operation retry
          ON retry.import_retry_previous_operation_ref=batch.operation_ref
         WHERE retry.space_ref=p_space AND retry.command_type='import_package.accept.v1'
           AND retry.accepted_authority->'actor'=batch.actor
    )
    SELECT p_current > p_base AND count(DISTINCT access_revision)=p_current-p_base
       AND coalesce(bool_and((change_type='import_package_accepted' AND operation_ref IN
           (SELECT batch.operation_ref FROM batch)) IS TRUE),false)
      FROM kb_control.access_change
     WHERE space_ref=p_space AND access_revision>p_base AND access_revision<=p_current;
$$;
ALTER FUNCTION kb_control.import_batch_owns_revisions_v1(uuid,bigint,bigint,uuid[]) OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.import_batch_owns_revisions_v1(uuid,bigint,bigint,uuid[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.import_batch_owns_revisions_v1(uuid,bigint,bigint,uuid[]) TO kb_control_service;

CREATE FUNCTION kb_control.claim_import_package(p_space_ref uuid, p_import_package_ref uuid, p_manifest_canonical_bytes bytea, p_manifest_digest_input_canonical_bytes bytea, p_manifest_digest bytea, p_processing_claim_ref uuid, p_processing_claim_expires_at timestamp with time zone, p_processing_operation_ref uuid) RETURNS SETOF kb_catalog.import_package
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
    package_row kb_catalog.import_package%ROWTYPE;
    claimed_package kb_catalog.import_package%ROWTYPE;
    manifest_document jsonb;
    digest_input_document jsonb;
    operation_accepted_at timestamptz;
    operation_manifest_digest bytea;
    operation_retry_previous_ref uuid;
    operation_authority jsonb;
    retry_validated boolean := false;
    manifest_validation_error text;
    cleanup_digests text[];
BEGIN
    PERFORM pg_catalog.pg_advisory_xact_lock_shared(1230263115, 1112944691);
    IF EXISTS (
        SELECT 1 FROM kb_control.backup_set AS active_backup
         WHERE active_backup.state = 'creating'
           AND NOT EXISTS (
               SELECT 1 FROM kb_control.outbox AS release_task
                WHERE release_task.operation_ref = active_backup.created_operation_ref
                  AND release_task.task_type = 'kb-backup-once'
           )
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'backup_member_freeze_active';
    END IF;
    -- 在同一个空间锁内重验排队资格，刚刚领取的清理义务让工作台导入保留原受理身份。
    PERFORM 1 FROM kb_control.space_registry WHERE space_ref=p_space_ref FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='governed_deletion_space_missing'; END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock(1230263115, 1229869908);
    SELECT operation.accepted_at, operation.import_manifest_digest, operation.import_retry_previous_operation_ref,
           operation.accepted_authority
      INTO operation_accepted_at, operation_manifest_digest, operation_retry_previous_ref, operation_authority
      FROM kb_control.operation AS operation
     WHERE operation.operation_ref = p_processing_operation_ref
       AND operation.space_ref = p_space_ref
       AND operation.command_type = 'import_package.accept.v1'
       AND operation.state = 'accepted'
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_operation_missing';
    END IF;
    IF pg_catalog.octet_length(p_manifest_digest) IS DISTINCT FROM 32
       OR operation_manifest_digest IS DISTINCT FROM p_manifest_digest
       OR pg_catalog.sha256(p_manifest_digest_input_canonical_bytes)
          IS DISTINCT FROM operation_manifest_digest THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_manifest_digest_conflict';
    END IF;
    IF operation_authority#>>'{actor,identity_source}'='workbench' THEN
        IF NOT EXISTS (SELECT 1 FROM kb_control.next_workbench_imports_v1() AS ready(operation_ref)
                       WHERE ready.operation_ref=p_processing_operation_ref) THEN RETURN; END IF;
    ELSIF kb_control.space_cleanup_claimed_v1(p_space_ref) THEN
        RAISE EXCEPTION USING MESSAGE='governed_deletion_writer_excluded';
    END IF;
    UPDATE kb_control.operation AS operation
       SET state = 'running'
     WHERE operation.operation_ref = p_processing_operation_ref
       AND operation.space_ref = p_space_ref
       AND operation.command_type = 'import_package.accept.v1'
       AND operation.state = 'accepted';
    IF NOT FOUND THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_operation_claim_conflict';
    END IF;
    -- 只有已绑定摘要输入的确定性清单错误才在本函数内标记为不可重试失败。该嵌套块让潜在的
    -- package/catalog 写入在 handler 前先回滚；身份、权限、到期处理记录与 busy 错误继续抛出。
    BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM kb_control.space_registry AS registry
         WHERE registry.space_ref = p_space_ref
           AND registry.state = 'active'
           AND registry.pending_access_revision IS NULL
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_space_not_writable';
    END IF;
    BEGIN
        manifest_document := pg_catalog.convert_from(p_manifest_canonical_bytes, 'UTF8')::jsonb;
        digest_input_document := pg_catalog.convert_from(p_manifest_digest_input_canonical_bytes,'UTF8')::jsonb;
    EXCEPTION
        WHEN OTHERS THEN
            RAISE EXCEPTION USING MESSAGE = 'import_manifest_canonical_bytes_invalid';
    END;
    IF operation_authority IS NOT NULL AND (
        manifest_document->>'producer_identity_source' IS DISTINCT FROM operation_authority#>>'{actor,identity_source}'
        OR manifest_document->>'producer_ref' IS DISTINCT FROM operation_authority#>>'{actor,user_account_ref}'
    ) THEN
        RAISE EXCEPTION USING MESSAGE='import_manifest_producer_conflict';
    END IF;
    -- 解析前检查既有资料归属；完成提交仍重查，防止解析期间出现并发来源。
    PERFORM kb_catalog.require_import_source_ownership_v1(p_space_ref,manifest_document,
        (SELECT audience_kind FROM kb_control.space_registry WHERE space_ref=p_space_ref),operation_authority);
    IF operation_authority->>'role'='member'
       AND EXISTS(SELECT 1 FROM pg_catalog.jsonb_array_elements(manifest_document->'acl_policies') policy
           WHERE policy->>'policy_kind' IS DISTINCT FROM 'restricted'
              OR policy->'allow' IS DISTINCT FROM pg_catalog.jsonb_build_object(
                  'user_account_refs',pg_catalog.jsonb_build_array(pg_catalog.jsonb_build_object(
                      'identity_source',operation_authority#>>'{actor,identity_source}',
                      'ref',operation_authority#>>'{actor,user_account_ref}')),
                  'department_refs','[]'::jsonb,'position_refs','[]'::jsonb)
              OR policy->'deny' IS DISTINCT FROM pg_catalog.jsonb_build_object(
                  'user_account_refs','[]'::jsonb,'department_refs','[]'::jsonb,'position_refs','[]'::jsonb)) THEN
        RAISE EXCEPTION USING MESSAGE='import_initial_access_invalid';
    END IF;
    BEGIN
        IF (manifest_document ->> 'produced_at')::timestamptz > operation_accepted_at THEN
            RAISE EXCEPTION USING MESSAGE = 'import_manifest_produced_after_operation';
        END IF;
    EXCEPTION
        WHEN invalid_text_representation OR invalid_datetime_format OR datetime_field_overflow THEN
            RAISE EXCEPTION USING MESSAGE = 'import_manifest_produced_at_invalid';
    END;
    IF operation_authority#>>'{actor,identity_source}'='workbench'
       AND pg_catalog.jsonb_typeof(manifest_document->'objects')='array'
       AND pg_catalog.jsonb_typeof(digest_input_document)='object' AND NOT digest_input_document ? 'manifest_digest'
       AND manifest_document=(digest_input_document || pg_catalog.jsonb_build_object(
            'manifest_digest','sha256:' || pg_catalog.encode(p_manifest_digest,'hex'))) THEN
        cleanup_digests:=kb_control.pending_cas_cleanup_v1(p_space_ref,ARRAY(
            SELECT value->>'sha256' FROM pg_catalog.jsonb_array_elements(manifest_document->'objects')));
        IF cleanup_digests IS NOT NULL THEN
            -- 原文件摘要在解析前已知。保留原操作，释放领取名额，清理完成后由原队列继续。
            INSERT INTO kb_control.import_cleanup_wait VALUES(p_processing_operation_ref,cleanup_digests)
              ON CONFLICT (operation_ref) DO UPDATE SET object_digests=EXCLUDED.object_digests;
            UPDATE kb_control.operation SET state='accepted' WHERE operation_ref=p_processing_operation_ref;
            RETURN;
        END IF;
    END IF;
    FOR package_row IN
        SELECT * FROM kb_catalog.begin_import_package_processing(
            p_space_ref, p_import_package_ref, p_manifest_canonical_bytes,
            p_manifest_digest_input_canonical_bytes, p_manifest_digest,
            p_processing_claim_ref, p_processing_claim_expires_at,
            p_processing_operation_ref
        )
    LOOP
        IF package_row.state = 'failed_retryable'
           AND package_row.terminal_operation_ref IS DISTINCT FROM operation_retry_previous_ref
           AND package_row.terminal_operation_ref IS NOT NULL
           AND package_row.terminal_failure_codes
               = ARRAY['import_processing_claim_expired']::text[] THEN
            PERFORM kb_control.finish_expired_import_v1(package_row.terminal_operation_ref);
        ELSIF package_row.state='failed_retryable'
           AND package_row.space_ref=p_space_ref AND package_row.import_package_ref=p_import_package_ref THEN
            IF package_row.terminal_operation_ref IS DISTINCT FROM operation_retry_previous_ref THEN
                RAISE EXCEPTION USING MESSAGE='import_retry_previous_operation_conflict';
            END IF;
            PERFORM 1 FROM kb_control.operation AS previous_operation
             WHERE previous_operation.operation_ref=operation_retry_previous_ref
               AND previous_operation.operation_ref<>p_processing_operation_ref
               AND previous_operation.space_ref=p_space_ref
               AND previous_operation.command_type='import_package.accept.v1'
               AND previous_operation.state='failed_retryable'
               AND previous_operation.import_manifest_digest=p_manifest_digest
               AND previous_operation.completed_at IS NOT NULL
               AND previous_operation.failure_code=package_row.terminal_failure_codes[1]
               AND previous_operation.result_digest=kb_control.import_failure_digest_v1(previous_operation.request_digest,
                   previous_operation.state,previous_operation.failure_code,previous_operation.import_diagnostics)
             FOR UPDATE;
            IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='import_retry_previous_operation_invalid'; END IF;
            retry_validated:=true;
        ELSIF package_row.space_ref = p_space_ref
           AND package_row.import_package_ref = p_import_package_ref
           AND package_row.state = 'processing' THEN
            claimed_package := package_row;
        ELSE
            RAISE EXCEPTION USING MESSAGE = 'import_claim_result_invalid';
        END IF;
    END LOOP;
    IF operation_retry_previous_ref IS NOT NULL AND NOT retry_validated THEN
        RAISE EXCEPTION USING MESSAGE='import_retry_original_package_missing';
    END IF;
    EXCEPTION
        WHEN SQLSTATE 'P0001' THEN
            GET STACKED DIAGNOSTICS manifest_validation_error = MESSAGE_TEXT;
            IF manifest_validation_error = ANY (ARRAY[
                'import_manifest_produced_after_operation',
                'import_manifest_producer_conflict',
                'import_source_owner_conflict',
                'import_initial_access_invalid',
                'import_manifest_produced_at_invalid',
                'import_manifest_canonical_bytes_invalid',
                'import_manifest_digest_input_mismatch',
                'import_manifest_fields_invalid',
                'import_manifest_collection_type_invalid',
                'import_manifest_envelope_mismatch',
                'import_manifest_scalar_type_invalid',
                'import_manifest_capacity_invalid',
                'import_manifest_object_fields_invalid',
                'import_manifest_object_identity_invalid'
            ]::text[]) THEN
                UPDATE kb_control.operation AS operation
                   SET state = 'failed_terminal',
                       result_digest = pg_catalog.sha256(
                           operation.request_digest || pg_catalog.convert_to(
                               '|operation_failure_v1|failed_terminal|'
                               || 'import_manifest_validation_failed',
                               'UTF8'
                           )
                       ),
                       failure_code = 'import_manifest_validation_failed',
                       completed_at = pg_catalog.clock_timestamp()
                 WHERE operation.operation_ref = p_processing_operation_ref
                   AND operation.space_ref = p_space_ref
                   AND operation.command_type = 'import_package.accept.v1'
                   AND operation.state = 'running';
                IF NOT FOUND THEN
                    RAISE EXCEPTION USING MESSAGE = 'import_manifest_terminal_state_conflict';
                END IF;
                RETURN;
            END IF;
            RAISE;
    END;
    IF claimed_package.space_ref IS NULL THEN
        -- 宿主容量已满或同一包已被领取，外部操作保留既有的可重试结果。
        UPDATE kb_control.operation AS operation
           SET state = 'failed_retryable',
               result_digest = pg_catalog.sha256(
                   operation.request_digest
                   || pg_catalog.convert_to(
                       '|operation_failure_v1|failed_retryable|import_package_processing_inbox_busy', 'UTF8'
                   )
               ),
               failure_code = 'import_package_processing_inbox_busy',
               completed_at = pg_catalog.clock_timestamp()
         WHERE operation.operation_ref = p_processing_operation_ref
           AND operation.command_type = 'import_package.accept.v1'
           AND operation.state = 'running';
        RETURN;
    END IF;
    DELETE FROM kb_control.import_cleanup_wait WHERE operation_ref=p_processing_operation_ref;
    RETURN NEXT claimed_package;
    RETURN;
END;
$$;


ALTER FUNCTION kb_control.claim_import_package(p_space_ref uuid, p_import_package_ref uuid, p_manifest_canonical_bytes bytea, p_manifest_digest_input_canonical_bytes bytea, p_manifest_digest bytea, p_processing_claim_ref uuid, p_processing_claim_expires_at timestamp with time zone, p_processing_operation_ref uuid) OWNER TO kb_control_owner;

--
