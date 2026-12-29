-- Name: complete_outbox_task_v1(uuid, text, bytea, jsonb, bytea, timestamp with time zone); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.complete_outbox_task_v1(p_outbox_ref uuid, p_terminal_state text, p_external_result_digest bytea, p_verified_result jsonb, p_verified_persistence_bytes bytea, p_next_attempt_at timestamp with time zone) RETURNS SETOF kb_control.outbox
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $_$
DECLARE
    locked_task kb_control.outbox%ROWTYPE;
    initial_candidate kb_control.outbox%ROWTYPE;
    completed_task kb_control.outbox%ROWTYPE;
    deletion_row kb_control.deletion_obligation%ROWTYPE;
    deletion_result jsonb;
    retirement_wal_file text;
    alias_prior_space text;
    alias_residue boolean;
    backup_row kb_control.backup_set%ROWTYPE;
    canceled_build_operation_ref uuid;
    canceled_knowledge_version_ref uuid;
    result_keys text[];
    expected_result_keys text[];
    dependency jsonb;
    preparation jsonb;
    residue_path text;
    applied_inventory_document jsonb;
    reconcile_only boolean;
    computed_next_attempt_at timestamptz;
    application_interrupted boolean:=false;
    postgres_incomplete boolean:=false;
    recovery_state text;
    recovery_required_data_complete boolean;
    successor_payload jsonb;
    successor_chain jsonb;
    aggregate_operation_type text;
    second_change_ref uuid;
    second_change_record jsonb;
    next_revision bigint;
