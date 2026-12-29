
-- 知识库管理命令的受理与事务处理，以及来源恢复资格、构建治理快照的核验。

-- 恢复资格由当前目录、永久删除义务与材料 ACL 共同决定；不恢复回收前的授权快照。
CREATE FUNCTION kb_control.source_restore_reason_v1(
    p_space_ref uuid,p_source_ref uuid,p_observed_at timestamptz,p_authority jsonb
)
RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE current_version_ref uuid; reason text;
BEGIN
    PERFORM kb_control.require_management_access_context_v1(
        p_authority,p_space_ref,'source.restore.v1',pg_catalog.jsonb_build_object('source_ref',p_source_ref));
    SELECT CASE WHEN registry.pending_access_revision IS NOT NULL OR registry.state='closed'
        THEN 'space_access_revision_conflict' WHEN registry.state<>'active'
        THEN 'space_state_disallows_command' ELSE NULL END INTO reason
      FROM kb_control.space_registry registry WHERE registry.space_ref=p_space_ref;
    IF NOT FOUND THEN RETURN 'space_access_revision_conflict'; END IF;
    IF reason IS NOT NULL THEN RETURN reason; END IF;
    IF EXISTS (
        SELECT 1 FROM kb_control.deletion_obligation obligation
         WHERE obligation.space_ref=p_space_ref AND obligation.trigger_object_kind='source_lineage'
           AND obligation.trigger_object_ref=p_source_ref::text
    ) THEN RETURN 'source_permanent_deletion_started'; END IF;
    SELECT (source.record->>'current_source_version_ref')::uuid INTO current_version_ref
      FROM kb_catalog.query_evidence_metadata_v1 source
     WHERE source.space_ref=p_space_ref AND source.record_kind='source' AND source.record_ref=p_source_ref::text;
    reason:=kb_catalog.source_restore_reason_v1(p_space_ref,p_source_ref,current_version_ref,p_observed_at);
    IF reason IS NOT NULL THEN RETURN reason; END IF;
    IF EXISTS (
        SELECT 1 FROM kb_catalog.query_evidence_metadata_v1 material
        LEFT JOIN kb_catalog.query_evidence_metadata_v1 binding
          ON binding.space_ref=p_space_ref AND binding.record_kind='material_acl_binding'
         AND binding.record_ref=material.record_ref
        LEFT JOIN kb_control.acl_policy policy
          ON policy.space_ref=p_space_ref AND policy.acl_policy_ref::text=binding.record->>'acl_policy_ref'
         AND policy.policy_version::text=binding.record->>'acl_policy_version'
        WHERE material.space_ref=p_space_ref AND material.record_kind='material'
          AND material.record->>'source_version_ref'=current_version_ref::text
          AND (policy.acl_policy_ref IS NULL OR policy.effective_at>p_observed_at OR policy.expires_at<=p_observed_at)
    ) THEN RETURN 'source_restore_acl_unavailable'; END IF;
    RETURN NULL;
EXCEPTION WHEN raise_exception THEN
    IF SQLERRM='management_access_denied' THEN RETURN SQLERRM; END IF;
    RAISE;
END;
$$;
ALTER FUNCTION kb_control.source_restore_reason_v1(uuid,uuid,timestamptz,jsonb) OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.source_restore_reason_v1(uuid,uuid,timestamptz,jsonb) FROM PUBLIC;

-- 构建保存受理时已确认的来源关系；后续读取只核这些资料，不重新选取整个空间。
CREATE FUNCTION kb_control.read_build_governance_v1(p_operation_ref uuid, p_observed_at timestamptz) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    operation_row kb_control.operation%ROWTYPE;
    snapshot jsonb;
    old_scope text := pg_catalog.current_setting('kb_control.space_ref',true);
BEGIN
    SELECT operation.* INTO STRICT operation_row FROM kb_control.operation AS operation
     WHERE operation.operation_ref=p_operation_ref AND operation.command_type='knowledge_version.build.v1';
    snapshot := operation_row.build_governance_snapshot;
    IF p_observed_at IS NULL OR NOT pg_catalog.isfinite(p_observed_at)
       OR pg_catalog.jsonb_typeof(snapshot->'sources') IS DISTINCT FROM 'array'
       OR pg_catalog.jsonb_array_length(snapshot->'sources')=0
       OR pg_catalog.jsonb_typeof(snapshot->'lineages') IS DISTINCT FROM 'array'
       OR (snapshot->>'access_revision')::bigint IS NULL THEN
        RAISE EXCEPTION USING MESSAGE='build_governance_snapshot_missing';
    END IF;
    PERFORM pg_catalog.set_config('kb_control.space_ref',operation_row.space_ref::text,true);
    IF EXISTS (
        WITH frozen AS MATERIALIZED (
            SELECT * FROM pg_catalog.jsonb_to_recordset(snapshot->'sources') AS item(
                source_version_ref uuid, source_ref uuid, source_version_digest_hex text, rights_expires_at timestamptz)
        )
        SELECT 1 FROM frozen
          LEFT JOIN kb_catalog.read_build_material_rights_v1(
              operation_row.space_ref, ARRAY(SELECT source_version_ref FROM frozen)
          ) AS material ON material.source_version_ref=frozen.source_version_ref
          LEFT JOIN kb_control.acl_policy AS policy ON policy.space_ref=operation_row.space_ref
           AND policy.acl_policy_ref=material.acl_policy_ref AND policy.policy_version=material.acl_policy_version
         WHERE material.material_ref IS NULL OR material.source_ref IS DISTINCT FROM frozen.source_ref
            OR pg_catalog.encode(material.source_version_digest,'hex') IS DISTINCT FROM frozen.source_version_digest_hex
            OR material.rights_expires_at IS DISTINCT FROM frozen.rights_expires_at
            OR (material.rights_effective_at<=p_observed_at AND
                (material.rights_expires_at IS NULL OR p_observed_at<material.rights_expires_at)) IS DISTINCT FROM true
            OR material.binding_access_revision>(snapshot->>'access_revision')::bigint
            OR policy.acl_policy_ref IS NULL OR policy.effective_at>p_observed_at
            OR (policy.expires_at IS NOT NULL AND policy.expires_at<=p_observed_at)
    ) THEN
        RAISE EXCEPTION USING MESSAGE='build_selected_source_changed';
    END IF;
    PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(old_scope,''),true);
    RETURN snapshot;
EXCEPTION WHEN OTHERS THEN
    PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(old_scope,''),true);
    RAISE;
END;
$$;
ALTER FUNCTION kb_control.read_build_governance_v1(uuid,timestamptz) OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.read_build_governance_v1(uuid,timestamptz) FROM PUBLIC;

CREATE FUNCTION kb_control.apply_administrative_command_v1(p_action_code text, p_operation_ref uuid, p_space_ref uuid, p_command_type text, p_request_digest bytea, p_caller_uid bigint, p_expected_access_revision bigint, p_payload jsonb, p_verified_internal_context jsonb, p_space_inventory_canonical_bytes bytea, p_source_inventory_canonical_bytes bytea, p_artifact_inventory_canonical_bytes bytea, p_build_request_canonical_bytes bytea DEFAULT NULL::bytea, p_vector_profile_digest bytea DEFAULT NULL::bytea, p_authority jsonb DEFAULT NULL::jsonb, p_model_binding jsonb DEFAULT NULL::jsonb) RETURNS TABLE(operation_ref uuid, state text, result_digest bytea, failure_code text, accepted_at timestamp with time zone, completed_at timestamp with time zone, captured_backup_set_ref uuid, inventory_captured_at timestamp with time zone, inventory_content_pin_deadline timestamp with time zone, captured_space_inventory jsonb, captured_source_inventory jsonb)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $_$
DECLARE
    call_space_setting text := pg_catalog.current_setting('kb_control.space_ref',true);
    retry_package kb_catalog.import_package%ROWTYPE;
    retry_previous_ref uuid;
    existing_backup kb_control.backup_set%ROWTYPE;
    existing_operation_type text;
    space_inventory jsonb;
    source_inventory jsonb;
    backup_space_members jsonb;
    backup_space record;
    previous_space_setting text;
    backup_space_setting_changed boolean := false;
    pin_deadline timestamptz;
    existing_digest bytea;
    existing_command_type text;
    existing_space_ref uuid;
    existing_manifest_digest bytea;
    incoming_manifest_digest bytea;
    command_space_ref uuid;
    locked_space_state text;
    locked_active_version_ref uuid;
    locked_use_context text;
    locked_access_revision bigint;
    accepted_time timestamptz;
    build_started_at timestamptz;
    generated_version_ref uuid;
    generated_attempt_ref uuid;
    generated_writer_ref uuid;
    generated_source_snapshot_ref text;
    generated_build_input_digest bytea;
    selected_reuse_base jsonb;
    publication_build boolean;
    generated_backup_set_ref uuid;
    generated_recovery_check_ref uuid;
    generated_isolated_target_ref text;
    generated_obligation_ref uuid;
    generated_outbox_ref uuid;
    payload_keys text[];
    expected_payload_keys text[];
    internal_context_keys text[];
    space_inventory_document jsonb;
    source_inventory_document jsonb;
    artifact_inventory_document jsonb;
    expected_source_inventory_document jsonb;
    captured_time timestamptz;
    content_pin_deadline timestamptz;
    space_inventory_digest bytea;
    source_inventory_digest bytea;
    artifact_inventory_digest bytea;
    next_access_revision bigint;
    change_ref uuid;
    change_type text;
    change_object_kind text;
    change_object_ref text;
    change_record jsonb;
    change_details jsonb;
    recycled_source kb_catalog.source%ROWTYPE;
    restore_reason text;
    current_usage_rule jsonb;
    current_usage_rule_revision bigint;
    change_bytes bytea;
    change_digest bytea;
    deletion_due_at timestamptz;
    deletion_trigger_kind text;
    deletion_trigger_ref text;
    deletion_target record;
    target_attempt kb_control.build_attempt%ROWTYPE;
    target_version kb_control.knowledge_version%ROWTYPE;
    target_source_version_ref uuid;
    old_binding kb_catalog.material_acl_binding%ROWTYPE;
    old_policy kb_control.acl_policy%ROWTYPE;
    new_policy kb_control.acl_policy%ROWTYPE;
    permission_reduction boolean;
    restore_server_context jsonb;
    access_repository_snapshot_ref text;
    selected_backup kb_control.backup_set%ROWTYPE;
    inventory_shape_invalid boolean;
    from_space_rule boolean:=COALESCE(p_authority ? 'rule_operation_ref',false);