BEGIN
    IF p_terminal_state IS NULL
       OR p_terminal_state NOT IN ('succeeded', 'failed', 'result_unknown') THEN
        RAISE EXCEPTION USING MESSAGE = 'outbox_terminal_state_invalid';
    END IF;
    SELECT task.* INTO STRICT initial_candidate FROM kb_control.outbox AS task WHERE task.outbox_ref=p_outbox_ref;
    IF initial_candidate.task_type IN ('kb-access-change-publish-once','kb-qdrant-control-once') THEN
        PERFORM pg_catalog.pg_advisory_xact_lock_shared(1230263115,1112944691);
    END IF;
    IF initial_candidate.space_ref IS NOT NULL
       AND (initial_candidate.task_type='kb-deletion-once' OR initial_candidate.payload ? 'obligation_ref') THEN
        PERFORM 1 FROM kb_control.space_registry WHERE space_ref=initial_candidate.space_ref FOR UPDATE;
        IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='outbox_space_binding_conflict'; END IF;
    END IF;
    SELECT task.* INTO locked_task
      FROM kb_control.outbox AS task
     WHERE task.outbox_ref = p_outbox_ref
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING MESSAGE = 'outbox_state_conflict';
    END IF;
    IF (locked_task.space_ref,locked_task.operation_ref,locked_task.task_type)
       IS DISTINCT FROM (initial_candidate.space_ref,initial_candidate.operation_ref,initial_candidate.task_type) THEN
        RAISE EXCEPTION USING MESSAGE='outbox_space_binding_conflict';
    END IF;
    IF locked_task.task_type = 'kb-deletion-once'
       AND SESSION_USER NOT IN (
           'kb_control_service', 'kb_control_owner', 'kb_migrator'
       ) THEN
        RAISE EXCEPTION USING MESSAGE = 'deletion_task_caller_forbidden';
    END IF;
    IF locked_task.state IN ('succeeded', 'failed') THEN
        IF locked_task.state IS DISTINCT FROM p_terminal_state
           OR locked_task.external_result_digest IS DISTINCT FROM p_external_result_digest THEN
            RAISE EXCEPTION USING MESSAGE = 'outbox_terminal_replay_digest_mismatch';
        END IF;
        RETURN NEXT locked_task;
        RETURN;
    ELSIF locked_task.state = 'result_unknown'
       AND p_terminal_state = 'result_unknown'
       AND p_external_result_digest IS NULL THEN
        RETURN NEXT locked_task;
        RETURN;
    ELSIF locked_task.state <> 'running' THEN
        RAISE EXCEPTION USING MESSAGE = 'outbox_state_conflict';
    END IF;
    IF pg_catalog.jsonb_typeof(locked_task.payload -> 'reconciliation')
           IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION USING MESSAGE = 'outbox_claim_context_missing';
    END IF;
    SELECT COALESCE(
               pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')),
               ARRAY[]::text[]
           )
      INTO result_keys
      FROM pg_catalog.jsonb_object_keys(
          locked_task.payload -> 'reconciliation'
      ) AS reconciliation_key(key);
    IF pg_catalog.jsonb_typeof(
              locked_task.payload #> '{reconciliation,claimed_at}'
          ) IS DISTINCT FROM 'string'
       OR (locked_task.payload #>> '{reconciliation,claimed_at}')::timestamptz IS NULL
       OR (
           result_keys IS DISTINCT FROM ARRAY['claimed_at']::text[]
           AND result_keys IS DISTINCT FROM ARRAY['claimed_at', 'reconcile_only']::text[]
       )
       OR (
           result_keys = ARRAY['claimed_at', 'reconcile_only']::text[]
           AND locked_task.payload #> '{reconciliation,reconcile_only}'
               IS DISTINCT FROM 'true'::jsonb
       ) THEN
        RAISE EXCEPTION USING MESSAGE = 'outbox_claim_context_missing';
    END IF;
    reconcile_only := result_keys = ARRAY['claimed_at', 'reconcile_only']::text[];
    IF locked_task.task_type IN ('kb-access-change-publish-once', 'kb-qdrant-control-once') THEN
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
    END IF;
    IF pg_catalog.jsonb_typeof(p_verified_result) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION USING MESSAGE = 'outbox_verified_result_not_object';
    END IF;
    application_interrupted:=p_terminal_state='failed' AND locked_task.task_type='kb-deletion-once'
        AND COALESCE(locked_task.payload->>'target_kind' IN ('cache','grounded_answer'),false)
        AND p_verified_result->'terminated_incomplete'='true'::jsonb;
    -- 独立只读回查如实保留未完成结果，不能将部分维护解释为副作用从未发生。
    postgres_incomplete:=COALESCE(reconcile_only AND locked_task.task_type='kb-deletion-once'
        AND locked_task.payload->>'target_kind' IN ('postgres_relation','postgres_wal','identifier_alias')
        AND p_verified_result=pg_catalog.jsonb_build_object(
            'absence_probe_digest',p_verified_result->>'absence_probe_digest',
            'obligation_ref',locked_task.payload->>'obligation_ref',
            'target_kind',locked_task.payload->>'target_kind',
            'target_ref',locked_task.payload->>'target_ref','target_absent',false)
        AND p_verified_result->>'absence_probe_digest' ~ '^sha256:[0-9a-f]{64}$',false);
    IF p_terminal_state = 'result_unknown' THEN
        IF p_verified_result <> '{}'::jsonb
           OR p_verified_persistence_bytes IS NOT NULL
           OR p_external_result_digest IS NOT NULL
           OR p_next_attempt_at IS NOT NULL THEN
            RAISE EXCEPTION USING MESSAGE = 'outbox_non_success_result_contract_invalid';
        END IF;
    ELSIF p_terminal_state = 'failed' THEN
        IF application_interrupted THEN
            IF p_verified_persistence_bytes IS NOT NULL OR p_next_attempt_at IS NOT NULL THEN
                RAISE EXCEPTION USING MESSAGE='application_interruption_result_contract_invalid';
            END IF;
            PERFORM kb_control.require_application_interruption_v1(locked_task,p_verified_result,p_external_result_digest);
            computed_next_attempt_at:=pg_catalog.clock_timestamp()+interval '60 seconds';
        ELSE
        IF p_verified_persistence_bytes IS NOT NULL
           OR pg_catalog.octet_length(p_external_result_digest) IS DISTINCT FROM 32
           OR p_next_attempt_at IS NOT NULL
           OR (
               reconcile_only
               AND p_verified_result IS DISTINCT FROM
                   '{"effect_absent": true, "reconcile_only": true}'::jsonb
               AND NOT postgres_incomplete
           )
           OR (NOT reconcile_only AND p_verified_result <> '{}'::jsonb) THEN
            RAISE EXCEPTION USING MESSAGE = 'outbox_failed_result_contract_invalid';
        END IF;
        computed_next_attempt_at := CASE
            WHEN reconcile_only THEN pg_catalog.clock_timestamp()
                + LEAST(
                    interval '15 minutes',
                    interval '30 seconds' * pg_catalog.power(
                        2::double precision,
                        LEAST(locked_task.attempt_count, 5)::double precision
                    )
                )
            ELSE NULL
        END;
        END IF;
    ELSE
        IF pg_catalog.octet_length(p_external_result_digest) IS DISTINCT FROM 32
           OR p_next_attempt_at IS NOT NULL THEN
            RAISE EXCEPTION USING MESSAGE = 'outbox_success_digest_invalid';
        END IF;
        SELECT COALESCE(pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')), ARRAY[]::text[])
          INTO result_keys
          FROM pg_catalog.jsonb_object_keys(p_verified_result) AS result_key(key);
        expected_result_keys := CASE locked_task.task_type
            WHEN 'kb-access-change-publish-once' THEN ARRAY[
                'access_revision', 'readback_digest', 'readback_matches', 'record_digest',
                'repository_snapshot_ref', 'space_ref'
            ]::text[]
            WHEN 'kb-backup-retention-once' THEN ARRAY[
                'expired_snapshot_inventory_digest', 'forget_prune_result_digest',
                'post_inventory_digest', 'repository_id', 'retention_policy_matches'
            ]::text[]
            WHEN 'kb-deletion-once' THEN CASE
                WHEN locked_task.payload ? 'server_governance_context'
                     AND locked_task.payload->>'target_kind' IN ('cache','grounded_answer') THEN ARRAY['application_database_identity_digest','cleanup_revision','completed_at','deletion_obligation_ref','external_record_inventory_digest','logical_record_inventory_digest','new_backup_safe_after','physical_inventory_digest','relation_rewrite_inventory_digest','result_digest','wal_retired_through']::text[]
                ELSE ARRAY['absence_probe_digest','obligation_ref','target_absent','target_kind','target_ref']::text[]
            END
            WHEN 'kb-postgres-backup-once' THEN ARRAY[
                'backup_manifest_digest', 'backup_set_ref', 'pg_verifybackup_result_digest',
                'postgres_backup_ref', 'verification_passed', 'wal_range_digest'
            ]::text[]
            WHEN 'kb-postgres-restore-verify-once' THEN ARRAY[
                'backup_set_ref', 'consistency_probe_digest', 'database_identity_digest',
                'isolated_restore_passed', 'pg_verifybackup_result_digest',
                'schema_inventory_digest'
            ]::text[]
            WHEN 'kb-qdrant-control-once' THEN CASE
                WHEN locked_task.payload ->> 'action_code' = 'writer_credential_revoke'
                    THEN ARRAY[
                        'action_code', 'attempt_ref', 'collection_ref',
                        'collection_schema_digest', 'observed_postcondition_digest',
                        'point_evidence_inventory_digest', 'qdrant_record_count',
                        'qdrant_record_inventory_digest', 'requested_postcondition_matches',
                        'target_ref', 'writer_credential_negative_probe_verified',
                        'writer_credential_ref'
                    ]::text[]
                ELSE ARRAY[
                    'action_code', 'observed_postcondition_digest',
                    'requested_postcondition_matches', 'target_ref'
                ]::text[]
            END
            WHEN 'kb-qdrant-restore-verify-once' THEN ARRAY[
                'backup_set_ref', 'collection_inventory_digest', 'isolated_restore_passed',
                'manifest_probe_digest', 'payload_vector_probe_digest'
            ]::text[]
            WHEN 'kb-qdrant-snapshot-once' THEN ARRAY[
                'all_active_spaces_present', 'backup_set_ref',
                'snapshot_inventory_digest', 'snapshot_readback_digest'
            ]::text[]
            WHEN 'kb-recovery-verify-once' THEN ARRAY[
                'access_change_replay_digest', 'access_revision_digest',
                'anti_resurrection_probe_digest', 'applied_space_inventory_digest',
                'applied_space_inventory_staging_ref', 'backup_set_ref',
                'isolated_target_ref', 'outbox_reconciliation_digest',
                'recovery_check_ref', 'required_data_complete', 'verification_state'
            ]::text[]
            WHEN 'kb-backup-once' THEN ARRAY[
                'artifact_inventory_repository_ref', 'backup_set_ref', 'complete_member_match',
                'readback_digest', 'repository_member_inventory_digest',
                'repository_snapshot_ref', 'sealed_staging_digest',
                'source_inventory_repository_ref'
            ]::text[]
            WHEN 'kb-restic-restore-once' THEN ARRAY[
                'access_change_snapshot_ref', 'backup_repository_snapshot_ref',
                'backup_set_ref', 'decrypt_and_readback_passed',
                'download_inventory_digest', 'full_readback_digest'
            ]::text[]
            WHEN 'kb-release-evaluation-once' THEN ARRAY[
                'evaluation_definition_digest', 'evaluation_target_identity_digest',
                'execution_receipt_digest', 'run_ref'
            ]::text[]
            ELSE NULL
        END;
        IF expected_result_keys IS NULL OR result_keys IS DISTINCT FROM expected_result_keys THEN
            RAISE EXCEPTION USING MESSAGE = 'outbox_verified_result_fields_invalid';
        END IF;
        IF (locked_task.task_type IN ('kb-recovery-verify-once','kb-release-evaluation-once'))
           IS DISTINCT FROM (p_verified_persistence_bytes IS NOT NULL) THEN
            RAISE EXCEPTION USING MESSAGE = 'outbox_verified_persistence_bytes_invalid';
        END IF;
    END IF;

    IF p_terminal_state = 'succeeded'
       AND locked_task.task_type = 'kb-qdrant-control-once'
       AND (
           p_verified_result ->> 'action_code'
               IS DISTINCT FROM locked_task.payload ->> 'action_code'
           OR p_verified_result ->> 'target_ref'
               IS DISTINCT FROM locked_task.payload ->> 'target_ref'
           OR p_verified_result -> 'requested_postcondition_matches'
               IS DISTINCT FROM pg_catalog.to_jsonb(true)
           OR (
               locked_task.payload ->> 'action_code' = 'writer_credential_revoke'
               AND (
                   locked_task.payload ->> 'target_ref'
                       IS DISTINCT FROM locked_task.payload ->> 'writer_credential_ref'
                   OR p_verified_result ->> 'attempt_ref'
                       IS DISTINCT FROM locked_task.payload ->> 'attempt_ref'
                   OR p_verified_result ->> 'collection_ref'
                       IS DISTINCT FROM locked_task.payload ->> 'collection_ref'
                   OR p_verified_result ->> 'writer_credential_ref'
                       IS DISTINCT FROM locked_task.payload ->> 'writer_credential_ref'
                   OR p_verified_result -> 'writer_credential_negative_probe_verified'
                       IS DISTINCT FROM pg_catalog.to_jsonb(true)
               )
           )
       ) THEN
        RAISE EXCEPTION USING MESSAGE = 'qdrant_control_verified_result_invalid';
    END IF;

    IF p_terminal_state = 'failed' AND NOT reconcile_only
       AND locked_task.task_type IN (
           'kb-postgres-backup-once', 'kb-qdrant-snapshot-once', 'kb-backup-once'
       ) THEN
        IF locked_task.payload ->> 'backup_set_ref' IS NULL THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_terminal_task_binding_missing';
        END IF;
        PERFORM pg_catalog.pg_advisory_xact_lock(1230263115, 1112944691);
        UPDATE kb_control.backup_set AS backup
           SET state = 'failed'
         WHERE backup.backup_set_ref = (locked_task.payload ->> 'backup_set_ref')::uuid
           AND backup.created_operation_ref = locked_task.operation_ref
           AND backup.state = 'creating';
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_terminal_state_conflict';
        END IF;
    END IF;

    UPDATE kb_control.outbox AS task
       SET state = p_terminal_state,
           external_result_digest = p_external_result_digest,
           next_attempt_at = CASE
               WHEN p_terminal_state = 'failed' THEN computed_next_attempt_at
               ELSE NULL
           END,
           completed_at = CASE WHEN p_terminal_state IN ('succeeded', 'failed')
                               THEN pg_catalog.clock_timestamp() ELSE NULL END,
           payload = CASE
               WHEN p_terminal_state = 'succeeded' OR application_interrupted THEN pg_catalog.jsonb_set(
                   task.payload, '{server_verified_result}', p_verified_result, true
               )
               ELSE task.payload
           END
     WHERE task.outbox_ref = p_outbox_ref AND task.state = 'running'
    RETURNING task.* INTO completed_task;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING MESSAGE = 'outbox_state_conflict';
    END IF;
    IF p_terminal_state = 'succeeded' AND reconcile_only
       AND completed_task.payload->>'target_kind' IS DISTINCT FROM 'publication_cas' THEN
        UPDATE kb_control.operation AS operation
           SET state = 'running', result_digest = NULL,
               failure_code = NULL, completed_at = NULL
         WHERE operation.operation_ref = completed_task.operation_ref
           AND operation.state = 'result_unknown';
    END IF;

    IF p_terminal_state = 'succeeded'
       AND completed_task.task_type = 'kb-access-change-publish-once' THEN
        -- 远端独立回读与本机 pending 采用必须和 outbox 成功或失败状态处于同一事务；
        -- 任一步失败都会回滚上面的 succeeded，避免产生无可重领的半完成行。
        next_revision := kb_control.finalize_access_change_publish_v1(
            completed_task.space_ref,
            completed_task.operation_ref,
            completed_task.outbox_ref,
            p_external_result_digest
        );
        IF next_revision::text IS DISTINCT FROM p_verified_result ->> 'access_revision' THEN
            RAISE EXCEPTION USING MESSAGE = 'access_change_finalize_revision_mismatch';
        END IF;
    END IF;

    IF p_terminal_state = 'succeeded'
       AND completed_task.task_type = 'kb-qdrant-control-once'
       AND (
           p_verified_result ->> 'action_code'
               IS DISTINCT FROM completed_task.payload ->> 'action_code'
           OR p_verified_result ->> 'target_ref'
               IS DISTINCT FROM completed_task.payload ->> 'target_ref'
           OR (p_verified_result ->> 'requested_postcondition_matches')::boolean
               IS DISTINCT FROM true
       ) THEN
        RAISE EXCEPTION USING MESSAGE = 'qdrant_control_verified_result_invalid';
    END IF;
    IF p_terminal_state = 'succeeded'
       AND completed_task.task_type IN (
           'kb-restic-restore-once', 'kb-postgres-restore-verify-once',
           'kb-qdrant-restore-verify-once'
       ) THEN
        IF pg_catalog.jsonb_typeof(completed_task.payload -> 'server_context')
               IS DISTINCT FROM 'object'
           OR pg_catalog.jsonb_typeof(completed_task.payload -> 'stage_chain')
               IS DISTINCT FROM 'array' THEN
            RAISE EXCEPTION USING MESSAGE = 'restore_stage_server_context_missing';
        END IF;
        successor_chain := (completed_task.payload -> 'stage_chain')
            || pg_catalog.jsonb_build_array(pg_catalog.jsonb_build_object(
                'prior_outbox_ref', completed_task.outbox_ref,
                'prior_task_type', completed_task.task_type,
                'prior_external_result_digest',
                    'sha256:' || pg_catalog.encode(p_external_result_digest, 'hex')
            ));
        successor_payload := pg_catalog.jsonb_set(
            completed_task.payload - 'server_verified_result' - 'reconciliation',
            '{stage_chain}', successor_chain, true
        );
    END IF;

    IF completed_task.task_type='kb-deletion-once' OR (
        completed_task.task_type='kb-qdrant-control-once'
        AND completed_task.payload->>'action_code'='collection_delete'
        AND completed_task.payload ? 'obligation_ref'
    ) THEN
        IF SESSION_USER IS DISTINCT FROM 'kb_control_service'
           AND SESSION_USER IS DISTINCT FROM 'kb_control_owner'
           AND SESSION_USER IS DISTINCT FROM 'kb_migrator' THEN
            RAISE EXCEPTION USING MESSAGE = 'deletion_completion_caller_invalid';
        END IF;
        SELECT obligation.* INTO deletion_row
          FROM kb_control.deletion_obligation AS obligation
         WHERE obligation.outbox_ref = completed_task.outbox_ref
           AND obligation.obligation_ref = (completed_task.payload ->> 'obligation_ref')::uuid
           AND obligation.state = 'running'
         FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'deletion_obligation_complete_binding_conflict';
        END IF;
        deletion_result:=p_verified_result;
        IF p_terminal_state='succeeded' AND deletion_row.target_kind IN ('cache','grounded_answer')
           AND locked_task.payload ? 'server_governance_context' THEN
            IF EXISTS (SELECT 1 FROM pg_catalog.jsonb_each(p_verified_result) AS item(key,value) WHERE item.value='null'::jsonb)
               OR (SELECT pg_catalog.array_agg(key ORDER BY key COLLATE "C") FROM pg_catalog.jsonb_object_keys(p_verified_result) AS item(key))
                 IS DISTINCT FROM ARRAY['application_database_identity_digest','cleanup_revision','completed_at','deletion_obligation_ref','external_record_inventory_digest','logical_record_inventory_digest','new_backup_safe_after','physical_inventory_digest','relation_rewrite_inventory_digest','result_digest','wal_retired_through']::text[]
               OR p_verified_result->>'deletion_obligation_ref' IS DISTINCT FROM deletion_row.obligation_ref::text
               OR pg_catalog.jsonb_typeof(p_verified_result->'cleanup_revision') IS DISTINCT FROM 'number'
               OR (p_verified_result->'cleanup_revision')::text !~ '^[1-9][0-9]{0,15}$'
               OR (p_verified_result->>'cleanup_revision')::numeric>9007199254740991
               OR p_verified_result->'cleanup_revision' IS DISTINCT FROM
                    locked_task.payload#>'{server_governance_context,effect_revision}'
               OR p_verified_result->>'wal_retired_through' !~ '^[0-9A-F]{24}$'
               OR EXISTS (SELECT 1 FROM pg_catalog.jsonb_each(p_verified_result) AS item(key,value)
                    WHERE item.key IN ('application_database_identity_digest','logical_record_inventory_digest',
                        'physical_inventory_digest','relation_rewrite_inventory_digest','external_record_inventory_digest')
                      AND (pg_catalog.jsonb_typeof(item.value)<>'string' OR item.value#>>'{}' !~ '^sha256:[0-9a-f]{64}$'))
               OR p_verified_result->>'result_digest' IS DISTINCT FROM 'sha256:'||pg_catalog.encode(
                   pg_catalog.sha256(kb_control.canonical_application_deletion_result_v1(p_verified_result-'result_digest')),'hex')
               OR (p_verified_result->>'new_backup_safe_after')::timestamptz
                    < (locked_task.payload#>>'{server_governance_context,effective_at}')::timestamptz
               OR (p_verified_result->>'new_backup_safe_after')::timestamptz
                    < (locked_task.payload#>>'{reconciliation,claimed_at}')::timestamptz
               OR (p_verified_result->>'new_backup_safe_after')::timestamptz > (p_verified_result->>'completed_at')::timestamptz
               OR (p_verified_result->>'completed_at')::timestamptz >=
                    (locked_task.payload#>>'{reconciliation,claimed_at}')::timestamptz+interval '300 seconds'
               OR (p_verified_result->>'completed_at')::timestamptz > pg_catalog.clock_timestamp()
               OR p_verified_result->>'completed_at' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[.][0-9]{6}Z$'
               OR p_verified_result->>'new_backup_safe_after' !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[.][0-9]{6}Z$' THEN
                RAISE EXCEPTION USING MESSAGE='application_postgres_deletion_result_invalid';
            END IF;
            deletion_result:=pg_catalog.jsonb_build_object('obligation_ref',deletion_row.obligation_ref,
                'target_kind',deletion_row.target_kind,'target_ref',deletion_row.target_ref,'target_absent',true,
                'absence_probe_digest',p_verified_result->'result_digest');
        END IF;
        IF locked_task.payload ? 'server_cas_context' THEN
            IF kb_control.cas_publication_deletion_context_v1(locked_task) IS DISTINCT FROM locked_task.payload->'server_cas_context' THEN
                RAISE EXCEPTION USING MESSAGE='cas_deletion_context_changed';
            END IF;
        END IF;
        IF locked_task.payload ? 'server_governance_context' THEN
            PERFORM kb_control.governed_deletion_context_v1(locked_task);
        END IF;
        IF completed_task.task_type='kb-qdrant-control-once' THEN
            IF NOT locked_task.payload ? 'server_governance_context' THEN
                PERFORM kb_control.local_deletion_context_v1(locked_task);
            END IF;
            IF p_terminal_state='succeeded' THEN
                deletion_result:=pg_catalog.jsonb_build_object(
                    'obligation_ref',deletion_row.obligation_ref,'target_kind',deletion_row.target_kind,
                    'target_ref',deletion_row.target_ref,'target_absent',true,
                    'absence_probe_digest',p_verified_result->'observed_postcondition_digest');
            END IF;
        END IF;
        IF p_terminal_state = 'succeeded' THEN
            IF deletion_result ->> 'obligation_ref'
                   IS DISTINCT FROM deletion_row.obligation_ref::text
               OR deletion_result ->> 'target_kind' IS DISTINCT FROM deletion_row.target_kind
               OR deletion_result ->> 'target_ref' IS DISTINCT FROM deletion_row.target_ref
               OR (deletion_result ->> 'target_absent')::boolean IS DISTINCT FROM true
               OR deletion_result ->> 'absence_probe_digest' IS NULL
               OR deletion_result ->> 'absence_probe_digest' !~ '^sha256:[0-9a-f]{64}$' THEN
                RAISE EXCEPTION USING MESSAGE = 'deletion_verified_result_binding_invalid';
            END IF;
            IF deletion_row.target_kind IN ('build_workspace','evidence_content','snapshot_staging','cache','writer_credential','task_workspace')
               AND NOT locked_task.payload ? 'server_governance_context' THEN
                -- 完成前再次验证权威目录及唯一义务；producer 成功字段本身不授权完成。
                PERFORM kb_control.local_deletion_context_v1(locked_task);
            END IF;
            preparation := completed_task.payload -> 'server_preparation';
            dependency := completed_task.payload -> 'server_dependency';
            IF deletion_row.target_kind = 'postgres_relation' THEN
                IF pg_catalog.jsonb_typeof(preparation) IS DISTINCT FROM 'object' THEN
                    RAISE EXCEPTION USING MESSAGE = 'deletion_server_preparation_missing';
                END IF;
                FOR residue_path IN
                    SELECT value
                      FROM pg_catalog.jsonb_array_elements_text(
                          preparation -> 'old_relation_paths'
                      ) AS relation_path(value)
                LOOP
                    PERFORM 1
                      FROM pg_catalog.pg_stat_file(residue_path, true) AS file_state
                     WHERE file_state.size IS NOT NULL;
                    IF FOUND THEN
                        RAISE EXCEPTION USING MESSAGE = 'postgres_relation_residue_present';
                    END IF;
                END LOOP;
                retirement_wal_file:=deletion_row.postgres_retirement_wal_file;
            ELSIF deletion_row.target_kind IN ('identifier_alias', 'postgres_wal') THEN
                IF pg_catalog.jsonb_typeof(dependency) IS DISTINCT FROM 'object'
                   OR NOT EXISTS (
                       SELECT 1 FROM kb_control.outbox AS source_task
                        WHERE source_task.outbox_ref =
                                  (dependency ->> 'source_outbox_ref')::uuid
                          AND source_task.state = 'succeeded'
                          AND source_task.payload #>> '{server_preparation,preparation_ref}'
                              = dependency ->> 'preparation_ref'
                          AND (
                              deletion_row.target_kind = 'identifier_alias'
                              OR source_task.payload #>> '{server_preparation,deletion_wal_file}'
                                 = dependency ->> 'deletion_wal_file'
                          )
                   ) THEN
                    RAISE EXCEPTION USING MESSAGE = 'deletion_dependency_not_satisfied';
                END IF;
                IF deletion_row.target_kind = 'identifier_alias' THEN
                    alias_prior_space:=pg_catalog.current_setting('kb_control.space_ref',true);
                    PERFORM pg_catalog.set_config('kb_control.space_ref',deletion_row.space_ref::text,true);
                    SELECT EXISTS(SELECT 1
                      FROM kb_catalog.query_evidence_metadata_v1 AS remaining_target
                     WHERE remaining_target.space_ref=deletion_row.space_ref
                       AND remaining_target.record_kind='identifier_alias'
                       AND remaining_target.record_ref::text=deletion_row.target_ref) INTO alias_residue;
                    PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(alias_prior_space,''),true);
                    IF alias_residue THEN
                        RAISE EXCEPTION USING MESSAGE = 'identifier_alias_residue_present';
                    END IF;
                END IF;
                SELECT source.postgres_retirement_wal_file INTO STRICT retirement_wal_file
                  FROM kb_control.deletion_obligation AS source
                  JOIN kb_control.outbox AS source_task ON source_task.outbox_ref=source.outbox_ref
                 WHERE source.outbox_ref=(dependency->>'source_outbox_ref')::uuid
                   AND source.obligation_ref=(source_task.payload->>'obligation_ref')::uuid
                   AND source_task.operation_ref=completed_task.operation_ref
                   AND source_task.space_ref IS NOT DISTINCT FROM completed_task.space_ref
                   AND source_task.task_type='kb-deletion-once'
                   AND source_task.payload->>'target_kind'='postgres_relation'
                   AND source.space_ref IS NOT DISTINCT FROM deletion_row.space_ref
                   AND source.created_operation_ref=completed_task.operation_ref
                   AND source.target_kind='postgres_relation' AND source.state='succeeded'
                   AND source.trigger_object_kind=deletion_row.trigger_object_kind
                   AND source.trigger_object_ref=deletion_row.trigger_object_ref;
            END IF;
            IF deletion_row.target_kind IN ('postgres_relation','postgres_wal','identifier_alias') THEN
                IF retirement_wal_file IS NULL OR pg_catalog.current_setting('wal_recycle')<>'off'
                   OR pg_catalog.current_setting('wal_init_zero')<>'on' THEN
                    RAISE EXCEPTION USING MESSAGE='postgres_retirement_identity_invalid';
                END IF;
                IF EXISTS (SELECT 1 FROM pg_catalog.pg_ls_waldir()
                    WHERE name ~ '^[0-9A-F]{24}$' AND name COLLATE "C"<=retirement_wal_file COLLATE "C") THEN
                    RAISE EXCEPTION USING MESSAGE='postgres_wal_residue_present';
                END IF;
            END IF;
            UPDATE kb_control.deletion_obligation AS obligation
               SET state = 'succeeded',
                   result_digest = pg_catalog.decode(
                       pg_catalog.substr(
                           deletion_result ->> 'absence_probe_digest', 8
                       ), 'hex'
                   ),
                   completed_at = pg_catalog.clock_timestamp()
             WHERE obligation.outbox_ref = completed_task.outbox_ref;

            IF deletion_row.trigger_object_kind<>'cas_publication' THEN
            PERFORM 1
              FROM kb_control.deletion_obligation AS obligation
             WHERE obligation.space_ref IS NOT DISTINCT FROM deletion_row.space_ref
               AND obligation.trigger_object_kind = deletion_row.trigger_object_kind
               AND obligation.trigger_object_ref = deletion_row.trigger_object_ref
             FOR UPDATE;
            IF NOT EXISTS (
                SELECT 1 FROM kb_control.deletion_obligation AS obligation
                 WHERE obligation.space_ref IS NOT DISTINCT FROM deletion_row.space_ref
                   AND obligation.trigger_object_kind = deletion_row.trigger_object_kind
                   AND obligation.trigger_object_ref = deletion_row.trigger_object_ref
                   AND obligation.state <> 'succeeded'
            ) THEN
                SELECT operation.command_type INTO aggregate_operation_type
                  FROM kb_control.operation AS operation
                 WHERE operation.operation_ref = deletion_row.created_operation_ref
                 FOR UPDATE;
                IF deletion_row.trigger_object_kind = 'knowledge_version' THEN
                    UPDATE kb_control.knowledge_version AS version
                       SET state = 'deleted', deleted_at = pg_catalog.clock_timestamp(),
                           state_revision = version.state_revision + 1
                     WHERE version.space_ref = deletion_row.space_ref
                       AND version.knowledge_version_ref = deletion_row.trigger_object_ref::uuid
                       AND version.state IN ('ready', 'failed', 'inactive');
                    IF NOT FOUND THEN
                        RAISE EXCEPTION USING MESSAGE = 'knowledge_version_delete_aggregate_conflict';
                    END IF;
                    UPDATE kb_control.operation AS operation
                       SET state = 'succeeded', result_digest = p_external_result_digest,
                           failure_code = NULL, completed_at = pg_catalog.clock_timestamp()
                     WHERE operation.operation_ref = deletion_row.created_operation_ref
                       AND operation.command_type = 'knowledge_version.delete.v1'
                       AND operation.state IN (
                           'accepted', 'running', 'result_unknown', 'failed_retryable'
                       );
                ELSIF deletion_row.trigger_object_kind = 'build_attempt'
                   AND aggregate_operation_type = 'build_attempt.cancel.v1'
                   AND EXISTS (
                       SELECT 1 FROM kb_control.outbox AS revoke_task
                        WHERE revoke_task.operation_ref = deletion_row.created_operation_ref
                          AND revoke_task.task_type = 'kb-qdrant-control-once'
                          AND revoke_task.payload ->> 'action_code' = 'writer_credential_revoke'
                          AND revoke_task.state = 'succeeded'
                   ) THEN
                    UPDATE kb_control.build_attempt AS attempt
                       SET state = 'canceled', failure_code = 'operator_canceled',
                           finished_at = pg_catalog.clock_timestamp()
                     WHERE attempt.space_ref = deletion_row.space_ref
                       AND attempt.attempt_ref = deletion_row.trigger_object_ref::uuid
                       AND attempt.state = 'revoking'
                    RETURNING attempt.created_operation_ref, attempt.knowledge_version_ref
                         INTO canceled_build_operation_ref, canceled_knowledge_version_ref;
                    IF NOT FOUND THEN
                        RAISE EXCEPTION USING MESSAGE = 'build_cancel_aggregate_conflict';
                    END IF;
                    UPDATE kb_control.operation AS operation
                       SET state = 'succeeded', result_digest = p_external_result_digest,
                           failure_code = NULL, completed_at = pg_catalog.clock_timestamp()
                     WHERE operation.operation_ref = deletion_row.created_operation_ref
                       AND operation.command_type = 'build_attempt.cancel.v1'
                       AND operation.state IN (
                           'accepted', 'running', 'result_unknown', 'failed_retryable'
                       );
                    UPDATE kb_control.knowledge_version AS version
                       SET state = 'failed', state_revision = version.state_revision + 1
                     WHERE version.space_ref = deletion_row.space_ref
                       AND version.knowledge_version_ref = canceled_knowledge_version_ref
                       AND version.state = 'building'
                       AND version.accepted_attempt_ref IS NULL;
                    UPDATE kb_control.operation AS build_operation
                       SET state = 'failed_terminal',
                           result_digest = pg_catalog.sha256(
                               build_operation.request_digest || pg_catalog.convert_to(
                                   '|operation_failure_v1|failed_terminal|operator_canceled',
                                   'UTF8'
                               )
                           ), failure_code = 'operator_canceled',
                           completed_at = pg_catalog.clock_timestamp()
                     WHERE build_operation.operation_ref = canceled_build_operation_ref
                       AND build_operation.command_type = 'knowledge_version.build.v1'
                       AND build_operation.state IN ('accepted', 'running', 'result_unknown');
                ELSIF deletion_row.trigger_object_kind IN ('source_version', 'source_lineage', 'operation')
                   AND NOT EXISTS (
                       SELECT 1 FROM kb_control.space_registry AS registry
                        WHERE registry.space_ref = deletion_row.space_ref
                          AND registry.pending_access_operation_ref
                              = deletion_row.created_operation_ref
                   ) THEN
                    UPDATE kb_control.operation AS operation
                       SET state = 'succeeded', result_digest = p_external_result_digest,
                           failure_code = NULL, completed_at = pg_catalog.clock_timestamp()
                     WHERE operation.operation_ref = deletion_row.created_operation_ref
                       AND operation.state IN (
                           'accepted', 'running', 'result_unknown', 'failed_retryable'
                       );
                ELSIF deletion_row.trigger_object_kind = 'space'
                   AND NOT EXISTS (
                       SELECT 1 FROM kb_control.space_registry AS registry
                        WHERE registry.space_ref = deletion_row.space_ref
                          AND registry.pending_access_revision IS NOT NULL
                   ) THEN
                    SELECT registry.access_revision + 1 INTO next_revision
                      FROM kb_control.space_registry AS registry
                     WHERE registry.space_ref = deletion_row.space_ref
                       AND registry.state = 'closing'
                     FOR UPDATE;
                    IF next_revision IS NULL THEN
                        RAISE EXCEPTION USING MESSAGE = 'space_close_aggregate_state_conflict';
                    END IF;
                    second_change_ref := pg_catalog.uuidv7();
                    second_change_record := pg_catalog.jsonb_build_object(
                        'schema_version', 1, 'space_ref', deletion_row.space_ref,
                        'access_revision', next_revision, 'change_ref', second_change_ref,
                        'change_type', 'space_closed', 'object_kind', 'space',
                        'object_ref', deletion_row.space_ref, 'details',
                            pg_catalog.jsonb_build_object(
                                'closing_operation_ref', deletion_row.created_operation_ref
                            ),
                        'operation_ref', deletion_row.created_operation_ref,
                        'changed_at', pg_catalog.clock_timestamp()
                    );
                    PERFORM kb_control.stage_access_change_v1(second_change_record, p_external_result_digest);
                END IF;
            END IF;
            END IF;
        ELSE
            UPDATE kb_control.deletion_obligation AS obligation
               SET state = 'failed', result_digest = NULL, completed_at = NULL
             WHERE obligation.outbox_ref = completed_task.outbox_ref;
        END IF;
    END IF;

    IF completed_task.payload->>'target_kind'='publication_cas' THEN
        NULL; -- 回收事实只属于原 outbox 和发布组，不改写原失败操作。
    ELSIF p_terminal_state = 'result_unknown' THEN
        UPDATE kb_control.operation AS operation
           SET state = 'result_unknown', result_digest = NULL,
               failure_code = NULL, completed_at = NULL
         WHERE operation.operation_ref = completed_task.operation_ref
           AND operation.state IN ('accepted', 'running', 'result_unknown');
    ELSIF p_terminal_state = 'failed' THEN
        UPDATE kb_control.operation AS operation
           SET state = CASE WHEN computed_next_attempt_at IS NULL
                            THEN 'failed_terminal' ELSE 'failed_retryable' END,
               result_digest = pg_catalog.sha256(
                   operation.request_digest || pg_catalog.convert_to(
                       '|operation_failure_v1|'
                       || CASE WHEN computed_next_attempt_at IS NULL
                               THEN 'failed_terminal' ELSE 'failed_retryable' END
                       || '|outbox_task_failed',
                       'UTF8'
                   )
               ),
               failure_code = 'outbox_task_failed',
               completed_at = pg_catalog.clock_timestamp()
         WHERE operation.operation_ref = completed_task.operation_ref
           AND operation.state IN (
               'accepted', 'running', 'result_unknown', 'failed_retryable'
           );
    ELSIF completed_task.task_type = 'kb-postgres-backup-once' THEN
        IF p_verified_result ->> 'backup_set_ref'
               IS DISTINCT FROM completed_task.payload ->> 'backup_set_ref'
           OR (p_verified_result ->> 'verification_passed')::boolean IS DISTINCT FROM true
           OR p_verified_result ->> 'postgres_backup_ref' IS NULL
           OR pg_catalog.octet_length(p_verified_result ->> 'postgres_backup_ref') NOT BETWEEN 1 AND 1024
           OR p_verified_result ->> 'postgres_backup_ref' ~ '[[:cntrl:]]' THEN
            RAISE EXCEPTION USING MESSAGE = 'postgres_backup_verified_result_invalid';
        END IF;
        UPDATE kb_control.backup_set AS backup
           SET postgres_backup_ref = p_verified_result ->> 'postgres_backup_ref'
         WHERE backup.backup_set_ref = (p_verified_result ->> 'backup_set_ref')::uuid
           AND backup.created_operation_ref = completed_task.operation_ref
           AND backup.state = 'creating'
           AND backup.postgres_backup_ref IS NULL
        RETURNING backup.* INTO backup_row;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'postgres_backup_state_conflict';
        END IF;
        INSERT INTO kb_control.outbox (
            outbox_ref, operation_ref, task_type, payload, state
        ) VALUES (
            pg_catalog.uuidv7(), completed_task.operation_ref,
            'kb-qdrant-snapshot-once',
            pg_catalog.jsonb_build_object('backup_set_ref', backup_row.backup_set_ref),
            'pending'
        );
    ELSIF completed_task.task_type = 'kb-qdrant-snapshot-once' THEN
        IF p_verified_result ->> 'backup_set_ref'
               IS DISTINCT FROM completed_task.payload ->> 'backup_set_ref'
           OR (p_verified_result ->> 'all_active_spaces_present')::boolean IS DISTINCT FROM true THEN
            RAISE EXCEPTION USING MESSAGE = 'qdrant_snapshot_verified_result_invalid';
        END IF;
        PERFORM pg_catalog.pg_advisory_xact_lock(1230263115, 1112944691);
        INSERT INTO kb_control.outbox (
            outbox_ref, operation_ref, task_type, payload, state
        ) VALUES (
            pg_catalog.uuidv7(), completed_task.operation_ref, 'kb-backup-once',
            pg_catalog.jsonb_build_object(
                'backup_set_ref', completed_task.payload ->> 'backup_set_ref'
            ), 'pending'
        );
    ELSIF completed_task.task_type = 'kb-backup-once' THEN
        IF p_verified_result ->> 'backup_set_ref'
               IS DISTINCT FROM completed_task.payload ->> 'backup_set_ref'
           OR (p_verified_result ->> 'complete_member_match')::boolean IS DISTINCT FROM true
           OR p_verified_result ->> 'repository_snapshot_ref' IS NULL
           OR p_verified_result ->> 'source_inventory_repository_ref' IS NULL
           OR p_verified_result ->> 'artifact_inventory_repository_ref' IS NULL
           OR pg_catalog.octet_length(p_verified_result ->> 'repository_snapshot_ref') NOT BETWEEN 1 AND 1024
           OR pg_catalog.octet_length(p_verified_result ->> 'source_inventory_repository_ref')
              NOT BETWEEN 1 AND 1024
           OR pg_catalog.octet_length(p_verified_result ->> 'artifact_inventory_repository_ref')
              NOT BETWEEN 1 AND 1024
           OR p_verified_result ->> 'repository_snapshot_ref' ~ '[[:cntrl:]]'
           OR p_verified_result ->> 'source_inventory_repository_ref' ~ '[[:cntrl:]]'
           OR p_verified_result ->> 'artifact_inventory_repository_ref' ~ '[[:cntrl:]]' THEN
            RAISE EXCEPTION USING MESSAGE = 'offhost_backup_verified_result_invalid';
        END IF;
        UPDATE kb_control.backup_set AS backup
           SET repository_snapshot_ref = p_verified_result ->> 'repository_snapshot_ref',
               source_inventory_repository_ref =
                   p_verified_result ->> 'source_inventory_repository_ref',
               artifact_inventory_repository_ref =
                   p_verified_result ->> 'artifact_inventory_repository_ref',
               state = 'complete'
         WHERE backup.backup_set_ref = (p_verified_result ->> 'backup_set_ref')::uuid
           AND backup.created_operation_ref = completed_task.operation_ref
           AND backup.state = 'creating'
           AND backup.postgres_backup_ref IS NOT NULL;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'offhost_backup_state_conflict';
        END IF;
        UPDATE kb_control.operation AS operation
           SET state = 'succeeded', result_digest = p_external_result_digest,
               failure_code = NULL, completed_at = pg_catalog.clock_timestamp()
         WHERE operation.operation_ref = completed_task.operation_ref
           AND operation.state IN ('accepted', 'running', 'result_unknown');
    ELSIF completed_task.task_type = 'kb-restic-restore-once' THEN
        IF p_verified_result ->> 'backup_set_ref'
               IS DISTINCT FROM completed_task.payload ->> 'backup_set_ref'
           OR (p_verified_result ->> 'decrypt_and_readback_passed')::boolean IS DISTINCT FROM true
           OR p_verified_result ->> 'access_change_snapshot_ref'
              IS DISTINCT FROM completed_task.payload
                    #>> '{server_context,access_change_repository_snapshot_ref}'
           OR p_verified_result ->> 'backup_repository_snapshot_ref'
              IS DISTINCT FROM completed_task.payload
                    #>> '{server_context,repository_snapshot_ref}' THEN
            RAISE EXCEPTION USING MESSAGE = 'restic_restore_verified_result_invalid';
        END IF;
        INSERT INTO kb_control.outbox (outbox_ref, operation_ref, task_type, payload, state)
        VALUES (
            pg_catalog.uuidv7(), completed_task.operation_ref,
            'kb-postgres-restore-verify-once', successor_payload, 'pending'
        );
    ELSIF completed_task.task_type = 'kb-postgres-restore-verify-once' THEN
        IF p_verified_result ->> 'backup_set_ref'
               IS DISTINCT FROM completed_task.payload ->> 'backup_set_ref'
           OR (p_verified_result ->> 'isolated_restore_passed')::boolean IS DISTINCT FROM true THEN
            RAISE EXCEPTION USING MESSAGE = 'postgres_restore_verified_result_invalid';
        END IF;
        INSERT INTO kb_control.outbox (outbox_ref, operation_ref, task_type, payload, state)
        VALUES (
            pg_catalog.uuidv7(), completed_task.operation_ref,
            'kb-qdrant-restore-verify-once', successor_payload, 'pending'
        );
    ELSIF completed_task.task_type = 'kb-qdrant-restore-verify-once' THEN
        IF p_verified_result ->> 'backup_set_ref'
               IS DISTINCT FROM completed_task.payload ->> 'backup_set_ref'
           OR (p_verified_result ->> 'isolated_restore_passed')::boolean IS DISTINCT FROM true THEN
            RAISE EXCEPTION USING MESSAGE = 'qdrant_restore_verified_result_invalid';
        END IF;
        INSERT INTO kb_control.outbox (outbox_ref, operation_ref, task_type, payload, state)
        VALUES (
            pg_catalog.uuidv7(), completed_task.operation_ref,
            'kb-recovery-verify-once', successor_payload, 'pending'
        );
    ELSIF completed_task.task_type = 'kb-recovery-verify-once' THEN
        recovery_state := p_verified_result ->> 'verification_state';
        recovery_required_data_complete :=
            (p_verified_result ->> 'required_data_complete')::boolean;
        IF p_verified_result ->> 'backup_set_ref'
               IS DISTINCT FROM completed_task.payload ->> 'backup_set_ref'
           OR p_verified_result ->> 'recovery_check_ref'
               IS DISTINCT FROM completed_task.payload ->> 'recovery_check_ref'
           OR p_verified_result ->> 'isolated_target_ref'
               IS DISTINCT FROM completed_task.payload ->> 'isolated_target_ref'
           OR p_verified_result ->> 'applied_space_inventory_staging_ref'
               IS DISTINCT FROM completed_task.payload ->> 'applied_space_inventory_staging_ref'
           OR recovery_state NOT IN ('verified', 'verification_only')
           OR recovery_required_data_complete
              IS DISTINCT FROM (recovery_state = 'verified')
           OR p_verified_result ->> 'applied_space_inventory_digest' IS NULL
           OR p_verified_result ->> 'applied_space_inventory_digest' !~ '^sha256:[0-9a-f]{64}$' THEN
            RAISE EXCEPTION USING MESSAGE = 'recovery_verified_result_invalid';
        END IF;
        applied_inventory_document := pg_catalog.convert_from(
            p_verified_persistence_bytes, 'UTF8'
        )::jsonb;
        IF pg_catalog.jsonb_typeof(applied_inventory_document) IS DISTINCT FROM 'object'
           OR applied_inventory_document ->> 'backup_set_ref'
               IS DISTINCT FROM completed_task.payload ->> 'backup_set_ref'
           OR pg_catalog.sha256(p_verified_persistence_bytes) IS DISTINCT FROM
               pg_catalog.decode(pg_catalog.substr(
                   p_verified_result ->> 'applied_space_inventory_digest', 8
               ), 'hex') THEN
            RAISE EXCEPTION USING MESSAGE = 'recovery_inventory_persistence_invalid';
        END IF;
        INSERT INTO kb_control.recovery_check (
            recovery_check_ref, backup_set_ref, isolated_target_ref,
            applied_space_inventory_canonical_bytes, applied_space_inventory_digest,
            required_data_complete, state, result_digest, created_operation_ref
        ) VALUES (
            (p_verified_result ->> 'recovery_check_ref')::uuid,
            (p_verified_result ->> 'backup_set_ref')::uuid,
            p_verified_result ->> 'isolated_target_ref', p_verified_persistence_bytes,
            pg_catalog.decode(pg_catalog.substr(
                p_verified_result ->> 'applied_space_inventory_digest', 8
            ), 'hex'), recovery_required_data_complete, recovery_state,
            p_external_result_digest,
            completed_task.operation_ref
        );
        UPDATE kb_control.backup_set AS backup
           SET state = 'verified', verified_at = pg_catalog.clock_timestamp()
         WHERE backup.backup_set_ref = (p_verified_result ->> 'backup_set_ref')::uuid
           AND backup.state IN ('complete', 'verified')
           AND recovery_state = 'verified';
        UPDATE kb_control.operation AS operation
           SET state = 'succeeded', result_digest = p_external_result_digest,
               failure_code = NULL, completed_at = pg_catalog.clock_timestamp()
         WHERE operation.operation_ref = completed_task.operation_ref
           AND operation.state IN ('accepted', 'running', 'result_unknown');
    ELSIF completed_task.task_type = 'kb-release-evaluation-once' AND p_terminal_state='succeeded' THEN
        -- 执行退出与开发评阅分开；结果不改变已封存版本的发布状态。
        PERFORM kb_control.record_evaluation_execution_v1(completed_task,p_verified_result,p_verified_persistence_bytes);
    ELSIF p_terminal_state = 'succeeded'
       AND completed_task.task_type = 'kb-qdrant-control-once'
       AND completed_task.payload ->> 'action_code' = 'writer_credential_revoke'
       AND completed_task.payload ->> 'terminal_state' = 'canceled' THEN
        PERFORM 1 FROM kb_control.build_attempt AS attempt
         WHERE attempt.space_ref = completed_task.space_ref
           AND attempt.attempt_ref = (completed_task.payload ->> 'attempt_ref')::uuid
           AND attempt.writer_credential_ref
               = (completed_task.payload ->> 'writer_credential_ref')::uuid
           AND attempt.state = 'revoking'
         FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'build_attempt_cancel_result_conflict';
        END IF;
        -- 删除聚合器在所有相同 attempt 范围 obligation 清零后完成 canceled；
        -- 若撤销任务结果最后到达，则在此汇总全部必要任务的完成结果。
        IF NOT EXISTS (
            SELECT 1 FROM kb_control.deletion_obligation AS obligation
             WHERE obligation.space_ref = completed_task.space_ref
               AND obligation.trigger_object_kind = 'build_attempt'
               AND obligation.trigger_object_ref = completed_task.payload ->> 'attempt_ref'
               AND obligation.state <> 'succeeded'
        ) THEN
            UPDATE kb_control.build_attempt AS attempt
               SET state = 'canceled', failure_code = 'operator_canceled',
                   finished_at = pg_catalog.clock_timestamp()
             WHERE attempt.space_ref = completed_task.space_ref
               AND attempt.attempt_ref = (completed_task.payload ->> 'attempt_ref')::uuid
               AND attempt.state = 'revoking'
            RETURNING attempt.created_operation_ref, attempt.knowledge_version_ref
                 INTO canceled_build_operation_ref, canceled_knowledge_version_ref;
            UPDATE kb_control.knowledge_version AS version
               SET state = 'failed', state_revision = version.state_revision + 1
             WHERE version.space_ref = completed_task.space_ref
               AND version.knowledge_version_ref = canceled_knowledge_version_ref
               AND version.state = 'building' AND version.accepted_attempt_ref IS NULL;
            UPDATE kb_control.operation AS build_operation
               SET state = 'failed_terminal',
                   result_digest = pg_catalog.sha256(
                       build_operation.request_digest || pg_catalog.convert_to(
                           '|operation_failure_v1|failed_terminal|operator_canceled', 'UTF8'
                       )
                   ), failure_code = 'operator_canceled',
                   completed_at = pg_catalog.clock_timestamp()
             WHERE build_operation.operation_ref = canceled_build_operation_ref
               AND build_operation.command_type = 'knowledge_version.build.v1'
               AND build_operation.state IN ('accepted', 'running', 'result_unknown');
            UPDATE kb_control.operation AS operation
               SET state = 'succeeded', result_digest = p_external_result_digest,
                   completed_at = pg_catalog.clock_timestamp()
             WHERE operation.operation_ref = completed_task.operation_ref
               AND operation.command_type = 'build_attempt.cancel.v1'
               AND operation.state IN ('accepted', 'running', 'result_unknown');
        END IF;
    ELSIF p_terminal_state = 'succeeded'
       AND completed_task.task_type = 'kb-backup-retention-once' THEN
        IF p_verified_result -> 'retention_policy_matches'
               IS DISTINCT FROM pg_catalog.to_jsonb(true)
           OR p_verified_result ->> 'repository_id' IS NULL
           OR NOT COALESCE(
               p_verified_result ->> 'expired_snapshot_inventory_digest'
                   ~ '^sha256:[0-9a-f]{64}$', false
           )
           OR NOT COALESCE(
               p_verified_result ->> 'forget_prune_result_digest'
                   ~ '^sha256:[0-9a-f]{64}$', false
           )
           OR NOT COALESCE(
               p_verified_result ->> 'post_inventory_digest'
                   ~ '^sha256:[0-9a-f]{64}$', false
           ) THEN
            RAISE EXCEPTION USING MESSAGE = 'backup_retention_verified_result_invalid';
        END IF;
        -- 成功 outbox 本身使 backup_set 不再可服务；不得改原备份操作或伪造 expired 状态。
    END IF;
    IF p_terminal_state='succeeded' THEN
        IF completed_task.task_type IN ('kb-qdrant-control-once','kb-deletion-once') THEN
            PERFORM kb_control.signal_publication_step_v1(completed_task.operation_ref);
        ELSIF completed_task.task_type='kb-access-change-publish-once' THEN
            PERFORM pg_catalog.pg_notify('kb_file_work','');
        END IF;
    END IF;
    RETURN NEXT completed_task;
    RETURN;
END;
$_$;


ALTER FUNCTION kb_control.complete_outbox_task_v1(p_outbox_ref uuid, p_terminal_state text, p_external_result_digest bytea, p_verified_result jsonb, p_verified_persistence_bytes bytea, p_next_attempt_at timestamp with time zone) OWNER TO kb_control_owner;

--