BEGIN
    -- 安全视图按显式参数读取，不能依赖前一次管理查询遗留的会话设置。
    PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(p_space_ref::text,''),true);
    IF p_action_code='apply_command' THEN
        PERFORM kb_control.lock_publication_child_v1(p_operation_ref,p_request_digest,p_authority);
    END IF;
    IF from_space_rule AND (p_action_code IS DISTINCT FROM 'apply_command'
       OR p_command_type NOT IN ('source.rights.confirm.v1','knowledge_version.build.v1','knowledge_version.activate.v1')
       OR p_authority->>'space_ref' IS DISTINCT FROM p_space_ref::text
       OR sha256(kb_catalog.canonical_json_v1(jsonb_build_object('schema_version',1,'operation_ref',p_operation_ref,
          'space_ref',p_space_ref,'command_type',p_command_type,'expected_access_revision',p_expected_access_revision::text,
          'payload',p_payload))) IS DISTINCT FROM p_request_digest)
    THEN RAISE EXCEPTION USING MESSAGE='management_access_denied'; END IF;
    IF p_vector_profile_digest IS NOT NULL AND (pg_catalog.octet_length(p_vector_profile_digest)<>32
       OR p_action_code<>'apply_command' OR p_command_type<>'knowledge_version.build.v1') THEN
        RAISE EXCEPTION USING MESSAGE='build_reuse_profile_invalid';
    END IF;
    IF p_build_request_canonical_bytes IS NOT NULL AND (p_action_code IS DISTINCT FROM 'apply_command' OR p_command_type IS DISTINCT FROM 'knowledge_version.build.v1') THEN
        RAISE EXCEPTION USING MESSAGE = 'build_request_command_scope_invalid';
    END IF;
    IF p_action_code = 'capture_backup_inventory' THEN
        IF p_space_ref IS NOT NULL
           OR p_command_type IS NOT NULL
           OR p_request_digest IS NOT NULL
           OR p_caller_uid IS NOT NULL
           OR p_expected_access_revision IS NOT NULL
           OR p_payload IS NOT NULL
           OR p_verified_internal_context IS NOT NULL
           OR p_space_inventory_canonical_bytes IS NOT NULL
           OR p_source_inventory_canonical_bytes IS NOT NULL
           OR p_artifact_inventory_canonical_bytes IS NOT NULL THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_capture_action_fields_invalid';
        END IF;
    IF p_operation_ref IS NULL
       OR pg_catalog.get_byte(pg_catalog.uuid_send(p_operation_ref), 6) >> 4 IS DISTINCT FROM 7
       OR pg_catalog.get_byte(pg_catalog.uuid_send(p_operation_ref), 8) >> 6 IS DISTINCT FROM 2 THEN
        RAISE EXCEPTION USING MESSAGE = 'backup_capture_operation_ref_invalid';
    END IF;
    IF pg_catalog.current_setting('transaction_isolation') IS DISTINCT FROM 'serializable' THEN
        RAISE EXCEPTION USING MESSAGE = 'backup_capture_requires_serializable_transaction';
    END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock(1230263115, 1112944691);

    SELECT backup.* INTO existing_backup
      FROM kb_control.backup_set AS backup
     WHERE backup.created_operation_ref = p_operation_ref
     FOR SHARE;
    IF FOUND THEN
        RETURN QUERY SELECT
            NULL::uuid, NULL::text, NULL::bytea, NULL::text,
            NULL::timestamptz, NULL::timestamptz,
            existing_backup.backup_set_ref,
            existing_backup.created_at,
            existing_backup.content_pin_deadline,
            pg_catalog.convert_from(
                existing_backup.space_inventory_canonical_bytes, 'UTF8'
            )::jsonb,
            pg_catalog.convert_from(
                existing_backup.source_inventory_canonical_bytes, 'UTF8'
            )::jsonb;
        PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(call_space_setting,''),true);
        RETURN;
    END IF;

    SELECT operation.command_type INTO existing_operation_type
      FROM kb_control.operation AS operation
     WHERE operation.operation_ref = p_operation_ref
     FOR SHARE;
    IF FOUND AND existing_operation_type IS DISTINCT FROM 'backup.create.v1' THEN
        RAISE EXCEPTION USING MESSAGE = 'backup_capture_operation_type_conflict';
    END IF;

    IF EXISTS (SELECT 1 FROM kb_control.deletion_obligation AS own
                WHERE own.state='running'
                  AND own.trigger_object_kind IN ('space','source_lineage','source_version','knowledge_version')
                  AND own.target_kind IN ('source_cas','canonical_content','evidence_content','qdrant_collection','postgres_relation')) THEN
        RAISE EXCEPTION USING MESSAGE='backup_capture_governed_deletion_running';
    END IF;
    generated_backup_set_ref := pg_catalog.uuidv7();
    captured_time := pg_catalog.clock_timestamp();
    SELECT LEAST(
               captured_time + interval '4 hours',
               COALESCE(pg_catalog.min(obligation.due_at), captured_time + interval '4 hours')
           )
      INTO pin_deadline
      FROM kb_control.deletion_obligation AS obligation
     WHERE obligation.state IN ('pending', 'running', 'failed');
    IF pin_deadline <= captured_time THEN
        RAISE EXCEPTION USING MESSAGE = 'backup_capture_member_deletion_due';
    END IF;

    SELECT pg_catalog.jsonb_build_object(
               'schema_version', 1,
               'backup_set_ref', generated_backup_set_ref,
               'captured_at', captured_time,
               'members', COALESCE(
                   pg_catalog.jsonb_agg(
                       pg_catalog.jsonb_build_object(
                           'space_ref', registry.space_ref,
                           'access_revision', registry.access_revision,
                           'active_knowledge_version_ref', registry.active_knowledge_version_ref,
                            'qdrant_snapshot_ref', CASE
                                WHEN registry.active_knowledge_version_ref IS NULL THEN NULL
                                ELSE pg_catalog.uuidv7()::text
                            END
                       ) ORDER BY registry.space_ref
                   ) FILTER (WHERE registry.space_ref IS NOT NULL),
                   '[]'::jsonb
               )
           )
      INTO space_inventory
      FROM kb_control.space_registry AS registry
     WHERE registry.state = 'active'
       AND registry.pending_access_revision IS NULL;

    source_inventory := pg_catalog.jsonb_build_object(
        'schema_version', 1,
        'backup_set_ref', generated_backup_set_ref,
        'captured_at', captured_time,
        'members', '[]'::jsonb
    );
    previous_space_setting := pg_catalog.current_setting('kb_control.space_ref', true);
    FOR backup_space IN
        SELECT registry.space_ref
          FROM kb_control.space_registry AS registry
         WHERE registry.state = 'active'
           AND registry.pending_access_revision IS NULL
         ORDER BY registry.space_ref
    LOOP
        PERFORM pg_catalog.set_config(
            'kb_control.space_ref', backup_space.space_ref::text, true
        );
        backup_space_setting_changed := true;
        IF EXISTS (
            SELECT 1
              FROM kb_catalog.backup_source_members_v1 AS member
             WHERE member.space_ref = backup_space.space_ref
               AND member.record_kind = 'backup_source_member'
               AND (member.record ->> 'rights_expires_at')::timestamptz <= captured_time
               AND EXISTS (
                   SELECT 1 FROM kb_catalog.query_evidence_metadata_v1 AS current_source
                    WHERE current_source.space_ref = member.space_ref
                      AND current_source.record_kind = 'source'
                      AND current_source.record_ref = (member.record ->> 'source_ref')
                      AND (current_source.record ->> 'current_source_version_ref')
                          = (member.record ->> 'source_version_ref')
                      AND (current_source.record ->> 'access_state') = 'readable'
               )
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_readable_source_rights_expired';
        END IF;
        IF EXISTS (
            SELECT 1
              FROM kb_catalog.backup_source_members_v1 AS member
             WHERE member.space_ref = backup_space.space_ref
               AND member.record_kind = 'backup_source_member'
               AND (
                   member.record ->> 'source_object_ref' IS NULL
                   OR member.record ->> 'source_object_relative_path' IS NULL
                   OR member.record ->> 'source_object_sha256' IS NULL
                   OR (member.record ->> 'source_object_size_bytes')::bigint <= 0
                   OR member.record ->> 'cas_relative_path' IS NULL
                   OR member.record ->> 'manifest_sha256' IS NULL
               )
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_source_inventory_incomplete';
        END IF;
        SELECT COALESCE(
                   pg_catalog.jsonb_agg(
                       member.record - 'rights_expires_at'
                       ORDER BY pg_catalog.convert_to(
                           member.record ->> 'source_object_relative_path', 'UTF8'
                       ), pg_catalog.convert_to(member.record_ref, 'UTF8')
                   ),
                   '[]'::jsonb
               )
          INTO backup_space_members
          FROM kb_catalog.backup_source_members_v1 AS member
         WHERE member.space_ref = backup_space.space_ref
           AND member.record_kind = 'backup_source_member';
        source_inventory := pg_catalog.jsonb_set(
            source_inventory,
            '{members}',
            (source_inventory -> 'members') || backup_space_members,
            true
        );
    END LOOP;
    PERFORM pg_catalog.set_config(
        'kb_control.space_ref', COALESCE(previous_space_setting, ''), true
    );
    backup_space_setting_changed := false;

    -- 来源清单必须与上面的“无待发布收紧”空间快照同域，不能把 pending 空间
    -- 从空间清单排除后又经来源成员带回备份。
    source_inventory := pg_catalog.jsonb_set(
        source_inventory,
        '{members}',
        COALESCE(
            (
                SELECT pg_catalog.jsonb_agg(member.value ORDER BY member.ordinality)
                  FROM pg_catalog.jsonb_array_elements(
                           source_inventory -> 'members'
                       ) WITH ORDINALITY AS member(value, ordinality)
                 WHERE EXISTS (
                     SELECT 1
                       FROM pg_catalog.jsonb_array_elements(
                                space_inventory -> 'members'
                            ) AS space_member(value)
                      WHERE space_member.value ->> 'space_ref'
                            = member.value ->> 'space_ref'
                 )
            ),
            '[]'::jsonb
        ),
        true
    );

    -- 备份清单只能在同一 SERIALIZABLE 事务中交给 apply；事务局部绑定既不
    -- 持久化第二份业务事实，也阻断“先捕获、提交、稍后复用旧清单”的 TOCTOU。
    PERFORM pg_catalog.set_config(
        'kb_control.backup_capture_operation_ref', p_operation_ref::text, true
    );
    PERFORM pg_catalog.set_config(
        'kb_control.backup_capture_backup_set_ref', generated_backup_set_ref::text, true
    );
    PERFORM pg_catalog.set_config(
        'kb_control.backup_capture_captured_at',
        captured_time::text,
        true
    );
    PERFORM pg_catalog.set_config(
        'kb_control.backup_capture_pin_deadline',
        pin_deadline::text,
        true
    );
    PERFORM pg_catalog.set_config(
        'kb_control.backup_capture_space_inventory_digest',
        pg_catalog.encode(
            pg_catalog.sha256(pg_catalog.convert_to(space_inventory::text, 'UTF8')), 'hex'
        ),
        true
    );
    PERFORM pg_catalog.set_config(
        'kb_control.backup_capture_source_inventory_digest',
        pg_catalog.encode(
            pg_catalog.sha256(pg_catalog.convert_to(source_inventory::text, 'UTF8')), 'hex'
        ),
        true
    );

    RETURN QUERY SELECT
        NULL::uuid, NULL::text, NULL::bytea, NULL::text,
        NULL::timestamptz, NULL::timestamptz,
        generated_backup_set_ref, captured_time, pin_deadline,
        space_inventory, source_inventory;
        PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(call_space_setting,''),true);
        RETURN;
    ELSIF p_action_code IS DISTINCT FROM 'apply_command' THEN
        RAISE EXCEPTION USING MESSAGE = 'administrative_action_invalid';
    END IF;

    IF p_command_type IS NULL OR p_command_type NOT IN (
        'backup.create.v1', 'backup.verify.v1', 'build_attempt.cancel.v1',
        'import_package.accept.v1', 'knowledge_version.activate.v1', 'knowledge_version.build.v1',
        'knowledge_version.evaluate.v1',
        'knowledge_version.deactivate.v1', 'knowledge_version.delete.v1', 'material_access.assign.v1', 'source_access.assign.v1',
        'restore.initialize.v1', 'restore.verify.v1', 'source.revoke.v1', 'source.recycle.v1', 'source.restore.v1', 'space.close.v1',
        'space.register.v1', 'space.usage_rule.set.v1', 'source.rights.confirm.v1', 'source.rights_expire.internal.v1'
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'administrative_command_type_invalid';
    END IF;
    IF pg_catalog.octet_length(p_request_digest) IS DISTINCT FROM 32
       OR pg_catalog.jsonb_typeof(p_payload) IS DISTINCT FROM 'object'
       OR p_caller_uid IS NULL OR p_caller_uid NOT BETWEEN 0 AND 4294967294 THEN
        RAISE EXCEPTION USING MESSAGE = 'administrative_command_envelope_invalid';
    END IF;

    SELECT COALESCE(
               pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')),
               ARRAY[]::text[]
           )
      INTO payload_keys
      FROM pg_catalog.jsonb_object_keys(p_payload) AS payload_key(key);
    expected_payload_keys := CASE p_command_type
        WHEN 'backup.create.v1' THEN ARRAY[]::text[]
        WHEN 'backup.verify.v1' THEN ARRAY['backup_set_ref']::text[]
        WHEN 'build_attempt.cancel.v1' THEN ARRAY['attempt_ref']::text[]
        WHEN 'import_package.accept.v1' THEN CASE WHEN p_payload ? 'retry_previous_operation_ref'
            THEN ARRAY['manifest_digest','retry_previous_operation_ref']::text[]
            ELSE ARRAY['manifest_digest']::text[] END
        WHEN 'knowledge_version.activate.v1'
            THEN ARRAY['expected_active_knowledge_version_ref', 'expected_version_revision', 'knowledge_version_ref']::text[]
        WHEN 'knowledge_version.build.v1'
            THEN ARRAY['build_scope','source_governance_review']::text[]
        WHEN 'knowledge_version.evaluate.v1'
            THEN ARRAY['evaluation_dataset_ref','evaluation_definition_digest',
                       'expected_version_revision','knowledge_version_ref']::text[]
        WHEN 'knowledge_version.deactivate.v1'
            THEN ARRAY['expected_version_revision', 'knowledge_version_ref']::text[]
        WHEN 'knowledge_version.delete.v1'
            THEN ARRAY['expected_version_revision', 'knowledge_version_ref']::text[]
        WHEN 'source_access.assign.v1' THEN ARRAY['acl_policy','source_ref']::text[]
        WHEN 'material_access.assign.v1'
            THEN ARRAY['acl_policy_ref', 'acl_policy_version', 'material_ref']::text[]
        WHEN 'restore.initialize.v1' THEN ARRAY['recovery_check_ref']::text[]
        WHEN 'restore.verify.v1' THEN ARRAY['backup_set_ref']::text[]
        WHEN 'source.revoke.v1' THEN ARRAY['source_ref']::text[]
        WHEN 'source.recycle.v1' THEN ARRAY['source_ref']::text[]
        WHEN 'source.restore.v1' THEN ARRAY['source_ref']::text[]
        WHEN 'space.usage_rule.set.v1' THEN CASE WHEN p_payload ? 'auto_publish_new_sources'
            THEN ARRAY['auto_publish_new_sources','expected_rule_revision','operator_identity_source','operator_ref','terms']
            ELSE ARRAY['expected_rule_revision','operator_identity_source','operator_ref','terms'] END
        WHEN 'source.rights.confirm.v1' THEN ARRAY['confirmations','expected_rule_revision','operator_identity_source','operator_ref']::text[]
        WHEN 'source.rights_expire.internal.v1' THEN ARRAY[
            'database_observed_at', 'rights_expires_at', 'source_ref', 'source_version_ref'
        ]::text[]
        WHEN 'space.close.v1' THEN ARRAY[]::text[]
        WHEN 'space.register.v1'
            THEN ARRAY['audience_kind', 'organization_context_ref', 'use_context']::text[]
    END;
    IF payload_keys IS DISTINCT FROM expected_payload_keys THEN
        RAISE EXCEPTION USING MESSAGE = 'administrative_command_payload_fields_invalid';
    END IF;
    IF p_command_type = 'knowledge_version.build.v1' THEN
        IF pg_catalog.jsonb_typeof(p_payload->'build_scope') IS DISTINCT FROM 'string'
           OR p_payload->>'build_scope' NOT IN ('document','space')
           OR pg_catalog.jsonb_typeof(p_payload -> 'source_governance_review') IS DISTINCT FROM 'array'
           OR pg_catalog.jsonb_array_length(p_payload -> 'source_governance_review') NOT BETWEEN 1 AND 1000 THEN
            RAISE EXCEPTION USING MESSAGE = 'build_governance_review_missing';
        END IF;
        IF EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements(p_payload -> 'source_governance_review') AS item(value)
                   WHERE pg_catalog.jsonb_typeof(item.value) IS DISTINCT FROM 'object') THEN
            RAISE EXCEPTION USING MESSAGE = 'build_governance_review_shape_invalid';
        END IF;
        IF EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements(p_payload -> 'source_governance_review') AS item(value)
            WHERE ARRAY(SELECT key FROM pg_catalog.jsonb_object_keys(item.value) AS member(key) ORDER BY key)
                  IS DISTINCT FROM ARRAY['conflict_group_ref','source_version_ref']::text[]
               OR pg_catalog.jsonb_typeof(item.value -> 'source_version_ref') IS DISTINCT FROM 'string'
               OR NOT COALESCE(item.value ->> 'source_version_ref' ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$',false)
               OR pg_catalog.jsonb_typeof(item.value -> 'conflict_group_ref') NOT IN ('null','string')
               OR (pg_catalog.jsonb_typeof(item.value -> 'conflict_group_ref') = 'string' AND NOT COALESCE(
                   item.value ->> 'conflict_group_ref' ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$',false)))
           OR EXISTS (SELECT 1 FROM (
               SELECT (item.value ->> 'source_version_ref')::uuid AS version_ref,
                      pg_catalog.lag((item.value ->> 'source_version_ref')::uuid) OVER (ORDER BY item.ordinality) AS previous_ref
                 FROM pg_catalog.jsonb_array_elements(p_payload -> 'source_governance_review') WITH ORDINALITY AS item(value,ordinality)
           ) AS ordered WHERE ordered.previous_ref >= ordered.version_ref) THEN
            RAISE EXCEPTION USING MESSAGE = 'build_governance_review_shape_invalid';
        END IF;
        IF p_build_request_canonical_bytes IS NULL
           OR pg_catalog.octet_length(p_build_request_canonical_bytes) NOT BETWEEN 1 AND 65536
           OR pg_catalog.sha256(p_build_request_canonical_bytes) IS DISTINCT FROM p_request_digest
           OR p_build_request_canonical_bytes IS DISTINCT FROM kb_catalog.canonical_json_v1(
               pg_catalog.jsonb_build_object('schema_version',1,'operation_ref',p_operation_ref,
                   'command_type',p_command_type,'space_ref',p_space_ref,
                   'expected_access_revision',p_expected_access_revision::text,'payload',p_payload)
           ) THEN
            RAISE EXCEPTION USING MESSAGE = 'build_request_canonical_identity_invalid';
        END IF;
    ELSIF p_build_request_canonical_bytes IS NOT NULL THEN
        RAISE EXCEPTION USING MESSAGE = 'build_request_command_scope_invalid';
    END IF;
    IF p_command_type='knowledge_version.evaluate.v1' AND (
        (p_payload->>'knowledge_version_ref' ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$') IS NOT TRUE
        OR (p_payload->>'evaluation_dataset_ref' ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$') IS NOT TRUE
        OR (p_payload->>'evaluation_definition_digest' ~ '^sha256:[0-9a-f]{64}$') IS NOT TRUE
        OR (p_payload->>'expected_version_revision' ~ '^[1-9][0-9]{0,18}$') IS NOT TRUE
    ) THEN
        RAISE EXCEPTION USING MESSAGE='development_evaluation_request_invalid';
    END IF;
    IF p_command_type IN ('space.usage_rule.set.v1','source.rights.confirm.v1') THEN
        IF (CASE WHEN from_space_rule THEN (p_payload->>'operator_identity_source',p_payload->>'operator_ref')
                IS DISTINCT FROM ('space_rule',p_authority->>'rule_operation_ref')
              ELSE COALESCE(p_payload->>'operator_identity_source' NOT IN ('workbench'),true) END)
           OR pg_catalog.jsonb_typeof(p_payload->'operator_ref') IS DISTINCT FROM 'string'
           OR pg_catalog.length(p_payload->>'operator_ref') NOT BETWEEN 1 AND 256
           OR p_payload->>'operator_ref' ~ '[[:cntrl:]]'
           OR pg_catalog.jsonb_typeof(p_payload->'expected_rule_revision') IS DISTINCT FROM 'string'
           OR (p_payload->>'expected_rule_revision' ~ '^(0|[1-9][0-9]{0,18})$') IS NOT TRUE
           OR (p_payload->>'expected_rule_revision')::numeric>=9223372036854775807 THEN
            RAISE EXCEPTION USING MESSAGE='usage_rule_request_invalid';
        END IF;
        IF p_command_type='space.usage_rule.set.v1' THEN
            IF p_payload ? 'auto_publish_new_sources' AND (
                p_payload->'auto_publish_new_sources' IS DISTINCT FROM 'true'::jsonb
                OR p_payload#>>'{terms,coverage}' IS DISTINCT FROM '本空间全部独立新来源'
            ) THEN RAISE EXCEPTION USING MESSAGE='usage_rule_full_coverage_required'; END IF;
            IF p_payload->'terms'<>'null'::jsonb THEN
                PERFORM kb_catalog.require_source_use_terms_v1(p_payload->'terms');
            END IF;
        ELSE
            IF pg_catalog.jsonb_typeof(p_payload->'confirmations') IS DISTINCT FROM 'array'
               OR pg_catalog.jsonb_array_length(p_payload->'confirmations') NOT BETWEEN 1 AND 50 THEN
                RAISE EXCEPTION USING MESSAGE='rights_confirmation_count_invalid';
            END IF;
            IF EXISTS(SELECT 1 FROM pg_catalog.jsonb_array_elements(p_payload->'confirmations') AS item(value)
                       WHERE pg_catalog.jsonb_typeof(value) IS DISTINCT FROM 'object') THEN
                RAISE EXCEPTION USING MESSAGE='rights_confirmation_fields_invalid';
            END IF;
            IF EXISTS(SELECT 1 FROM pg_catalog.jsonb_array_elements(p_payload->'confirmations') AS item(value)
                WHERE ARRAY(SELECT key FROM pg_catalog.jsonb_object_keys(value) AS member(key) ORDER BY key COLLATE "C")
                    IS DISTINCT FROM ARRAY['exception_terms','source_version_ref']::text[]
                  OR pg_catalog.jsonb_typeof(value->'exception_terms') NOT IN ('object','null')
                  OR pg_catalog.jsonb_typeof(value->'source_version_ref') IS DISTINCT FROM 'string'
                  OR (value->>'source_version_ref' ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$') IS NOT TRUE)
               OR EXISTS(SELECT 1 FROM (
                   SELECT (value->>'source_version_ref')::uuid AS ref,
                       pg_catalog.lag((value->>'source_version_ref')::uuid) OVER (ORDER BY ordinality) AS previous
                     FROM pg_catalog.jsonb_array_elements(p_payload->'confirmations') WITH ORDINALITY AS item(value,ordinality)
                   ) AS ordered WHERE previous>=ref) THEN
                RAISE EXCEPTION USING MESSAGE='rights_confirmation_fields_invalid';
            END IF;
        END IF;
    END IF;
    IF p_command_type = 'import_package.accept.v1' THEN
        IF pg_catalog.jsonb_typeof(p_payload -> 'manifest_digest') IS DISTINCT FROM 'string'
           OR NOT COALESCE(p_payload ->> 'manifest_digest' ~ '^sha256:[0-9a-f]{64}$', false) THEN
            RAISE EXCEPTION USING MESSAGE = 'import_manifest_digest_invalid';
        END IF;
        incoming_manifest_digest := pg_catalog.decode(
            pg_catalog.substr(p_payload ->> 'manifest_digest', 8), 'hex'
        );
        IF p_payload ? 'retry_previous_operation_ref' AND (
            pg_catalog.jsonb_typeof(p_payload->'retry_previous_operation_ref') IS DISTINCT FROM 'string'
            OR (p_payload->>'retry_previous_operation_ref'
                ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$') IS NOT TRUE
        ) THEN RAISE EXCEPTION USING MESSAGE='import_retry_previous_operation_invalid'; END IF;
    END IF;

    -- 幂等回读也必须先通过相同的 scope 与内部参数边界；实时目录重算只属于
    -- 尚不存在的全新操作，不能用后续业务变化否定已经持久化的备份身份。
    IF p_command_type = 'space.register.v1' THEN
        IF p_space_ref IS NOT NULL OR p_expected_access_revision IS NOT NULL THEN
            RAISE EXCEPTION USING MESSAGE = 'space_registration_identity_invalid';
        END IF;
    ELSIF p_command_type IN (
        'backup.create.v1', 'backup.verify.v1', 'restore.initialize.v1', 'restore.verify.v1'
    ) THEN
        IF p_space_ref IS NOT NULL OR p_expected_access_revision IS NOT NULL THEN
            RAISE EXCEPTION USING MESSAGE = 'global_command_scope_invalid';
        END IF;
    ELSIF p_space_ref IS NULL OR p_expected_access_revision IS NULL THEN
        RAISE EXCEPTION USING MESSAGE = 'space_command_scope_missing';
    END IF;
    IF p_command_type = 'source.rights_expire.internal.v1'
       AND p_caller_uid <> 10034 THEN
        RAISE EXCEPTION USING MESSAGE = 'rights_expiry_maintenance_identity_invalid';
    END IF;
    IF p_command_type = 'backup.create.v1' THEN
        IF pg_catalog.current_setting('transaction_isolation') IS DISTINCT FROM 'serializable'
           OR pg_catalog.jsonb_typeof(p_verified_internal_context) IS DISTINCT FROM 'object'
           OR p_space_inventory_canonical_bytes IS NULL
           OR p_source_inventory_canonical_bytes IS NULL
           OR p_artifact_inventory_canonical_bytes IS NULL THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_verified_internal_context_missing';
        END IF;
    ELSIF p_verified_internal_context IS NOT NULL
       OR p_space_inventory_canonical_bytes IS NOT NULL
       OR p_source_inventory_canonical_bytes IS NOT NULL
       OR p_artifact_inventory_canonical_bytes IS NOT NULL THEN
        RAISE EXCEPTION USING MESSAGE = 'administrative_internal_context_forbidden';
    END IF;

    IF NOT from_space_rule THEN
        PERFORM kb_control.require_management_access_context_v1(p_authority,p_space_ref,p_command_type,p_payload);
    END IF;
    -- 同一操作先串行化再回读；备份锁先于操作锁，保持捕获和受理的锁序一致。
    IF p_command_type = 'backup.create.v1' THEN
        PERFORM pg_catalog.pg_advisory_xact_lock(1230263115, 1112944691);
    ELSE
        PERFORM pg_catalog.pg_advisory_xact_lock_shared(1230263115, 1112944691);
    END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(
        'administrative_operation:' || p_operation_ref::text, 0));
    SELECT operation.request_digest, operation.command_type, operation.space_ref,
           operation.import_manifest_digest
      INTO existing_digest, existing_command_type, existing_space_ref,
           existing_manifest_digest
      FROM kb_control.operation AS operation
     WHERE operation.operation_ref = p_operation_ref;
    IF FOUND THEN
        IF p_authority IS NOT NULL AND NOT EXISTS(
            SELECT 1 FROM kb_control.operation original WHERE original.operation_ref=p_operation_ref
              AND (original.accepted_authority=p_authority OR (original.accepted_authority#>>'{actor,identity_source}',
                   original.accepted_authority#>>'{actor,user_account_ref}',
                   original.accepted_authority#>>'{actor,organization_context_ref}')=
                  (p_authority#>>'{actor,identity_source}',p_authority#>>'{actor,user_account_ref}',
                   p_authority#>>'{actor,organization_context_ref}'))) THEN
            RAISE EXCEPTION USING MESSAGE='management_access_denied';
        END IF;
        IF existing_digest IS DISTINCT FROM p_request_digest
           OR existing_command_type IS DISTINCT FROM p_command_type
           OR (p_command_type IS DISTINCT FROM 'space.register.v1'
               AND existing_space_ref IS DISTINCT FROM p_space_ref)
           OR existing_manifest_digest IS DISTINCT FROM incoming_manifest_digest THEN
            RAISE EXCEPTION USING MESSAGE = 'request_digest_conflict';
        END IF;
        RETURN QUERY
        SELECT operation.operation_ref, operation.state, operation.result_digest,
               operation.failure_code, operation.accepted_at, operation.completed_at,
               NULL::uuid, NULL::timestamptz, NULL::timestamptz,
               NULL::jsonb, NULL::jsonb
          FROM kb_control.operation AS operation
         WHERE operation.operation_ref = p_operation_ref;
        PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(call_space_setting,''),true);
        RETURN;
    END IF;

    IF p_command_type = 'backup.create.v1' THEN
        SELECT COALESCE(pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')), ARRAY[]::text[])
          INTO internal_context_keys
          FROM pg_catalog.jsonb_object_keys(p_verified_internal_context) AS context_key(key);
        IF internal_context_keys IS DISTINCT FROM ARRAY[
            'artifact_inventory_digest', 'content_pin_deadline',
            'source_inventory_digest', 'space_inventory_digest'
        ]::text[] THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_verified_internal_context_fields_invalid';
        END IF;
        IF p_verified_internal_context ->> 'space_inventory_digest' IS NULL
           OR p_verified_internal_context ->> 'space_inventory_digest'
              !~ '^sha256:[0-9a-f]{64}$'
           OR p_verified_internal_context ->> 'source_inventory_digest' IS NULL
           OR p_verified_internal_context ->> 'source_inventory_digest'
              !~ '^sha256:[0-9a-f]{64}$'
           OR p_verified_internal_context ->> 'artifact_inventory_digest' IS NULL
           OR p_verified_internal_context ->> 'artifact_inventory_digest'
              !~ '^sha256:[0-9a-f]{64}$' THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_inventory_digest_invalid';
        END IF;
        space_inventory_digest := pg_catalog.decode(
            pg_catalog.substring(
                p_verified_internal_context ->> 'space_inventory_digest', 8
            ), 'hex'
        );
        source_inventory_digest := pg_catalog.decode(
            pg_catalog.substring(
                p_verified_internal_context ->> 'source_inventory_digest', 8
            ), 'hex'
        );
        artifact_inventory_digest := pg_catalog.decode(
            pg_catalog.substring(
                p_verified_internal_context ->> 'artifact_inventory_digest', 8
            ), 'hex'
        );
        IF pg_catalog.sha256(p_space_inventory_canonical_bytes)
               IS DISTINCT FROM space_inventory_digest
           OR pg_catalog.sha256(p_source_inventory_canonical_bytes)
               IS DISTINCT FROM source_inventory_digest
           OR pg_catalog.sha256(p_artifact_inventory_canonical_bytes)
               IS DISTINCT FROM artifact_inventory_digest THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_inventory_bytes_digest_mismatch';
        END IF;
        space_inventory_document := pg_catalog.convert_from(
            p_space_inventory_canonical_bytes, 'UTF8'
        )::jsonb;
        source_inventory_document := pg_catalog.convert_from(
            p_source_inventory_canonical_bytes, 'UTF8'
        )::jsonb;
        artifact_inventory_document := pg_catalog.convert_from(
            p_artifact_inventory_canonical_bytes, 'UTF8'
        )::jsonb;
        IF pg_catalog.jsonb_typeof(space_inventory_document) IS DISTINCT FROM 'object'
           OR pg_catalog.jsonb_typeof(source_inventory_document) IS DISTINCT FROM 'object'
           OR pg_catalog.jsonb_typeof(artifact_inventory_document) IS DISTINCT FROM 'object'
           OR (space_inventory_document ->> 'schema_version')::integer IS DISTINCT FROM 1
           OR (source_inventory_document ->> 'schema_version')::integer IS DISTINCT FROM 1
           OR (artifact_inventory_document ->> 'schema_version')::integer IS DISTINCT FROM 1
           OR space_inventory_document ->> 'backup_set_ref' IS NULL
           OR space_inventory_document ->> 'captured_at' IS NULL
           OR space_inventory_document ->> 'backup_set_ref'
              IS DISTINCT FROM source_inventory_document ->> 'backup_set_ref'
           OR space_inventory_document ->> 'backup_set_ref'
              IS DISTINCT FROM artifact_inventory_document ->> 'backup_set_ref'
           OR space_inventory_document ->> 'captured_at'
              IS DISTINCT FROM source_inventory_document ->> 'captured_at'
           OR space_inventory_document ->> 'captured_at'
              IS DISTINCT FROM artifact_inventory_document ->> 'captured_at'
           OR pg_catalog.jsonb_typeof(space_inventory_document -> 'members') IS DISTINCT FROM 'array'
           OR pg_catalog.jsonb_typeof(source_inventory_document -> 'members') IS DISTINCT FROM 'array'
           OR pg_catalog.jsonb_typeof(artifact_inventory_document -> 'members') IS DISTINCT FROM 'array'
           OR pg_catalog.jsonb_typeof(artifact_inventory_document -> 'recovery_key_refs')
              IS DISTINCT FROM 'array'
        THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_inventory_identity_invalid';
        END IF;
        SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8'))
          INTO internal_context_keys
          FROM pg_catalog.jsonb_object_keys(space_inventory_document) AS inventory_key(key);
        IF internal_context_keys IS DISTINCT FROM ARRAY[
            'backup_set_ref', 'captured_at', 'members', 'schema_version'
        ]::text[] THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_space_inventory_fields_invalid';
        END IF;
        SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8'))
          INTO internal_context_keys
          FROM pg_catalog.jsonb_object_keys(source_inventory_document) AS inventory_key(key);
        IF internal_context_keys IS DISTINCT FROM ARRAY[
            'backup_set_ref', 'captured_at', 'members', 'schema_version'
        ]::text[] THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_source_inventory_fields_invalid';
        END IF;
        SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8'))
          INTO internal_context_keys
          FROM pg_catalog.jsonb_object_keys(artifact_inventory_document) AS inventory_key(key);
        IF internal_context_keys IS DISTINCT FROM ARRAY[
            'backup_set_ref', 'captured_at', 'members', 'recovery_key_refs', 'schema_version'
        ]::text[] THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_artifact_inventory_fields_invalid';
        END IF;
        IF EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(
                  space_inventory_document -> 'members'
              ) AS inventory_member(value)
             WHERE pg_catalog.jsonb_typeof(inventory_member.value) IS DISTINCT FROM 'object'
        ) OR EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(
                  source_inventory_document -> 'members'
              ) AS inventory_member(value)
             WHERE pg_catalog.jsonb_typeof(inventory_member.value) IS DISTINCT FROM 'object'
                OR pg_catalog.jsonb_typeof(inventory_member.value -> 'canonical_members')
                   IS DISTINCT FROM 'array'
        ) OR EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(
                  artifact_inventory_document -> 'members'
              ) AS inventory_member(value)
             WHERE pg_catalog.jsonb_typeof(inventory_member.value) IS DISTINCT FROM 'object'
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_inventory_member_shape_invalid';
        END IF;
        IF EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(
                  source_inventory_document -> 'members'
              ) AS inventory_member(value)
             CROSS JOIN LATERAL pg_catalog.jsonb_array_elements(
                 inventory_member.value -> 'canonical_members'
             ) AS canonical_member(value)
             WHERE pg_catalog.jsonb_typeof(canonical_member.value) IS DISTINCT FROM 'object'
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_canonical_inventory_member_shape_invalid';
        END IF;
        IF EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(
                  space_inventory_document -> 'members'
              ) AS inventory_member(value)
             WHERE ARRAY(
                 SELECT key
                   FROM pg_catalog.jsonb_object_keys(inventory_member.value) AS member_key(key)
                  ORDER BY pg_catalog.convert_to(key, 'UTF8')
             ) IS DISTINCT FROM ARRAY[
                 'access_revision', 'active_knowledge_version_ref',
                 'qdrant_snapshot_ref', 'space_ref'
             ]::text[]
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_space_member_fields_invalid';
        END IF;
        IF EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(
                  source_inventory_document -> 'members'
              ) AS inventory_member(value)
             WHERE ARRAY(
                 SELECT key
                   FROM pg_catalog.jsonb_object_keys(inventory_member.value) AS member_key(key)
                  ORDER BY pg_catalog.convert_to(key, 'UTF8')
             ) IS DISTINCT FROM ARRAY[
                 'canonical_members', 'cas_relative_path', 'classification_code',
                 'import_package_ref', 'manifest_relative_path', 'manifest_sha256',
                 'manifest_size_bytes', 'rights_basis_ref', 'rights_declaration_ref',
                 'source_lineage_ref', 'source_object_ref', 'source_object_relative_path',
                 'source_object_sha256', 'source_object_size_bytes', 'source_ref',
                 'source_version_ref', 'space_ref'
             ]::text[]
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_source_member_fields_invalid';
        END IF;
        IF EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(
                  source_inventory_document -> 'members'
              ) AS inventory_member(value)
             CROSS JOIN LATERAL pg_catalog.jsonb_array_elements(
                 inventory_member.value -> 'canonical_members'
             ) AS canonical_member(value)
             WHERE ARRAY(
                 SELECT key
                   FROM pg_catalog.jsonb_object_keys(canonical_member.value) AS member_key(key)
                  ORDER BY pg_catalog.convert_to(key, 'UTF8')
             ) IS DISTINCT FROM ARRAY[
                 'canonical_relative_path', 'canonical_sha256', 'canonical_size_bytes'
             ]::text[]
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_canonical_member_fields_invalid';
        END IF;
        IF EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(
                  artifact_inventory_document -> 'members'
              ) AS inventory_member(value)
             WHERE ARRAY(
                 SELECT key
                   FROM pg_catalog.jsonb_object_keys(inventory_member.value) AS member_key(key)
                  ORDER BY pg_catalog.convert_to(key, 'UTF8')
             ) IS DISTINCT FROM ARRAY[
                 'artifact_id', 'artifact_kind', 'durable_ref', 'location_kind',
                 'relative_path', 'sha256', 'size_bytes'
             ]::text[]
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_artifact_member_fields_invalid';
        END IF;
        IF EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(
                  space_inventory_document -> 'members'
              ) AS inventory_member(value)
             WHERE NOT COALESCE(
                       inventory_member.value ->> 'space_ref' ~
                           '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$',
                       false
                   )
                OR pg_catalog.jsonb_typeof(inventory_member.value -> 'access_revision')
                   IS DISTINCT FROM 'string'
                OR NOT COALESCE(
                       inventory_member.value ->> 'access_revision' ~
                           '^[1-9][0-9]{0,19}$',
                       false
                   )
                OR CASE
                       WHEN COALESCE(
                           inventory_member.value ->> 'access_revision' ~
                               '^[1-9][0-9]{0,19}$',
                           false
                       ) THEN
                           (inventory_member.value ->> 'access_revision')::numeric
                               > 18446744073709551615::numeric
                       ELSE false
                   END
                OR pg_catalog.jsonb_typeof(
                       inventory_member.value -> 'active_knowledge_version_ref'
                   ) NOT IN ('null', 'string')
                OR pg_catalog.jsonb_typeof(inventory_member.value -> 'qdrant_snapshot_ref')
                   NOT IN ('null', 'string')
                OR (
                    pg_catalog.jsonb_typeof(
                        inventory_member.value -> 'active_knowledge_version_ref'
                    ) = 'null'
                    AND pg_catalog.jsonb_typeof(
                        inventory_member.value -> 'qdrant_snapshot_ref'
                    ) <> 'null'
                )
                OR (
                    pg_catalog.jsonb_typeof(
                        inventory_member.value -> 'active_knowledge_version_ref'
                    ) = 'string'
                    AND (
                        NOT COALESCE(
                            inventory_member.value ->> 'active_knowledge_version_ref' ~
                                '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$',
                            false
                        )
                        OR pg_catalog.jsonb_typeof(
                            inventory_member.value -> 'qdrant_snapshot_ref'
                        ) <> 'string'
                        OR inventory_member.value ->> 'qdrant_snapshot_ref' = ''
                    )
                )
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_space_member_value_invalid';
        END IF;
        BEGIN
            WITH provided AS (
                SELECT inventory_member.ordinality,
                       inventory_member.value,
                       (inventory_member.value ->> 'space_ref')::uuid AS space_ref,
                       pg_catalog.uuid_send(
                           (inventory_member.value ->> 'space_ref')::uuid
                       ) AS sort_key
                  FROM pg_catalog.jsonb_array_elements(
                      space_inventory_document -> 'members'
                  ) WITH ORDINALITY AS inventory_member(value, ordinality)
            ),
            ordered_provided AS (
                SELECT provided.*,
                       pg_catalog.lag(provided.sort_key) OVER (
                           ORDER BY provided.ordinality
                       ) AS previous_sort_key
                  FROM provided
            ),
            authoritative AS (
                SELECT registry.space_ref,
                       registry.access_revision,
                       registry.active_knowledge_version_ref
                  FROM kb_control.space_registry AS registry
                 WHERE registry.state = 'active'
                   AND registry.pending_access_revision IS NULL
            )
            SELECT EXISTS (
                       SELECT 1
                         FROM ordered_provided AS provided_row
                        WHERE provided_row.previous_sort_key IS NOT NULL
                          AND provided_row.previous_sort_key >= provided_row.sort_key
                   )
                OR EXISTS (
                       SELECT 1
                         FROM provided AS provided_row
                         LEFT JOIN authoritative AS registry_row
                           ON registry_row.space_ref = provided_row.space_ref
                        WHERE registry_row.space_ref IS NULL
                           OR provided_row.value ->> 'access_revision'
                              <> registry_row.access_revision::text
                           OR (provided_row.value ->> 'active_knowledge_version_ref')::uuid
                              IS DISTINCT FROM registry_row.active_knowledge_version_ref
                   )
                OR EXISTS (
                       SELECT 1
                         FROM authoritative AS registry_row
                         LEFT JOIN provided AS provided_row
                           ON provided_row.space_ref = registry_row.space_ref
                        WHERE provided_row.space_ref IS NULL
                   )
              INTO inventory_shape_invalid;
        EXCEPTION
            WHEN OTHERS THEN
                RAISE EXCEPTION USING MESSAGE = 'backup_space_member_invalid';
        END;
        IF inventory_shape_invalid THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_space_inventory_mismatch';
        END IF;
        IF pg_catalog.jsonb_array_length(artifact_inventory_document -> 'members') = 0
           OR EXISTS (
               SELECT 1
                 FROM pg_catalog.jsonb_array_elements(
                     artifact_inventory_document -> 'recovery_key_refs'
                 ) AS recovery_ref(value)
                WHERE pg_catalog.jsonb_typeof(recovery_ref.value) IS DISTINCT FROM 'string'
                   OR recovery_ref.value #>> '{}' = ''
                   OR recovery_ref.value #>> '{}' ~ '[[:cntrl:]]'
           ) OR EXISTS (
               SELECT 1
                 FROM pg_catalog.jsonb_array_elements(
                     artifact_inventory_document -> 'members'
                 ) AS inventory_member(value)
                WHERE pg_catalog.jsonb_typeof(inventory_member.value -> 'artifact_id')
                      IS DISTINCT FROM 'string'
                   OR pg_catalog.jsonb_typeof(inventory_member.value -> 'artifact_kind')
                      IS DISTINCT FROM 'string'
                   OR pg_catalog.jsonb_typeof(inventory_member.value -> 'location_kind')
                      IS DISTINCT FROM 'string'
                   OR pg_catalog.jsonb_typeof(inventory_member.value -> 'relative_path')
                      NOT IN ('null', 'string')
                   OR pg_catalog.jsonb_typeof(inventory_member.value -> 'durable_ref')
                      NOT IN ('null', 'string')
                   OR pg_catalog.jsonb_typeof(inventory_member.value -> 'sha256')
                      IS DISTINCT FROM 'string'
                   OR pg_catalog.jsonb_typeof(inventory_member.value -> 'size_bytes')
                      IS DISTINCT FROM 'number'
           ) THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_artifact_member_value_invalid';
        END IF;
        BEGIN
            IF EXISTS (
                SELECT 1
                  FROM pg_catalog.jsonb_array_elements(
                      artifact_inventory_document -> 'members'
                  ) AS inventory_member(value)
                 WHERE inventory_member.value ->> 'artifact_id' = ''
                    OR inventory_member.value ->> 'artifact_id' ~ '[[:cntrl:]]'
                    OR inventory_member.value ->> 'artifact_kind' = ''
                    OR inventory_member.value ->> 'artifact_kind' ~ '[[:cntrl:]]'
                    OR inventory_member.value ->> 'location_kind'
                       NOT IN ('durable_artifact_ref', 'local_file')
                    OR inventory_member.value ->> 'sha256'
                       !~ '^sha256:[0-9a-f]{64}$'
                    OR (inventory_member.value ->> 'size_bytes')::bigint <= 0
                    OR (
                        inventory_member.value ->> 'location_kind' = 'local_file'
                        AND (
                            pg_catalog.jsonb_typeof(
                                inventory_member.value -> 'relative_path'
                            ) <> 'string'
                            OR inventory_member.value ->> 'relative_path' = ''
                            OR inventory_member.value ->> 'relative_path'
                               ~ '(^/|(^|/)\.\.?($|/)|[[:cntrl:]])'
                            OR pg_catalog.jsonb_typeof(
                                inventory_member.value -> 'durable_ref'
                            ) <> 'null'
                        )
                    )
                    OR (
                        inventory_member.value ->> 'location_kind' = 'durable_artifact_ref'
                        AND (
                            pg_catalog.jsonb_typeof(
                                inventory_member.value -> 'durable_ref'
                            ) <> 'string'
                            OR inventory_member.value ->> 'durable_ref' = ''
                            OR inventory_member.value ->> 'durable_ref' ~ '[[:cntrl:]]'
                            OR pg_catalog.jsonb_typeof(
                                inventory_member.value -> 'relative_path'
                            ) <> 'null'
                        )
                    )
            ) THEN
                RAISE EXCEPTION USING MESSAGE = 'backup_artifact_location_invalid';
            END IF;
            WITH artifact_member AS (
                SELECT inventory_member.ordinality,
                       pg_catalog.convert_to(
                           inventory_member.value ->> 'location_kind', 'UTF8'
                       )
                       || pg_catalog.decode('00', 'hex')
                       || pg_catalog.convert_to(
                           CASE inventory_member.value ->> 'location_kind'
                               WHEN 'local_file'
                                   THEN inventory_member.value ->> 'relative_path'
                               ELSE inventory_member.value ->> 'durable_ref'
                           END,
                           'UTF8'
                       )
                       || pg_catalog.decode('00', 'hex')
                       || pg_catalog.convert_to(
                           inventory_member.value ->> 'artifact_id', 'UTF8'
                       ) AS sort_key
                  FROM pg_catalog.jsonb_array_elements(
                      artifact_inventory_document -> 'members'
                  ) WITH ORDINALITY AS inventory_member(value, ordinality)
            ),
            ordered_artifact AS (
                SELECT artifact_member.*,
                       pg_catalog.lag(artifact_member.sort_key) OVER (
                           ORDER BY artifact_member.ordinality
                       ) AS previous_sort_key
                  FROM artifact_member
            )
            SELECT EXISTS (
                       SELECT 1
                         FROM ordered_artifact
                        WHERE ordered_artifact.previous_sort_key IS NOT NULL
                          AND ordered_artifact.previous_sort_key >= ordered_artifact.sort_key
                   )
              INTO inventory_shape_invalid;
        EXCEPTION
            WHEN OTHERS THEN
                RAISE EXCEPTION USING MESSAGE = 'backup_artifact_member_invalid';
        END;
        IF inventory_shape_invalid THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_artifact_member_order_invalid';
        END IF;
        generated_backup_set_ref := (space_inventory_document ->> 'backup_set_ref')::uuid;
        captured_time := (space_inventory_document ->> 'captured_at')::timestamptz;
        IF captured_time > pg_catalog.clock_timestamp() THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_inventory_capture_time_invalid';
        END IF;
        expected_source_inventory_document := pg_catalog.jsonb_build_object(
            'schema_version', 1,
            'backup_set_ref', generated_backup_set_ref,
            'captured_at', captured_time,
            'members', '[]'::jsonb
        );
        previous_space_setting := pg_catalog.current_setting('kb_control.space_ref', true);
        FOR backup_space IN
            SELECT registry.space_ref
              FROM kb_control.space_registry AS registry
             WHERE registry.state = 'active'
               AND registry.pending_access_revision IS NULL
             ORDER BY registry.space_ref
        LOOP
            PERFORM pg_catalog.set_config(
                'kb_control.space_ref', backup_space.space_ref::text, true
            );
            backup_space_setting_changed := true;
            IF EXISTS (
                SELECT 1
                  FROM kb_catalog.backup_source_members_v1 AS member
                 WHERE member.space_ref = backup_space.space_ref
                   AND member.record_kind = 'backup_source_member'
                   AND (member.record ->> 'rights_expires_at')::timestamptz <= captured_time
                   AND EXISTS (
                       SELECT 1 FROM kb_catalog.query_evidence_metadata_v1 AS current_source
                        WHERE current_source.space_ref = member.space_ref
                          AND current_source.record_kind = 'source'
                          AND current_source.record_ref = (member.record ->> 'source_ref')
                          AND (current_source.record ->> 'current_source_version_ref')
                              = (member.record ->> 'source_version_ref')
                          AND (current_source.record ->> 'access_state') = 'readable'
                   )
            ) THEN
                RAISE EXCEPTION USING MESSAGE = 'backup_readable_source_rights_expired';
            END IF;
            IF EXISTS (
                SELECT 1
                  FROM kb_catalog.backup_source_members_v1 AS member
                 WHERE member.space_ref = backup_space.space_ref
                   AND member.record_kind = 'backup_source_member'
                   AND (
                       member.record ->> 'source_object_ref' IS NULL
                       OR member.record ->> 'source_object_relative_path' IS NULL
                       OR member.record ->> 'source_object_sha256' IS NULL
                       OR (member.record ->> 'source_object_size_bytes')::bigint <= 0
                       OR member.record ->> 'cas_relative_path' IS NULL
                       OR member.record ->> 'manifest_sha256' IS NULL
                   )
            ) THEN
                RAISE EXCEPTION USING MESSAGE = 'backup_source_inventory_incomplete';
            END IF;
            SELECT COALESCE(
                       pg_catalog.jsonb_agg(
                           member.record - 'rights_expires_at'
                           ORDER BY pg_catalog.convert_to(
                               member.record ->> 'source_object_relative_path', 'UTF8'
                           ), pg_catalog.convert_to(member.record_ref, 'UTF8')
                       ),
                       '[]'::jsonb
                   )
              INTO backup_space_members
              FROM kb_catalog.backup_source_members_v1 AS member
             WHERE member.space_ref = backup_space.space_ref
               AND member.record_kind = 'backup_source_member';
            expected_source_inventory_document := pg_catalog.jsonb_set(
                expected_source_inventory_document,
                '{members}',
                (expected_source_inventory_document -> 'members') || backup_space_members,
                true
            );
        END LOOP;
        PERFORM pg_catalog.set_config(
            'kb_control.space_ref', COALESCE(previous_space_setting, ''), true
        );
        backup_space_setting_changed := false;
        expected_source_inventory_document := pg_catalog.jsonb_set(
            expected_source_inventory_document,
            '{members}',
            COALESCE(
                (
                    SELECT pg_catalog.jsonb_agg(member.value ORDER BY member.ordinality)
                      FROM pg_catalog.jsonb_array_elements(
                          expected_source_inventory_document -> 'members'
                      ) WITH ORDINALITY AS member(value, ordinality)
                     WHERE EXISTS (
                         SELECT 1
                           FROM pg_catalog.jsonb_array_elements(
                               space_inventory_document -> 'members'
                           ) AS space_member(value)
                          WHERE space_member.value ->> 'space_ref'
                                = member.value ->> 'space_ref'
                     )
                ),
                '[]'::jsonb
            ),
            true
        );
        IF source_inventory_document IS DISTINCT FROM expected_source_inventory_document THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_source_inventory_mismatch';
        END IF;
        IF pg_catalog.current_setting(
               'kb_control.backup_capture_operation_ref', true
           ) IS DISTINCT FROM p_operation_ref::text
           OR pg_catalog.current_setting(
                  'kb_control.backup_capture_backup_set_ref', true
              ) IS DISTINCT FROM space_inventory_document ->> 'backup_set_ref'
           OR pg_catalog.current_setting(
                  'kb_control.backup_capture_captured_at', true
              ) IS DISTINCT FROM
                  (space_inventory_document ->> 'captured_at')::timestamptz::text
           OR pg_catalog.current_setting(
                  'kb_control.backup_capture_pin_deadline', true
              ) IS DISTINCT FROM
                  (p_verified_internal_context ->> 'content_pin_deadline')::timestamptz::text
           OR pg_catalog.current_setting(
                  'kb_control.backup_capture_space_inventory_digest', true
              ) IS DISTINCT FROM pg_catalog.encode(
                  pg_catalog.sha256(
                      pg_catalog.convert_to(space_inventory_document::text, 'UTF8')
                  ),
                  'hex'
              )
           OR pg_catalog.current_setting(
                  'kb_control.backup_capture_source_inventory_digest', true
              ) IS DISTINCT FROM pg_catalog.encode(
                  pg_catalog.sha256(
                      pg_catalog.convert_to(source_inventory_document::text, 'UTF8')
                  ),
                  'hex'
              ) THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_capture_transaction_binding_missing';
        END IF;
        content_pin_deadline :=
            (p_verified_internal_context ->> 'content_pin_deadline')::timestamptz;
        IF content_pin_deadline IS NULL
           OR content_pin_deadline <= captured_time
           OR content_pin_deadline <= pg_catalog.clock_timestamp()
           OR content_pin_deadline > captured_time + interval '4 hours'
           OR EXISTS (
               SELECT 1 FROM kb_control.deletion_obligation AS obligation
                WHERE obligation.state IN ('pending', 'running', 'failed')
                  AND obligation.due_at < content_pin_deadline
           ) THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_content_pin_deadline_invalid';
        END IF;
    ELSE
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
    END IF;
    IF p_command_type = 'space.register.v1' THEN
        command_space_ref := pg_catalog.uuidv7();
    ELSIF p_command_type IN (
        'backup.create.v1', 'backup.verify.v1', 'restore.initialize.v1', 'restore.verify.v1'
    ) THEN
        command_space_ref := NULL;
    ELSE
        command_space_ref := p_space_ref;
        SELECT registry.state,registry.access_revision,registry.use_context,registry.active_knowledge_version_ref
          INTO locked_space_state,locked_access_revision,locked_use_context,locked_active_version_ref
          FROM kb_control.space_registry AS registry
         WHERE registry.space_ref = p_space_ref
           AND (registry.access_revision = p_expected_access_revision
                OR (p_command_type IN ('knowledge_version.activate.v1','knowledge_version.build.v1') AND registry.access_revision>=p_expected_access_revision))
           AND registry.pending_access_revision IS NULL
           AND registry.state <> 'closed'
         FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'space_access_revision_conflict';
        END IF;
        IF p_command_type IN (
            'import_package.accept.v1', 'knowledge_version.activate.v1',
            'knowledge_version.build.v1', 'knowledge_version.evaluate.v1', 'material_access.assign.v1', 'source_access.assign.v1',
            'source.revoke.v1', 'source.recycle.v1', 'source.restore.v1', 'space.close.v1', 'source.rights_expire.internal.v1',
            'space.usage_rule.set.v1','source.rights.confirm.v1'
        ) AND locked_space_state <> 'active' THEN
            RAISE EXCEPTION USING MESSAGE = 'space_state_disallows_command';
        END IF;
    END IF;

    IF from_space_rule THEN
        -- 已在同一事务锁定空间。规则关闭、草稿例外和并发启用必须在这里重新裁决。
        PERFORM kb_control.require_publication_snapshot_v1((p_authority->>'publication_ref')::uuid);
    END IF;
    IF p_command_type IN ('space.usage_rule.set.v1','source.rights.confirm.v1') THEN
        SELECT CASE WHEN from_space_rule THEN registry.usage_rule ||
                 jsonb_build_object('responsible_organization',registry.organization_context_ref) ELSE registry.usage_rule END,
               registry.usage_rule_revision INTO current_usage_rule,current_usage_rule_revision
          FROM kb_control.space_registry AS registry WHERE registry.space_ref=p_space_ref
           AND registry.audience_kind='organization_private';
        IF NOT FOUND OR current_usage_rule_revision IS DISTINCT FROM (p_payload->>'expected_rule_revision')::bigint THEN
            RAISE EXCEPTION USING MESSAGE='usage_rule_revision_conflict';
        END IF;
    END IF;

    IF p_command_type='import_package.accept.v1' THEN
        SELECT * INTO retry_package FROM kb_catalog.read_import_retry_candidate_v1(command_space_ref,incoming_manifest_digest);
        IF p_payload ? 'retry_previous_operation_ref' AND (
            retry_package.terminal_operation_ref IS DISTINCT FROM (p_payload->>'retry_previous_operation_ref')::uuid
            OR NOT kb_control.management_operation_visible_v1(retry_package.terminal_operation_ref,p_authority)
        ) THEN RAISE EXCEPTION USING MESSAGE='import_retry_previous_operation_invalid'; END IF;
        IF FOUND THEN
        PERFORM 1 FROM kb_control.operation AS previous_operation
         WHERE previous_operation.operation_ref=retry_package.terminal_operation_ref
           AND previous_operation.space_ref=command_space_ref
           AND previous_operation.command_type='import_package.accept.v1'
           AND previous_operation.state='failed_retryable'
           AND previous_operation.import_manifest_digest=incoming_manifest_digest
           AND previous_operation.operation_ref<>p_operation_ref
           AND previous_operation.completed_at IS NOT NULL
           AND previous_operation.failure_code=retry_package.terminal_failure_codes[1]
           AND previous_operation.result_digest=kb_control.import_failure_digest_v1(previous_operation.request_digest,
               previous_operation.state,previous_operation.failure_code,previous_operation.import_diagnostics)
            AND NOT EXISTS(SELECT 1 FROM kb_control.operation successor
                WHERE successor.space_ref=command_space_ref
                  AND successor.import_retry_previous_operation_ref=previous_operation.operation_ref)
         FOR UPDATE;
        IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='import_retry_previous_operation_invalid'; END IF;
        retry_previous_ref:=retry_package.terminal_operation_ref;
        END IF;
    END IF;
    INSERT INTO kb_control.operation AS inserted_operation (
        operation_ref, space_ref, command_type, request_digest, caller_uid, state,
        import_manifest_digest, build_request_canonical_bytes, import_retry_previous_operation_ref, accepted_authority
    ) VALUES (
        p_operation_ref, command_space_ref, p_command_type, p_request_digest, p_caller_uid, 'accepted',
        incoming_manifest_digest, p_build_request_canonical_bytes, retry_previous_ref, p_authority
    ) RETURNING inserted_operation.accepted_at INTO accepted_time;

    IF p_command_type = 'space.register.v1' THEN
        INSERT INTO kb_control.space_registry (
            space_ref, audience_kind, organization_context_ref, use_context, state,
            access_revision, created_operation_ref
        ) VALUES (
            command_space_ref, p_payload ->> 'audience_kind', p_payload ->> 'organization_context_ref',
            p_payload ->> 'use_context', 'active', 1, p_operation_ref
        );
        change_ref := pg_catalog.uuidv7();
        change_record := pg_catalog.jsonb_build_object(
            'schema_version', 1, 'space_ref', command_space_ref, 'access_revision', 1,
            'change_ref', change_ref, 'change_type', 'space_created', 'object_kind', 'space',
            'object_ref', command_space_ref, 'details', p_payload, 'operation_ref', p_operation_ref,
            'changed_at', accepted_time
        );
        change_bytes := kb_control.canonical_access_change_record_v1(change_record);
        change_digest := pg_catalog.sha256(change_bytes);
        INSERT INTO kb_control.access_change (
            schema_version, space_ref, access_revision, change_ref, change_type, object_kind,
            object_ref, details, operation_ref, changed_at, change_canonical_bytes, change_digest
        ) VALUES (
            1, command_space_ref, 1, change_ref, 'space_created', 'space', command_space_ref::text,
            p_payload, p_operation_ref, accepted_time,
            change_bytes, change_digest
        );
        UPDATE kb_control.operation AS operation
           SET state = 'succeeded', result_digest = p_request_digest,
               completed_at = pg_catalog.clock_timestamp()
         WHERE operation.operation_ref = p_operation_ref;
    ELSIF p_command_type='space.usage_rule.set.v1' THEN
        UPDATE kb_control.space_registry AS registry
           SET usage_rule_revision=current_usage_rule_revision+1,
               usage_rule=CASE WHEN p_payload->'terms'='null'::jsonb THEN NULL ELSE pg_catalog.jsonb_build_object(
                   'terms',p_payload->'terms',
                   'operator_identity_source',p_payload->>'operator_identity_source',
                   'operator_ref',p_payload->>'operator_ref',
                   'operation_ref',p_operation_ref,'confirmed_at',accepted_time,
                   'auto_publish_new_sources',p_payload ? 'auto_publish_new_sources') END
         WHERE registry.space_ref=p_space_ref;
        UPDATE kb_control.operation AS operation SET state='succeeded',result_digest=p_request_digest,
            completed_at=pg_catalog.clock_timestamp() WHERE operation.operation_ref=p_operation_ref;
    ELSIF p_command_type = 'knowledge_version.build.v1' THEN
        build_started_at := pg_catalog.clock_timestamp();
        -- 两种构建均冻结来源评审；仅整空间候选可进入人工发布。
        PERFORM pg_catalog.set_config('kb_control.space_ref',p_space_ref::text,true);
        generated_version_ref := pg_catalog.uuidv7();
        generated_attempt_ref := pg_catalog.uuidv7();
        generated_writer_ref := pg_catalog.uuidv7();
        SELECT input.source_snapshot_ref, input.build_input_digest
          INTO STRICT generated_source_snapshot_ref, generated_build_input_digest
          FROM kb_control.claim_build_attempt(
                   'capture_build_input', p_operation_ref, NULL::uuid, NULL::uuid,
                   NULL::uuid, NULL::bigint, NULL::uuid
               ) AS input
         LIMIT 1;
        -- 空间发布只从已锁定的活动代际取基准。独立构建仍可复用最近一次兼容计算。
        publication_build := kb_control.publication_build_scope_matches_v1(p_operation_ref);
        SELECT pg_catalog.jsonb_build_object(
            'knowledge_version_ref',version.knowledge_version_ref,
            'attempt_ref',base.attempt_ref,'collection_ref',base.collection_ref)
          INTO selected_reuse_base
          FROM kb_control.knowledge_version AS version
          JOIN kb_control.build_attempt AS base ON base.space_ref=version.space_ref
            AND base.attempt_ref=version.accepted_attempt_ref AND base.knowledge_version_ref=version.knowledge_version_ref
         WHERE version.space_ref=p_space_ref AND version.state IN ('ready','active','inactive')
           AND (NOT publication_build
                OR (version.state='active' AND version.knowledge_version_ref=locked_active_version_ref))
           AND base.state='succeeded' AND base.vector_profile_digest=p_vector_profile_digest
           AND NOT EXISTS (SELECT 1 FROM kb_control.deletion_obligation AS removal
               WHERE removal.space_ref=p_space_ref AND removal.target_kind='qdrant_collection'
                 AND removal.target_ref=base.collection_ref)
         ORDER BY base.finished_at DESC,base.attempt_ref DESC LIMIT 1;
        INSERT INTO kb_control.knowledge_version (
            space_ref, knowledge_version_ref, source_snapshot_ref, built_access_revision,
            build_input_digest, state, state_revision, created_operation_ref
        ) VALUES (
            p_space_ref, generated_version_ref, generated_source_snapshot_ref,
            locked_access_revision, generated_build_input_digest,
            'building', 1, p_operation_ref
        );
        INSERT INTO kb_control.build_attempt (
            space_ref, attempt_ref, knowledge_version_ref, state, collection_ref,
            writer_credential_ref, credential_expires_at, heartbeat_boottime_ns,
            created_operation_ref, started_at, vector_profile_digest, reuse_base
        ) VALUES (
            p_space_ref, generated_attempt_ref, generated_version_ref, 'running',
            'kb_' || pg_catalog.replace(p_space_ref::text, '-', '') || '_'
                || pg_catalog.replace(generated_attempt_ref::text, '-', ''),
            generated_writer_ref,
            build_started_at + interval '24 hours', NULL, p_operation_ref, build_started_at,
            p_vector_profile_digest, selected_reuse_base
        );
        -- 先固定本次每份文件的证据包。沿活动基准直接取物理来源，规则或来源换版时重新构建。
        INSERT INTO kb_catalog.file_evidence_member(space_ref,knowledge_version_ref,attempt_ref,source_version_ref,
            origin_version_ref,origin_attempt_ref,file_review_digest,build_input_digest)
        SELECT p_space_ref,generated_version_ref,generated_attempt_ref,file.version_ref,
               coalesce(prior.origin_version_ref,generated_version_ref),coalesce(prior.origin_attempt_ref,generated_attempt_ref),
               file.review_digest,generated_build_input_digest
          FROM kb_control.operation op CROSS JOIN LATERAL jsonb_array_elements(op.build_governance_snapshot->'sources') source(item)
          CROSS JOIN LATERAL (SELECT (source.item->>'source_version_ref')::uuid AS version_ref,
                               sha256(convert_to(source.item::text,'UTF8')) AS review_digest) file
          LEFT JOIN kb_catalog.file_evidence_member prior ON publication_build AND prior.space_ref=p_space_ref
               AND prior.knowledge_version_ref=(selected_reuse_base->>'knowledge_version_ref')::uuid
               AND prior.attempt_ref=(selected_reuse_base->>'attempt_ref')::uuid
               AND prior.source_version_ref=file.version_ref AND prior.file_review_digest=file.review_digest
               AND EXISTS (SELECT 1 FROM kb_catalog.retrieval_manifest manifest
                    WHERE (manifest.space_ref,manifest.knowledge_version_ref,manifest.attempt_ref)=
                          (prior.space_ref,prior.knowledge_version_ref,prior.attempt_ref)
                      AND NOT EXISTS (SELECT 1 FROM jsonb_array_elements(
                           convert_from(manifest.non_retrievable_segments,'UTF8')::jsonb->'segments') segment(item)
                          JOIN kb_catalog.material mat ON (mat.space_ref,mat.material_ref)=
                               (prior.space_ref,(segment.item->>'material_ref')::uuid)
                         WHERE mat.source_version_ref=prior.source_version_ref))
         WHERE op.operation_ref=p_operation_ref;
        -- 同一尝试的集合和限权凭据由同一准备任务创建，独立观察者须核对两项才可领取构建。
        INSERT INTO kb_control.outbox (
            outbox_ref, space_ref, operation_ref, task_type, payload, state
        ) VALUES (
            pg_catalog.uuidv7(), p_space_ref, p_operation_ref, 'kb-qdrant-control-once',
            pg_catalog.jsonb_build_object(
                'action_code', 'writer_credential_issue', 'prepare_collection', true, 'attempt_ref', generated_attempt_ref,
                'collection_ref', 'kb_' || pg_catalog.replace(p_space_ref::text, '-', '') || '_'
                    || pg_catalog.replace(generated_attempt_ref::text, '-', ''),
                'writer_credential_ref', generated_writer_ref,
                'target_ref', generated_writer_ref,
                'credential_expires_at', build_started_at + interval '24 hours'
            ) || CASE WHEN selected_reuse_base IS NULL THEN '{}'::jsonb ELSE pg_catalog.jsonb_build_object(
                'reuse_collection_ref',selected_reuse_base->>'collection_ref') END, 'pending'
        );
        UPDATE kb_control.operation AS operation SET state = 'running'
         WHERE operation.operation_ref = p_operation_ref;
    ELSIF p_command_type = 'knowledge_version.evaluate.v1' THEN
        IF p_authority IS NULL OR pg_catalog.jsonb_typeof(p_model_binding) IS DISTINCT FROM 'object'
           OR pg_catalog.octet_length(p_model_binding::text) > 16384 THEN
            RAISE EXCEPTION USING MESSAGE='evaluation_model_binding_required';
        END IF;
        SELECT version.* INTO target_version
          FROM kb_control.knowledge_version AS version
         WHERE version.space_ref=p_space_ref
           AND version.knowledge_version_ref=(p_payload->>'knowledge_version_ref')::uuid
           AND version.state_revision=(p_payload->>'expected_version_revision')::bigint
           AND version.state IN ('ready','active','inactive')
         FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE='development_evaluation_target_unavailable';
        END IF;
        SELECT (frozen.value->>'source_version_ref')::uuid INTO target_source_version_ref
          FROM kb_control.operation AS build_operation
          CROSS JOIN LATERAL pg_catalog.jsonb_array_elements(
              build_operation.build_governance_snapshot->'sources') AS frozen(value)
         WHERE build_operation.operation_ref=target_version.created_operation_ref
           AND pg_catalog.jsonb_array_length(
               build_operation.build_governance_snapshot->'sources')=1;
        IF target_source_version_ref IS NULL THEN
            RAISE EXCEPTION USING MESSAGE='development_evaluation_document_scope_invalid';
        END IF;
        SELECT attempt.* INTO target_attempt
          FROM kb_control.build_attempt AS attempt
         WHERE attempt.space_ref=p_space_ref
           AND attempt.attempt_ref=target_version.accepted_attempt_ref
           AND attempt.knowledge_version_ref=target_version.knowledge_version_ref
           AND attempt.state='succeeded'
           AND attempt.collection_ref=target_version.collection_ref
           AND attempt.retrieval_manifest_ref IS NOT NULL;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE='development_evaluation_target_unavailable';
        END IF;
        PERFORM 1 FROM kb_control.evaluation_definition AS definition
         WHERE definition.space_ref=p_space_ref
           AND definition.dataset_ref=(p_payload->>'evaluation_dataset_ref')::uuid
           AND definition.definition_digest=pg_catalog.decode(
               pg_catalog.substr(p_payload->>'evaluation_definition_digest',8),'hex')
           AND definition.published_at IS NOT NULL
           AND pg_catalog.convert_from(definition.definition_canonical_bytes,'UTF8')::jsonb
               #>> '{dataset_manifest,dataset_role}'='version_evaluation';
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE='development_evaluation_definition_unavailable';
        END IF;
        IF NOT EXISTS(
            SELECT 1 FROM kb_control.evaluation_definition_object AS sample
             WHERE sample.space_ref=p_space_ref
               AND sample.dataset_ref=(p_payload->>'evaluation_dataset_ref')::uuid
               AND sample.definition_digest=pg_catalog.decode(
                   pg_catalog.substr(p_payload->>'evaluation_definition_digest',8),'hex')
               AND sample.object_kind='sample' AND sample.retired_at IS NULL
        ) OR EXISTS(
            SELECT 1 FROM kb_control.evaluation_definition_object AS object
             WHERE object.space_ref=p_space_ref
               AND object.dataset_ref=(p_payload->>'evaluation_dataset_ref')::uuid
               AND object.definition_digest=pg_catalog.decode(
                   pg_catalog.substr(p_payload->>'evaluation_definition_digest',8),'hex')
               AND object.retired_at IS NULL
               AND object.source_version_refs<>ARRAY[target_source_version_ref]
        ) THEN
            RAISE EXCEPTION USING MESSAGE='development_evaluation_document_scope_invalid';
        END IF;
        INSERT INTO kb_control.outbox(outbox_ref,space_ref,operation_ref,task_type,payload,state)
        VALUES(pg_catalog.uuidv7(),p_space_ref,p_operation_ref,'kb-release-evaluation-once',
            pg_catalog.jsonb_build_object(
                'knowledge_version_ref',target_version.knowledge_version_ref,
                'attempt_ref',target_attempt.attempt_ref,
                'retrieval_manifest_ref',target_attempt.retrieval_manifest_ref,
                'built_access_revision',target_version.built_access_revision,
                'evaluation_access_revision',locked_access_revision,
                'knowledge_version_state_revision',target_version.state_revision,
                'evaluation_dataset_ref',p_payload->>'evaluation_dataset_ref',
                'evaluation_definition_digest',p_payload->>'evaluation_definition_digest',
                'model_binding',p_model_binding
            ),'pending');
        UPDATE kb_control.operation AS operation SET state='running'
         WHERE operation.operation_ref=p_operation_ref;
    ELSIF p_command_type = 'build_attempt.cancel.v1' THEN
        SELECT attempt.* INTO target_attempt
          FROM kb_control.build_attempt AS attempt
         WHERE attempt.space_ref = p_space_ref
           AND attempt.attempt_ref = (p_payload ->> 'attempt_ref')::uuid
           AND attempt.state = 'running'
         FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'build_attempt_state_conflict';
        END IF;
        UPDATE kb_control.build_attempt AS attempt
           SET state = 'revoking'
         WHERE attempt.space_ref = p_space_ref
           AND attempt.attempt_ref = target_attempt.attempt_ref
           AND attempt.state = 'running';
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'build_attempt_cancel_compare_and_swap_conflict';
        END IF;
        INSERT INTO kb_control.outbox (
            outbox_ref, space_ref, operation_ref, task_type, payload, state
        ) VALUES (
            pg_catalog.uuidv7(), p_space_ref, p_operation_ref, 'kb-qdrant-control-once',
            pg_catalog.jsonb_build_object(
                'action_code', 'writer_credential_revoke', 'attempt_ref', target_attempt.attempt_ref,
                'collection_ref', target_attempt.collection_ref,
                'writer_credential_ref', target_attempt.writer_credential_ref,
                'target_ref', target_attempt.writer_credential_ref,
                'terminal_state', 'canceled'
            ), 'pending'
        );
        FOR deletion_target IN
            SELECT DISTINCT deletion_union.target_kind, deletion_union.target_ref
              FROM (
                  SELECT fixed_target.target_kind, fixed_target.target_ref
                    FROM (VALUES
                        ('writer_credential'::text, target_attempt.writer_credential_ref::text),
                        ('build_workspace'::text, target_attempt.attempt_ref::text),
                        ('snapshot_staging'::text, target_attempt.attempt_ref::text),
                        ('cache'::text, target_attempt.attempt_ref::text),
                        ('task_workspace'::text, target_attempt.attempt_ref::text),
                        ('canonical_content'::text, target_attempt.knowledge_version_ref::text),
                        ('qdrant_collection'::text, target_attempt.collection_ref)
                    ) AS fixed_target(target_kind, target_ref)
                  UNION ALL
                  SELECT catalog_target.target_kind, catalog_target.target_ref
                    FROM kb_catalog.process_catalog_deletion_v1(
                             'list_targets', p_space_ref, 'build_attempt',
                             target_attempt.attempt_ref::text,
                             NULL::uuid, NULL::uuid, NULL::text, NULL::text
                         ) AS catalog_target
              ) AS deletion_union
        LOOP
            generated_obligation_ref := pg_catalog.uuidv7();
            generated_outbox_ref := pg_catalog.uuidv7();
            INSERT INTO kb_control.outbox (
                outbox_ref, space_ref, operation_ref, task_type, payload, state
            ) VALUES (
                generated_outbox_ref, p_space_ref, p_operation_ref,
                CASE WHEN deletion_target.target_kind='qdrant_collection'
                     THEN 'kb-qdrant-control-once' ELSE 'kb-deletion-once' END,
                pg_catalog.jsonb_build_object(
                    'action_code', CASE WHEN deletion_target.target_kind='qdrant_collection'
                                        THEN 'collection_delete' ELSE 'delete_target' END,
                    'attempt_ref', target_attempt.attempt_ref,
                    'terminal_reason_code', 'operator_canceled',
                    'obligation_ref', generated_obligation_ref,
                    'space_ref', p_space_ref,
                    'target_kind', deletion_target.target_kind,
                    'target_ref', deletion_target.target_ref,
                    'due_at', accepted_time + interval '24 hours'
                ) || CASE WHEN deletion_target.target_kind='qdrant_collection'
                          THEN pg_catalog.jsonb_build_object('collection_ref',target_attempt.collection_ref)
                          ELSE '{}'::jsonb END, 'pending'
            );
            INSERT INTO kb_control.deletion_obligation (
                obligation_ref, space_ref, trigger_object_kind, trigger_object_ref,
                target_kind, target_ref, due_at, outbox_ref, state, created_operation_ref
            ) VALUES (
                generated_obligation_ref, p_space_ref, 'build_attempt',
                target_attempt.attempt_ref::text, deletion_target.target_kind,
                deletion_target.target_ref, accepted_time + interval '24 hours',
                generated_outbox_ref, 'pending', p_operation_ref
            );
        END LOOP;
        UPDATE kb_control.operation AS operation SET state = 'running'
         WHERE operation.operation_ref = p_operation_ref;
    ELSIF p_command_type IN (
        'knowledge_version.activate.v1', 'knowledge_version.deactivate.v1', 'knowledge_version.delete.v1'
    ) THEN
        SELECT version.* INTO target_version
          FROM kb_control.knowledge_version AS version
         WHERE version.space_ref = p_space_ref
           AND version.knowledge_version_ref = (p_payload ->> 'knowledge_version_ref')::uuid
           AND version.state_revision = (p_payload ->> 'expected_version_revision')::bigint
         FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'knowledge_version_state_conflict';
        END IF;
        IF p_command_type = 'knowledge_version.activate.v1' THEN
            IF (pg_catalog.convert_from((SELECT operation.build_request_canonical_bytes
                FROM kb_control.operation AS operation
                WHERE operation.operation_ref=target_version.created_operation_ref),'UTF8')::jsonb
                #>> '{payload,build_scope}') = 'document' THEN
                RAISE EXCEPTION USING MESSAGE='knowledge_document_build_not_publishable';
            END IF;
            IF (SELECT registry.active_knowledge_version_ref FROM kb_control.space_registry AS registry
                 WHERE registry.space_ref=p_space_ref) IS DISTINCT FROM (p_payload->>'expected_active_knowledge_version_ref')::uuid THEN
                RAISE EXCEPTION USING MESSAGE='knowledge_active_version_conflict';
            END IF;
            PERFORM kb_control.read_build_governance_v1(target_version.created_operation_ref,accepted_time);
            IF EXISTS (SELECT 1 FROM kb_control.deletion_obligation AS own
                        WHERE own.space_ref=p_space_ref AND own.target_kind='qdrant_collection'
                          AND own.target_ref=target_version.collection_ref
                          AND own.trigger_object_kind IN ('space','source_lineage','source_version','knowledge_version')) THEN
                RAISE EXCEPTION USING MESSAGE='knowledge_version_collection_retired';
            END IF;
            IF target_version.state NOT IN ('ready', 'inactive')
               OR target_version.accepted_attempt_ref IS NULL
               OR target_version.collection_ref IS NULL
               OR NOT EXISTS (
                   SELECT 1 FROM kb_catalog.query_retrieval_metadata_v1 AS snapshot
                    WHERE snapshot.space_ref=p_space_ref AND snapshot.record_kind='freshness_snapshot'
                      AND snapshot.record->>'knowledge_version_ref'=target_version.knowledge_version_ref::text
                      AND (snapshot.record->>'access_revision')::bigint BETWEEN target_version.built_access_revision AND locked_access_revision
                      AND (snapshot.record->>'evaluated_at')::timestamptz<=accepted_time
                      AND (snapshot.record->'valid_through'='null'::jsonb
                           OR accepted_time<(snapshot.record->>'valid_through')::timestamptz)
               ) THEN
                RAISE EXCEPTION USING MESSAGE = 'knowledge_version_activation_precondition_failed';
            END IF;
            PERFORM 1
              FROM kb_control.build_attempt AS attempt
             WHERE attempt.space_ref = p_space_ref
               AND attempt.attempt_ref = target_version.accepted_attempt_ref
               AND attempt.knowledge_version_ref = target_version.knowledge_version_ref
               AND attempt.state = 'succeeded'
               AND attempt.collection_ref = target_version.collection_ref
               AND attempt.retrieval_manifest_ref IS NOT NULL
               AND attempt.finished_at IS NOT NULL
               AND EXISTS (
                   SELECT 1 FROM kb_control.outbox AS revoke_task
                    WHERE revoke_task.space_ref = p_space_ref
                      AND revoke_task.operation_ref = target_version.created_operation_ref
                      AND revoke_task.task_type = 'kb-qdrant-control-once'
                      AND revoke_task.payload ->> 'action_code' = 'writer_credential_revoke'
                      AND revoke_task.payload ->> 'writer_credential_ref'
                          = attempt.writer_credential_ref::text
                      AND revoke_task.state = 'succeeded'
               )
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION USING MESSAGE = 'knowledge_version_attempt_or_credential_invalid';
            END IF;
            -- 发布子操作在写活动指针前逐对核对封存成员；事务外的结果核验继续使用同一判据。
            IF EXISTS(SELECT 1 FROM kb_control.publication_step s JOIN kb_control.space_publication run
                ON run.publication_ref=s.publication_ref WHERE s.operation_ref=p_operation_ref AND s.kind='activate'
                AND NOT kb_control.publication_members_match_v1(run.space_ref,target_version.knowledge_version_ref,
                                                                run.snapshot->'sources'))
            THEN RAISE EXCEPTION USING MESSAGE='publication_result_mismatch'; END IF;
            UPDATE kb_control.knowledge_version AS old_version
               SET state = 'inactive', state_revision = old_version.state_revision + 1,
                   deactivated_at = pg_catalog.clock_timestamp()
             WHERE old_version.space_ref = p_space_ref AND old_version.state = 'active'
               AND old_version.knowledge_version_ref <> (p_payload ->> 'knowledge_version_ref')::uuid;
            UPDATE kb_control.knowledge_version AS version
               SET state = 'active', state_revision = version.state_revision + 1,
                   activated_at = pg_catalog.clock_timestamp(), deactivated_at = NULL
             WHERE version.space_ref = p_space_ref
               AND version.knowledge_version_ref = target_version.knowledge_version_ref;
            UPDATE kb_control.space_registry AS registry
               SET active_knowledge_version_ref = target_version.knowledge_version_ref
             WHERE registry.space_ref = p_space_ref;
        ELSIF p_command_type = 'knowledge_version.deactivate.v1' THEN
            IF target_version.state <> 'active' THEN
                RAISE EXCEPTION USING MESSAGE = 'knowledge_version_state_conflict';
            END IF;
            UPDATE kb_control.knowledge_version AS version
               SET state = 'inactive', state_revision = version.state_revision + 1,
                   deactivated_at = pg_catalog.clock_timestamp()
             WHERE version.space_ref = p_space_ref
               AND version.knowledge_version_ref = target_version.knowledge_version_ref;
            UPDATE kb_control.space_registry AS registry SET active_knowledge_version_ref = NULL
             WHERE registry.space_ref = p_space_ref
               AND registry.active_knowledge_version_ref = target_version.knowledge_version_ref;
            IF NOT FOUND THEN
                RAISE EXCEPTION USING MESSAGE = 'knowledge_version_not_active_for_space';
            END IF;
        ELSE
            IF target_version.state NOT IN ('ready', 'failed', 'inactive') THEN
                RAISE EXCEPTION USING MESSAGE = 'knowledge_version_state_conflict';
            END IF;
            -- 版本没有平行的 deleting 状态；operation 与 obligation 是唯一删除中事实。
            -- 聚合器确认所有位置均不存在之前，禁止提前写 deleted/deleted_at。
            FOR deletion_target IN
                SELECT distinct_target.target_kind, distinct_target.target_ref
                  FROM (
                    SELECT DISTINCT deletion_union.target_kind, deletion_union.target_ref
                      FROM (
                      SELECT catalog_target.target_kind, catalog_target.target_ref
                        FROM kb_control.list_governed_deletion_targets_v1(
                                 p_space_ref, 'knowledge_version',
                                 target_version.knowledge_version_ref::text, accepted_time
                             ) AS catalog_target
                      UNION ALL
                      -- 冻结分析可引用已退役版本；应用正文清理是同一删除事务的必要义务。
                      SELECT 'grounded_answer'::text, target_version.knowledge_version_ref::text
                      UNION ALL
                      SELECT postgres_target.target_kind,
                             postgres_target.target_kind || '|knowledge_version|'
                                 || target_version.knowledge_version_ref::text
                        FROM (VALUES
                            ('postgres_relation'::text), ('postgres_wal'::text)
                        ) AS postgres_target(target_kind)
                       WHERE EXISTS (
                           SELECT 1 FROM kb_control.outbox AS evaluation
                            WHERE evaluation.space_ref = p_space_ref
                              AND evaluation.task_type = 'kb-release-evaluation-once'
                              AND evaluation.payload ->> 'knowledge_version_ref'
                                  = target_version.knowledge_version_ref::text
                              AND evaluation.payload ? 'server_verified_result'
                       )
                      ) AS deletion_union
                  ) AS distinct_target
                 ORDER BY pg_catalog.convert_to(distinct_target.target_kind, 'UTF8'),
                          pg_catalog.convert_to(distinct_target.target_ref, 'UTF8')
            LOOP
                generated_obligation_ref := pg_catalog.uuidv7();
                generated_outbox_ref := pg_catalog.uuidv7();
                INSERT INTO kb_control.outbox (
                    outbox_ref, space_ref, operation_ref, task_type, payload, state
                ) VALUES (
                    generated_outbox_ref, p_space_ref, p_operation_ref, 'kb-deletion-once',
                    pg_catalog.jsonb_build_object(
                        'obligation_ref', generated_obligation_ref,
                        'space_ref', p_space_ref,
                        'target_kind', deletion_target.target_kind,
                        'target_ref', deletion_target.target_ref,
                        'due_at', accepted_time + interval '24 hours'
                    ), 'pending'
                );
                INSERT INTO kb_control.deletion_obligation (
                    obligation_ref, space_ref, trigger_object_kind, trigger_object_ref, target_kind,
                    target_ref, due_at, outbox_ref, state, created_operation_ref
                ) VALUES (
                    generated_obligation_ref, p_space_ref, 'knowledge_version',
                    target_version.knowledge_version_ref::text, deletion_target.target_kind,
                    deletion_target.target_ref, accepted_time + interval '24 hours',
                    generated_outbox_ref, 'pending', p_operation_ref
                );
            END LOOP;
        END IF;
        UPDATE kb_control.operation AS operation
           SET state = CASE WHEN p_command_type = 'knowledge_version.delete.v1'
                             THEN 'running' ELSE 'succeeded' END,
               result_digest = CASE WHEN p_command_type = 'knowledge_version.delete.v1'
                                     THEN NULL ELSE p_request_digest END,
               completed_at = CASE WHEN p_command_type = 'knowledge_version.delete.v1'
                                    THEN NULL ELSE pg_catalog.clock_timestamp() END
         WHERE operation.operation_ref = p_operation_ref;
        IF p_command_type='knowledge_version.delete.v1' THEN
            PERFORM kb_control.route_governed_qdrant_deletions_v1(p_space_ref,p_operation_ref);
        END IF;
    ELSIF p_command_type IN (
        'space.close.v1', 'source.revoke.v1', 'source.recycle.v1', 'source.restore.v1', 'source.rights_expire.internal.v1',
        'material_access.assign.v1', 'source_access.assign.v1', 'source.rights.confirm.v1'
    ) THEN
        next_access_revision := p_expected_access_revision + 1;
        change_ref := pg_catalog.uuidv7();
        permission_reduction := true;
        change_details := p_payload;
        IF p_command_type = 'space.close.v1' THEN
            change_type := 'space_closing';
            change_object_kind := 'space';
            change_object_ref := p_space_ref::text;
            deletion_trigger_kind := 'space';
            deletion_trigger_ref := p_space_ref::text;
            deletion_due_at := accepted_time + interval '24 hours';
        ELSIF p_command_type = 'source.revoke.v1' THEN
            PERFORM 1
              FROM kb_catalog.apply_source_access_state(
                  p_space_ref, (p_payload ->> 'source_ref')::uuid, 'inspect_unrevoked'
              );
            IF NOT FOUND THEN
                RAISE EXCEPTION USING MESSAGE = 'source_access_state_conflict';
            END IF;
            change_type := 'source_revoked';
            change_object_kind := 'source';
            change_object_ref := p_payload ->> 'source_ref';
            deletion_trigger_kind := 'source_lineage';
            deletion_trigger_ref := p_payload ->> 'source_ref';
            deletion_due_at := accepted_time + interval '24 hours';
        ELSIF p_command_type = 'source.recycle.v1' THEN
            SELECT * INTO recycled_source FROM kb_catalog.apply_source_access_state(
                p_space_ref, (p_payload ->> 'source_ref')::uuid, 'recycled|' || p_operation_ref::text
            );
            change_type := 'source_recycled';
            change_object_kind := 'source';
            change_object_ref := p_payload ->> 'source_ref';
            change_details := pg_catalog.jsonb_build_object(
                'source_ref', recycled_source.source_ref, 'recycled_at', recycled_source.recycled_at,
                'purge_after', recycled_source.purge_after, 'recycle_operation_ref', recycled_source.recycle_operation_ref
            );
            -- 临时禁读只发布访问变化，不能创建正文或历史回答的永久删除义务。
            deletion_trigger_kind := NULL;
        ELSIF p_command_type = 'source.restore.v1' THEN
            restore_reason:=kb_control.source_restore_reason_v1(
                p_space_ref,(p_payload->>'source_ref')::uuid,pg_catalog.clock_timestamp(),p_authority);
            IF restore_reason IS NOT NULL THEN RAISE EXCEPTION USING MESSAGE=restore_reason; END IF;
            PERFORM kb_catalog.apply_source_access_state(p_space_ref, (p_payload ->> 'source_ref')::uuid, 'restore');
            change_type := 'source_restored';
            change_object_kind := 'source';
            change_object_ref := p_payload ->> 'source_ref';
            permission_reduction := false;
        ELSIF p_command_type='source.rights.confirm.v1' THEN
            change_details:=kb_catalog.confirm_source_rights_v1(p_space_ref,p_operation_ref,
                p_payload->>'operator_identity_source',p_payload->>'operator_ref',
                p_payload->'confirmations',current_usage_rule,
                current_usage_rule_revision,accepted_time,locked_use_context);
            change_type:='source_rights_confirmed';
            change_object_kind:='space'; change_object_ref:=p_space_ref::text;
            permission_reduction:=false; deletion_trigger_kind:=NULL;
        ELSIF p_command_type = 'source.rights_expire.internal.v1' THEN
            PERFORM 1
              FROM kb_catalog.apply_source_access_state(
                  p_space_ref,
                  (p_payload ->> 'source_ref')::uuid,
                  'inspect_rights_expired|'
                      || (p_payload ->> 'source_version_ref')
                      || '|' || (p_payload ->> 'rights_expires_at')
              );
            IF NOT FOUND THEN
                RAISE EXCEPTION USING MESSAGE = 'rights_expiry_server_context_conflict';
            END IF;
            IF (p_payload ->> 'database_observed_at')::timestamptz
                   NOT BETWEEN (p_payload ->> 'rights_expires_at')::timestamptz
                           AND pg_catalog.clock_timestamp() THEN
                RAISE EXCEPTION USING MESSAGE = 'rights_expiry_observed_at_invalid';
            END IF;
            change_type := 'source_rights_expired';
            change_object_kind := 'source';
            change_object_ref := p_payload ->> 'source_ref';
            deletion_trigger_kind := 'source_version';
            deletion_trigger_ref := p_payload ->> 'source_version_ref';
            deletion_due_at :=
                (p_payload ->> 'rights_expires_at')::timestamptz + interval '24 hours';
        ELSIF p_command_type='source_access.assign.v1' THEN
            PERFORM kb_control.register_acl_policy_v1(p_space_ref,
                (SELECT registry.audience_kind FROM kb_control.space_registry registry WHERE registry.space_ref=p_space_ref),
                p_payload->'acl_policy');
            SELECT * INTO STRICT new_policy FROM kb_control.acl_policy policy
             WHERE (policy.space_ref,policy.acl_policy_ref,policy.policy_version)=(p_space_ref,
                 (p_payload#>>'{acl_policy,acl_policy_ref}')::uuid,(p_payload#>>'{acl_policy,policy_version}')::bigint);
            SELECT NOT COALESCE(pg_catalog.bool_and(kb_control.acl_policy_covers_v1(policy,new_policy,accepted_time)),false)
              INTO permission_reduction FROM kb_catalog.source_policy_bindings_v1(
                  p_space_ref,(p_payload->>'source_ref')::uuid) binding
              JOIN kb_control.acl_policy policy
                ON (policy.space_ref,policy.acl_policy_ref,policy.policy_version)=
                   (p_space_ref,binding.acl_policy_ref,binding.acl_policy_version);
            change_type:='source_policy_assigned';
            change_object_kind:='source';
            change_object_ref:=p_payload->>'source_ref';
            change_details:=pg_catalog.jsonb_build_object('source_ref',change_object_ref,
                'acl_policy_ref',new_policy.acl_policy_ref,'acl_policy_version',new_policy.policy_version);
            deletion_trigger_kind:='operation';
            deletion_trigger_ref:=p_operation_ref::text;
            deletion_due_at:=accepted_time + interval '24 hours';
        ELSE
            SELECT * INTO old_binding FROM kb_catalog.assign_material_policy(
                p_space_ref, (p_payload ->> 'material_ref')::uuid,
                (p_payload ->> 'acl_policy_ref')::uuid,
                (p_payload ->> 'acl_policy_version')::bigint, 0, NULL
            );
            SELECT * INTO old_policy FROM kb_control.acl_policy AS policy
             WHERE policy.space_ref = p_space_ref
               AND policy.acl_policy_ref = old_binding.acl_policy_ref
               AND policy.policy_version = old_binding.acl_policy_version;
            SELECT * INTO new_policy FROM kb_control.acl_policy AS policy
             WHERE policy.space_ref = p_space_ref
               AND policy.acl_policy_ref = (p_payload ->> 'acl_policy_ref')::uuid
               AND policy.policy_version = (p_payload ->> 'acl_policy_version')::bigint;
            IF old_policy.space_ref IS NULL OR new_policy.space_ref IS NULL THEN
                RAISE EXCEPTION USING MESSAGE = 'material_policy_identity_invalid';
            END IF;
            IF (old_binding.acl_policy_ref, old_binding.acl_policy_version)
               = (new_policy.acl_policy_ref, new_policy.policy_version) THEN
                UPDATE kb_control.operation AS operation
                   SET state = 'succeeded', result_digest = p_request_digest,
                       completed_at = pg_catalog.clock_timestamp()
                 WHERE operation.operation_ref = p_operation_ref;
                RETURN QUERY
                SELECT operation.operation_ref, operation.state, operation.result_digest,
                       operation.failure_code, operation.accepted_at, operation.completed_at,
                       NULL::uuid, NULL::timestamptz, NULL::timestamptz,
                       NULL::jsonb, NULL::jsonb
                  FROM kb_control.operation AS operation
                 WHERE operation.operation_ref = p_operation_ref;
                PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(call_space_setting,''),true);
                RETURN;
            END IF;
            permission_reduction := NOT kb_control.acl_policy_covers_v1(old_policy,new_policy,accepted_time);
            change_type := 'material_policy_assigned';
            change_object_kind := 'material';
            change_object_ref := p_payload ->> 'material_ref';
            deletion_trigger_kind := 'operation';
            deletion_trigger_ref := p_operation_ref::text;
            deletion_due_at := accepted_time + interval '24 hours';
        END IF;
        change_record := pg_catalog.jsonb_build_object(
            'schema_version', 1, 'space_ref', p_space_ref,
            'access_revision', next_access_revision, 'change_ref', change_ref,
            'change_type', change_type, 'object_kind', change_object_kind,
            'object_ref', change_object_ref, 'details', change_details,
            'operation_ref', p_operation_ref, 'changed_at', accepted_time
        );
        change_bytes := kb_control.canonical_access_change_record_v1(change_record);
        change_digest := pg_catalog.sha256(change_bytes);
        IF permission_reduction AND deletion_trigger_kind IS NOT NULL THEN
            -- 评测正文也属于来源衍生内容；回收没有永久删除触发对象，因此不会走这里。
            UPDATE kb_control.evaluation_definition_object AS item SET retired_at=accepted_time
             WHERE item.space_ref=p_space_ref AND item.retired_at IS NULL AND (
                 deletion_trigger_kind='space'
                 OR (deletion_trigger_kind='source_version' AND deletion_trigger_ref::uuid=ANY(item.source_version_refs))
                 OR (deletion_trigger_kind='source_lineage' AND deletion_trigger_ref::uuid=ANY(item.source_refs))
             );
            UPDATE kb_control.evaluation_run_axis AS item SET retired_at=accepted_time
             WHERE item.space_ref=p_space_ref AND item.retired_at IS NULL AND (
                 deletion_trigger_kind='space'
                 OR (deletion_trigger_kind='source_version' AND deletion_trigger_ref::uuid=ANY(item.source_version_refs))
                 OR (deletion_trigger_kind='source_lineage' AND deletion_trigger_ref::uuid=ANY(item.source_refs))
             );
            DELETE FROM kb_control.evaluation_content AS content
             WHERE content.space_ref=p_space_ref AND EXISTS (
                SELECT 1 FROM kb_control.evaluation_definition_object AS item
                 WHERE item.space_ref=p_space_ref AND item.content_digest=content.content_digest
                   AND item.retired_at=accepted_time
                UNION ALL
                SELECT 1 FROM kb_control.evaluation_run_axis AS item
                 WHERE item.space_ref=p_space_ref AND item.content_digest=content.content_digest
                   AND item.retired_at=accepted_time
             ) AND NOT kb_control.evaluation_content_retained_v1(p_space_ref,content.content_digest);
            FOR deletion_target IN
                SELECT DISTINCT deletion_union.target_kind, deletion_union.target_ref
                  FROM (
                    SELECT fixed_target.target_kind, fixed_target.target_ref
                      FROM (VALUES
                          ('cache'::text, deletion_trigger_ref),
                          ('grounded_answer'::text, deletion_trigger_ref)
                      ) AS fixed_target(target_kind, target_ref)
                     WHERE deletion_trigger_kind IN ('space', 'source_lineage', 'source_version', 'operation')
                    UNION ALL
                    SELECT catalog_target.target_kind, catalog_target.target_ref
                      FROM kb_control.list_governed_deletion_targets_v1(
                               p_space_ref, deletion_trigger_kind,deletion_trigger_ref,accepted_time
                           ) AS catalog_target
                  ) AS deletion_union
            LOOP
                generated_obligation_ref := pg_catalog.uuidv7();
                generated_outbox_ref := pg_catalog.uuidv7();
                INSERT INTO kb_control.outbox (
                    outbox_ref, space_ref, operation_ref, task_type, payload, state
                ) VALUES (
                    generated_outbox_ref, p_space_ref, p_operation_ref, 'kb-deletion-once',
                    pg_catalog.jsonb_build_object(
                        'obligation_ref', generated_obligation_ref,
                        'space_ref', p_space_ref,
                        'target_kind', deletion_target.target_kind,
                        'target_ref', deletion_target.target_ref,
                        'due_at', deletion_due_at
                    ), 'pending'
                );
                INSERT INTO kb_control.deletion_obligation (
                    obligation_ref, space_ref, trigger_object_kind, trigger_object_ref,
                    target_kind, target_ref, due_at, outbox_ref, state, created_operation_ref
                ) VALUES (
                    generated_obligation_ref, p_space_ref, deletion_trigger_kind,
                    deletion_trigger_ref, deletion_target.target_kind, deletion_target.target_ref,
                    deletion_due_at, generated_outbox_ref,
                    'pending', p_operation_ref
                );
            END LOOP;
            PERFORM kb_control.route_governed_qdrant_deletions_v1(p_space_ref,p_operation_ref);
        END IF;
        UPDATE kb_control.operation AS operation SET state = 'running'
         WHERE operation.operation_ref = p_operation_ref;
        PERFORM kb_control.stage_access_change_v1(change_record, p_request_digest);
    ELSIF p_command_type IN (
        'backup.create.v1', 'backup.verify.v1', 'restore.initialize.v1', 'restore.verify.v1'
    ) THEN
        IF p_command_type IN ('backup.verify.v1', 'restore.verify.v1') THEN
            SELECT backup.* INTO selected_backup
              FROM kb_control.backup_set AS backup
             WHERE backup.backup_set_ref = (p_payload ->> 'backup_set_ref')::uuid
               AND backup.state IN ('complete', 'verified')
               AND NOT EXISTS (
                   SELECT 1
                     FROM kb_control.outbox AS retention_task
                    WHERE retention_task.task_type = 'kb-backup-retention-once'
                      AND retention_task.state = 'succeeded'
                      AND retention_task.payload ->> 'backup_set_ref'
                          = backup.backup_set_ref::text
               )
             FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION USING MESSAGE = 'backup_set_not_serviceable';
            END IF;
        ELSIF p_command_type = 'restore.initialize.v1' THEN
            PERFORM 1 FROM kb_control.recovery_check AS recovery
              JOIN kb_control.backup_set AS backup
                ON backup.backup_set_ref = recovery.backup_set_ref
             WHERE recovery.recovery_check_ref = (p_payload ->> 'recovery_check_ref')::uuid
               AND recovery.state = 'verified' AND recovery.required_data_complete
               AND backup.state = 'verified'
               AND NOT EXISTS (
                   SELECT 1
                     FROM kb_control.outbox AS retention_task
                    WHERE retention_task.task_type = 'kb-backup-retention-once'
                      AND retention_task.state = 'succeeded'
                      AND retention_task.payload ->> 'backup_set_ref'
                          = backup.backup_set_ref::text
               )
             FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION USING MESSAGE = 'recovery_check_not_serviceable';
            END IF;
        END IF;
        IF p_command_type = 'backup.create.v1' THEN
            IF EXISTS (
                SELECT 1
                  FROM kb_control.space_registry AS registry
                  CROSS JOIN LATERAL (
                      SELECT pg_catalog.count(*) AS revision_count,
                             pg_catalog.min(change.access_revision) AS first_revision,
                             pg_catalog.max(change.access_revision) AS last_revision
                        FROM kb_control.access_change AS change
                       WHERE change.space_ref = registry.space_ref
                  ) AS history
                 WHERE history.revision_count IS DISTINCT FROM registry.access_revision
                    OR history.first_revision IS DISTINCT FROM 1
                    OR history.last_revision IS DISTINCT FROM registry.access_revision
            ) OR (NOT EXISTS (SELECT 1 FROM kb_control.backup_set) AND EXISTS (
                SELECT 1 FROM kb_control.access_change AS change
                 WHERE NOT kb_control.access_change_has_remote_copy_v1(change.space_ref, change.access_revision)
            )) OR EXISTS (
                SELECT 1 FROM kb_control.outbox WHERE task_type = 'kb-access-change-publish-once' AND state <> 'succeeded'
            ) OR EXISTS (SELECT 1 FROM kb_control.space_registry WHERE pending_access_revision IS NOT NULL) THEN
                RAISE EXCEPTION USING MESSAGE = 'backup_access_state_baseline_unpublished';
            END IF;
            INSERT INTO kb_control.backup_set (
                schema_version, backup_set_ref,
                space_inventory_canonical_bytes, space_inventory_digest,
                source_inventory_canonical_bytes, source_inventory_digest,
                artifact_inventory_canonical_bytes, artifact_inventory_digest,
                content_pin_deadline, state, created_operation_ref, created_at
            ) VALUES (
                1, generated_backup_set_ref,
                p_space_inventory_canonical_bytes, space_inventory_digest,
                p_source_inventory_canonical_bytes, source_inventory_digest,
                p_artifact_inventory_canonical_bytes, artifact_inventory_digest,
                content_pin_deadline, 'creating', p_operation_ref, captured_time
            );
            INSERT INTO kb_control.outbox (
                outbox_ref, space_ref, operation_ref, task_type, payload, state
            ) VALUES (
                pg_catalog.uuidv7(), NULL, p_operation_ref, 'kb-postgres-backup-once',
                pg_catalog.jsonb_build_object(
                    'backup_set_ref', generated_backup_set_ref,
                    'space_inventory_digest',
                        p_verified_internal_context ->> 'space_inventory_digest',
                    'source_inventory_digest',
                        p_verified_internal_context ->> 'source_inventory_digest',
                    'artifact_inventory_digest',
                        p_verified_internal_context ->> 'artifact_inventory_digest'
                ), 'pending'
            );
        ELSIF p_command_type IN ('backup.verify.v1', 'restore.verify.v1') THEN
            generated_recovery_check_ref := pg_catalog.uuidv7();
            generated_isolated_target_ref := '/srv/lyraflock-kb-restore/' || p_operation_ref::text;
            SELECT publish_task.payload #>> '{server_verified_result,repository_snapshot_ref}'
              INTO access_repository_snapshot_ref
              FROM kb_control.outbox AS publish_task
             WHERE publish_task.task_type = 'kb-access-change-publish-once'
               AND publish_task.state = 'succeeded'
               AND publish_task.payload #>> '{server_verified_result,repository_snapshot_ref}'
                   IS NOT NULL
             ORDER BY publish_task.completed_at DESC, publish_task.outbox_ref DESC
             LIMIT 1;
            IF access_repository_snapshot_ref IS NULL THEN
                RAISE EXCEPTION USING MESSAGE = 'restore_access_change_snapshot_missing';
            END IF;
            restore_server_context := pg_catalog.jsonb_build_object(
                'backup_set_ref', selected_backup.backup_set_ref,
                'recovery_check_ref', generated_recovery_check_ref,
                'isolated_target_ref', generated_isolated_target_ref,
                'staging_ref', generated_isolated_target_ref,
                'repository_snapshot_ref', selected_backup.repository_snapshot_ref,
                'access_change_repository_snapshot_ref', access_repository_snapshot_ref,
                'postgres_backup_ref', selected_backup.postgres_backup_ref,
                'space_inventory_ref',
                    'backup-set/' || selected_backup.backup_set_ref::text
                        || '/space-inventory.json',
                'space_inventory_digest',
                    'sha256:' || pg_catalog.encode(selected_backup.space_inventory_digest, 'hex'),
                'source_inventory_ref', selected_backup.source_inventory_repository_ref,
                'source_inventory_digest',
                    'sha256:' || pg_catalog.encode(selected_backup.source_inventory_digest, 'hex'),
                'artifact_inventory_ref', selected_backup.artifact_inventory_repository_ref,
                'artifact_inventory_digest',
                    'sha256:' || pg_catalog.encode(selected_backup.artifact_inventory_digest, 'hex')
            );
            INSERT INTO kb_control.outbox (outbox_ref, operation_ref, task_type, payload, state)
            VALUES (
                pg_catalog.uuidv7(), p_operation_ref, 'kb-restic-restore-once',
                pg_catalog.jsonb_build_object(
                    'backup_set_ref', p_payload ->> 'backup_set_ref',
                    'recovery_check_ref', generated_recovery_check_ref,
                    'isolated_target_ref', generated_isolated_target_ref,
                    'applied_space_inventory_staging_ref',
                        generated_isolated_target_ref || '/verification/applied-space-inventory.json',
                    'server_context', restore_server_context,
                    'stage_chain', '[]'::jsonb
                ), 'pending'
            );
        ELSE
            UPDATE kb_control.operation AS operation
               SET state = 'succeeded', result_digest = p_request_digest,
                   completed_at = pg_catalog.clock_timestamp()
             WHERE operation.operation_ref = p_operation_ref;
        END IF;
        IF p_command_type <> 'restore.initialize.v1' THEN
            UPDATE kb_control.operation AS operation SET state = 'running'
             WHERE operation.operation_ref = p_operation_ref;
        END IF;
    ELSE
        -- import_package.accept.v1 保持 accepted，直到唯一资料导入父任务原子领取。
        NULL;
    END IF;

    RETURN QUERY
    SELECT operation.operation_ref, operation.state, operation.result_digest,
           operation.failure_code, operation.accepted_at, operation.completed_at,
           NULL::uuid, NULL::timestamptz, NULL::timestamptz,
           NULL::jsonb, NULL::jsonb
      FROM kb_control.operation AS operation
     WHERE operation.operation_ref = p_operation_ref;
    PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(call_space_setting,''),true);
EXCEPTION
    WHEN OTHERS THEN
        IF backup_space_setting_changed THEN
            PERFORM pg_catalog.set_config(
                'kb_control.space_ref', COALESCE(previous_space_setting, ''), true
            );
        END IF;
        PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(call_space_setting,''),true);
        RAISE;
END;
$_$;


ALTER FUNCTION kb_control.apply_administrative_command_v1(p_action_code text, p_operation_ref uuid, p_space_ref uuid, p_command_type text, p_request_digest bytea, p_caller_uid bigint, p_expected_access_revision bigint, p_payload jsonb, p_verified_internal_context jsonb, p_space_inventory_canonical_bytes bytea, p_source_inventory_canonical_bytes bytea, p_artifact_inventory_canonical_bytes bytea, p_build_request_canonical_bytes bytea, p_vector_profile_digest bytea, p_authority jsonb, p_model_binding jsonb) OWNER TO kb_control_owner;

--
