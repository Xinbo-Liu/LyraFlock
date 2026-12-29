-- Name: build_attempt; Type: TABLE; Schema: kb_control; Owner: kb_control_owner
--

CREATE TABLE kb_control.build_attempt (
    space_ref uuid NOT NULL,
    attempt_ref uuid NOT NULL,
    knowledge_version_ref uuid NOT NULL,
    state text NOT NULL,
    collection_ref text NOT NULL,
    writer_credential_ref uuid NOT NULL,
    credential_expires_at timestamp(6) with time zone NOT NULL,
    worker_start_ref uuid,
    heartbeat_boottime_ns bigint,
    retrieval_manifest_ref uuid,
    failure_code text,
    created_operation_ref uuid NOT NULL,
    started_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    finished_at timestamp(6) with time zone,
    vector_profile_digest bytea,
    reuse_base jsonb,
    reuse_summary jsonb NOT NULL DEFAULT '{"reused":0,"recomputed":0,"reasons":{}}'::jsonb,
    CONSTRAINT build_attempt_vector_profile_check CHECK (
        vector_profile_digest IS NULL OR octet_length(vector_profile_digest)=32),
    CONSTRAINT build_attempt_reuse_base_check CHECK (
        reuse_base IS NULL OR (vector_profile_digest IS NOT NULL AND jsonb_typeof(reuse_base)='object'
            AND reuse_base->>'collection_ref'='kb_'||replace(space_ref::text,'-','')||'_'
                ||replace(reuse_base->>'attempt_ref','-',''))),
    CONSTRAINT build_attempt_attempt_ref_check CHECK ((((get_byte(uuid_send(attempt_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(attempt_ref), 8) >> 6) = 2))),
    CONSTRAINT build_attempt_check CHECK ((collection_ref = ((('kb_'::text || replace((space_ref)::text, '-'::text, ''::text)) || '_'::text) || replace((attempt_ref)::text, '-'::text, ''::text)))),
    CONSTRAINT build_attempt_check1 CHECK ((credential_expires_at = (started_at + '24:00:00'::interval))),
    CONSTRAINT build_attempt_check2 CHECK (((worker_start_ref IS NULL) = (heartbeat_boottime_ns IS NULL))),
    CONSTRAINT build_attempt_check3 CHECK (((state = ANY (ARRAY['running'::text, 'revoking'::text])) = (finished_at IS NULL))),
    CONSTRAINT build_attempt_check4 CHECK (((state = ANY (ARRAY['failed'::text, 'canceled'::text, 'orphaned'::text])) = (failure_code IS NOT NULL))),
    CONSTRAINT build_attempt_check5 CHECK (((state <> 'succeeded'::text) OR (failure_code IS NULL))),
    CONSTRAINT build_attempt_check6 CHECK (((state = 'succeeded'::text) = (retrieval_manifest_ref IS NOT NULL))),
    CONSTRAINT build_attempt_heartbeat_boottime_ns_check CHECK (((heartbeat_boottime_ns IS NULL) OR (heartbeat_boottime_ns >= 0))),
    CONSTRAINT build_attempt_state_check CHECK ((state = ANY (ARRAY['running'::text, 'revoking'::text, 'succeeded'::text, 'failed'::text, 'canceled'::text, 'orphaned'::text]))),
    CONSTRAINT build_attempt_worker_start_ref_check CHECK (((worker_start_ref IS NULL) OR (((get_byte(uuid_send(worker_start_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(worker_start_ref), 8) >> 6) = 2)))),
    CONSTRAINT build_attempt_writer_credential_ref_check CHECK ((((get_byte(uuid_send(writer_credential_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(writer_credential_ref), 8) >> 6) = 2)))
);

ALTER TABLE ONLY kb_control.build_attempt FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_control.build_attempt OWNER TO kb_control_owner;

--
-- Name: complete_build_attempt(jsonb, boolean, text); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.complete_build_attempt(commit jsonb, p_succeeded boolean, p_failure_code text) RETURNS SETOF kb_control.build_attempt
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $_$
DECLARE
    phase text;
    governance_operation kb_control.operation%ROWTYPE;
    governance_snapshot jsonb;
    governance_review jsonb;
    governance_universe jsonb;
    governance_states jsonb;
    governance_lineages jsonb;
    governance_supersession jsonb;
    governance_policy jsonb;
    governance_evaluated_at timestamptz;
    governance_valid_through timestamptz;
    governance_previous_space text;
    actual_keys text[];
    expected_keys text[];
    p_space_ref uuid;
    p_attempt_ref uuid;
    p_knowledge_version_ref uuid;
    p_worker_start_ref uuid;
    attempt_row kb_control.build_attempt%ROWTYPE;
    version_row kb_control.knowledge_version%ROWTYPE;
    registry_row kb_control.space_registry%ROWTYPE;
    cleanup_targets text[];
    cleanup_target text;
    cleanup_target_ref text;
    cleanup_reason_code text;
    cleanup_due_at timestamptz(6);
    generated_outbox_ref uuid;
    generated_obligation_ref uuid;
    current_access_revision bigint;
    current_space_state text;
    pending_access_revision bigint;
    manifest_ref uuid;
    terminal_state text;
    writer_revoke_task kb_control.outbox%ROWTYPE;
    writer_revoke_result jsonb;
    writer_revoke_count bigint;
    writer_revoke_ref uuid;
    required_cleanup_targets text[];
    cleanup_result_count bigint;
    authoritative_commit jsonb;
    batch_reuse jsonb;
    added_file_points bigint;
    reuse_reasons jsonb;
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

    IF pg_catalog.jsonb_typeof(commit) <> 'object'
       OR commit ->> 'commit_kind' <> 'build'
       OR p_succeeded IS NULL THEN
        RAISE EXCEPTION USING MESSAGE = 'build_phase_envelope_invalid';
    END IF;
    phase := commit ->> 'phase';
    IF phase NOT IN (
        'append_evidence_batch', 'append_file_receipts', 'request_success_revoke', 'request_failure_revoke',
        'finalize_success', 'finalize_failure'
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'build_phase_invalid';
    END IF;
    SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8'))
      INTO actual_keys
      FROM pg_catalog.jsonb_object_keys(commit) AS object_key(key);
    expected_keys := CASE phase
        WHEN 'append_file_receipts' THEN ARRAY['attempt_ref','commit_kind','file_points','knowledge_version_ref',
            'phase','space_ref','worker_start_ref']::text[]
        WHEN 'append_evidence_batch' THEN ARRAY[
            'attempt_ref', 'batch_canonical_bytes_hex', 'batch_digest_hex', 'cas_publication_ref', 'commit_kind',
            'evidence_units', 'knowledge_version_ref', 'phase', 'reuse_summary', 'space_ref', 'worker_start_ref'
        ]::text[]
        WHEN 'request_success_revoke' THEN ARRAY[
            'attempt_ref', 'commit_kind', 'knowledge_version_ref',
            'non_retrievable_segments_canonical_bytes_hex', 'phase', 'space_ref', 'worker_start_ref'
        ]::text[]
        WHEN 'finalize_success' THEN ARRAY[
            'attempt_ref', 'commit_kind', 'freshness_snapshot', 'index_finalization_record',
            'knowledge_version_ref', 'phase', 'retrieval_manifest', 'space_ref',
            'worker_start_ref'
        ]::text[]
        WHEN 'finalize_failure' THEN ARRAY[
            'attempt_ref', 'commit_kind', 'knowledge_version_ref', 'phase', 'space_ref',
            'terminal_state', 'worker_start_ref'
        ]::text[]
        ELSE ARRAY[
            'attempt_ref', 'commit_kind', 'knowledge_version_ref', 'phase', 'space_ref',
            'worker_start_ref'
        ]::text[]
    END;
    IF actual_keys IS DISTINCT FROM expected_keys THEN
        RAISE EXCEPTION USING MESSAGE = 'build_phase_fields_invalid';
    END IF;
    IF phase IN (
        'append_evidence_batch', 'append_file_receipts', 'request_success_revoke', 'request_failure_revoke'
    ) THEN
        IF SESSION_USER <> 'kb_import_build_service' AND NOT (
            SESSION_USER='kb_control_service' AND phase='request_failure_revoke'
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'build_worker_phase_role_forbidden';
        END IF;
    ELSIF SESSION_USER <> 'kb_control_service' THEN
        RAISE EXCEPTION USING MESSAGE = 'build_control_phase_role_forbidden';
    END IF;

    p_space_ref := (commit ->> 'space_ref')::uuid;
    p_attempt_ref := (commit ->> 'attempt_ref')::uuid;
    p_knowledge_version_ref := (commit ->> 'knowledge_version_ref')::uuid;
    p_worker_start_ref := (commit ->> 'worker_start_ref')::uuid;

    SELECT registry.* INTO registry_row
      FROM kb_control.space_registry AS registry
     WHERE registry.space_ref = p_space_ref
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING MESSAGE = 'build_space_missing';
    END IF;
    SELECT attempt.* INTO attempt_row
      FROM kb_control.build_attempt AS attempt
     WHERE attempt.space_ref = p_space_ref
       AND attempt.attempt_ref = p_attempt_ref
       AND attempt.knowledge_version_ref = p_knowledge_version_ref
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING MESSAGE = 'build_attempt_missing';
    END IF;
    SELECT version.* INTO version_row
      FROM kb_control.knowledge_version AS version
     WHERE version.space_ref = p_space_ref
       AND version.knowledge_version_ref = p_knowledge_version_ref
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING MESSAGE = 'knowledge_version_missing';
    END IF;
    IF SESSION_USER='kb_control_service' AND phase='request_failure_revoke' AND (
        attempt_row.state <> 'revoking' OR version_row.state <> 'building'
        OR version_row.accepted_attempt_ref IS NOT NULL
        OR NOT EXISTS (SELECT 1 FROM kb_control.operation AS operation
                        WHERE operation.operation_ref=attempt_row.created_operation_ref
                          AND operation.space_ref=p_space_ref
                          AND operation.command_type='knowledge_version.build.v1'
                          AND operation.state IN ('accepted','running','result_unknown'))
    ) THEN
        RAISE EXCEPTION USING MESSAGE='build_control_failure_revoke_state_forbidden';
    END IF;
    current_access_revision := registry_row.access_revision;
    current_space_state := registry_row.state;
    pending_access_revision := registry_row.pending_access_revision;

    IF attempt_row.worker_start_ref IS DISTINCT FROM p_worker_start_ref THEN
        RAISE EXCEPTION USING MESSAGE = 'build_worker_identity_conflict';
    END IF;

    IF phase IN (
        'append_evidence_batch', 'append_file_receipts', 'request_success_revoke', 'finalize_success'
    ) AND (
        current_space_state <> 'active'
        OR pending_access_revision IS NOT NULL
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'build_space_not_readable';
    END IF;
    IF phase IN ('append_evidence_batch','append_file_receipts','request_success_revoke','finalize_success') THEN
        governance_snapshot := kb_control.read_build_governance_v1(attempt_row.created_operation_ref,pg_catalog.clock_timestamp());
    END IF;

    IF phase IN ('finalize_success', 'finalize_failure') THEN
        SELECT pg_catalog.count(*), pg_catalog.min(task.outbox_ref::text)::uuid
          INTO writer_revoke_count, writer_revoke_ref
          FROM kb_control.outbox AS task
         WHERE task.space_ref = p_space_ref
           AND task.task_type = 'kb-qdrant-control-once'
           AND task.payload ->> 'action_code' = 'writer_credential_revoke'
           AND task.payload ->> 'attempt_ref' = p_attempt_ref::text;
        IF writer_revoke_count <> 1 THEN
            RAISE EXCEPTION USING MESSAGE = 'build_writer_revoke_result_not_unique';
        END IF;
        SELECT task.* INTO STRICT writer_revoke_task
          FROM kb_control.outbox AS task
         WHERE task.outbox_ref = writer_revoke_ref
         FOR UPDATE;
        writer_revoke_result := writer_revoke_task.payload -> 'server_verified_result';
        IF writer_revoke_task.state <> 'succeeded'
           OR writer_revoke_task.operation_ref IS DISTINCT FROM attempt_row.created_operation_ref
           OR writer_revoke_task.payload - 'reconciliation' - 'server_verified_result' - 'non_retrievable_segments_canonical_bytes_hex'
              IS DISTINCT FROM pg_catalog.jsonb_build_object(
                  'action_code', 'writer_credential_revoke',
                  'attempt_ref', p_attempt_ref,
                  'collection_ref', attempt_row.collection_ref,
                  'writer_credential_ref', attempt_row.writer_credential_ref,
                  'writer_operation_ref', attempt_row.created_operation_ref,
                  'target_ref', attempt_row.writer_credential_ref,
                  'terminal_reason_code', writer_revoke_task.payload ->> 'terminal_reason_code'
              )
           OR (
               phase = 'finalize_success'
               AND writer_revoke_task.payload ->> 'terminal_reason_code'
                   IS DISTINCT FROM 'successful_index_finalization'
           )
           OR (
               phase = 'finalize_failure'
               AND writer_revoke_task.payload ->> 'terminal_reason_code'
                   IS DISTINCT FROM 'successful_index_finalization'
               AND writer_revoke_task.payload ->> 'terminal_reason_code'
                   IS DISTINCT FROM p_failure_code
           )
           OR writer_revoke_task.payload ->> 'collection_ref'
              IS DISTINCT FROM attempt_row.collection_ref
           OR writer_revoke_task.payload ->> 'writer_credential_ref'
              IS DISTINCT FROM attempt_row.writer_credential_ref::text
           OR writer_revoke_task.payload ->> 'target_ref'
              IS DISTINCT FROM attempt_row.writer_credential_ref::text
           OR pg_catalog.jsonb_typeof(writer_revoke_result) IS DISTINCT FROM 'object'
           OR writer_revoke_result ->> 'action_code'
              IS DISTINCT FROM 'writer_credential_revoke'
           OR writer_revoke_result ->> 'attempt_ref' IS DISTINCT FROM p_attempt_ref::text
           OR writer_revoke_result ->> 'collection_ref'
              IS DISTINCT FROM attempt_row.collection_ref
           OR writer_revoke_result ->> 'writer_credential_ref'
              IS DISTINCT FROM attempt_row.writer_credential_ref::text
           OR writer_revoke_result ->> 'target_ref'
              IS DISTINCT FROM attempt_row.writer_credential_ref::text
           OR (
               SELECT pg_catalog.array_agg(
                          result_key.key
                          ORDER BY pg_catalog.convert_to(result_key.key, 'UTF8')
                      )
                 FROM pg_catalog.jsonb_object_keys(writer_revoke_result) AS result_key(key)
           ) IS DISTINCT FROM ARRAY[
               'action_code', 'attempt_ref', 'collection_ref',
               'collection_schema_digest', 'observed_postcondition_digest',
               'point_evidence_inventory_digest', 'qdrant_record_count',
               'qdrant_record_inventory_digest', 'requested_postcondition_matches',
               'target_ref', 'writer_credential_negative_probe_verified',
               'writer_credential_ref'
           ]::text[]
           OR NOT COALESCE(
               writer_revoke_result ->> 'observed_postcondition_digest'
                   ~ '^sha256:[0-9a-f]{64}$', false
           )
           OR pg_catalog.jsonb_typeof(
               writer_revoke_result -> 'requested_postcondition_matches'
           ) IS DISTINCT FROM 'boolean'
           OR writer_revoke_result -> 'requested_postcondition_matches'
              IS DISTINCT FROM pg_catalog.to_jsonb(true)
           OR pg_catalog.jsonb_typeof(
               writer_revoke_result -> 'writer_credential_negative_probe_verified'
           ) IS DISTINCT FROM 'boolean'
           OR writer_revoke_result -> 'writer_credential_negative_probe_verified'
              IS DISTINCT FROM pg_catalog.to_jsonb(true)
           OR pg_catalog.jsonb_typeof(writer_revoke_result -> 'qdrant_record_count')
              IS DISTINCT FROM 'string'
           OR NOT COALESCE(
                writer_revoke_result ->> 'qdrant_record_count'
                    ~ '^(0|[1-9][0-9]{0,19})$', false
            )
            OR COALESCE((writer_revoke_result ->> 'qdrant_record_count')::numeric, 0)
               > 18446744073709551615::numeric
            OR (
                phase = 'finalize_success'
                AND writer_revoke_result ->> 'qdrant_record_count' = '0'
            )
            OR NOT COALESCE(
               writer_revoke_result ->> 'qdrant_record_inventory_digest'
                   ~ '^sha256:[0-9a-f]{64}$', false
           )
           OR NOT COALESCE(
               writer_revoke_result ->> 'point_evidence_inventory_digest'
                   ~ '^sha256:[0-9a-f]{64}$', false
           )
           OR NOT COALESCE(
               writer_revoke_result ->> 'collection_schema_digest'
                   ~ '^sha256:[0-9a-f]{64}$', false
           ) THEN
            RAISE EXCEPTION USING MESSAGE = 'build_writer_revoke_result_invalid';
        END IF;
        IF phase='finalize_success' AND (
            writer_revoke_task.payload->'non_retrievable_segments_canonical_bytes_hex' IS NULL
            OR writer_revoke_task.payload->'non_retrievable_segments_canonical_bytes_hex'
               IS DISTINCT FROM commit#>'{retrieval_manifest,non_retrievable_segments_canonical_bytes_hex}'
        ) THEN
            RAISE EXCEPTION USING MESSAGE='build_degradation_finalization_identity_mismatch';
        END IF;

        required_cleanup_targets := CASE phase
            WHEN 'finalize_success' THEN ARRAY[
                'build_workspace', 'writer_credential'
            ]::text[]
            ELSE ARRAY[
                'build_workspace', 'cache', 'qdrant_collection',
                'task_workspace', 'writer_credential', 'canonical_content'
            ]::text[]
        END;
        PERFORM 1
          FROM kb_control.deletion_obligation AS obligation
          JOIN kb_control.outbox AS task ON task.outbox_ref = obligation.outbox_ref
         WHERE obligation.space_ref = p_space_ref
           AND obligation.trigger_object_kind = 'build_attempt'
           AND obligation.trigger_object_ref = p_attempt_ref::text
         ORDER BY obligation.obligation_ref
         FOR UPDATE OF obligation, task;
        -- 失败收尾还须核验已登记的暂存目录义务；成功收尾只接收工作区和写凭据退役。
        required_cleanup_targets := required_cleanup_targets || ARRAY(
            SELECT DISTINCT obligation.target_kind FROM kb_control.deletion_obligation AS obligation
             WHERE obligation.space_ref=p_space_ref AND obligation.trigger_object_kind='build_attempt'
               AND obligation.trigger_object_ref=p_attempt_ref::text AND phase='finalize_failure'
               AND obligation.target_kind='snapshot_staging');
        SELECT pg_catalog.count(*)
          INTO cleanup_result_count
          FROM kb_control.deletion_obligation AS obligation
          JOIN kb_control.outbox AS task ON task.outbox_ref = obligation.outbox_ref
         WHERE obligation.space_ref = p_space_ref
           AND obligation.trigger_object_kind = 'build_attempt'
           AND obligation.trigger_object_ref = p_attempt_ref::text
           AND obligation.state = 'succeeded'
           AND task.state = 'succeeded'
           AND task.space_ref = p_space_ref
           AND task.operation_ref = attempt_row.created_operation_ref
           AND ((task.task_type='kb-deletion-once' AND task.payload->>'action_code'='delete_target')
                OR (task.task_type='kb-qdrant-control-once' AND task.payload->>'action_code'='collection_delete'
                    AND obligation.target_kind='qdrant_collection'))
           AND task.payload ->> 'space_ref' = p_space_ref::text
           AND task.payload ->> 'attempt_ref' = p_attempt_ref::text
           AND task.payload ->> 'obligation_ref' = obligation.obligation_ref::text
           AND task.payload ->> 'target_kind' = obligation.target_kind
           AND task.payload ->> 'target_ref' = obligation.target_ref
           AND (task.payload ->> 'due_at')::timestamptz = obligation.due_at
           AND (
               (
                   phase = 'finalize_success'
                   AND task.payload ->> 'terminal_reason_code' = 'successful_index_finalization'
               ) OR (
                   phase = 'finalize_failure'
                   AND (
                       task.payload ->> 'terminal_reason_code' = p_failure_code
                       OR (
                           task.payload ->> 'terminal_reason_code' = 'successful_index_finalization'
                           AND obligation.target_kind = ANY (ARRAY[
                               'build_workspace', 'writer_credential'
                           ]::text[])
                       )
                   )
               )
           )
           AND pg_catalog.jsonb_typeof(task.payload -> 'server_verified_result') = 'object'
           AND (
               (task.task_type='kb-deletion-once'
                AND task.payload #>> '{server_verified_result,obligation_ref}'=obligation.obligation_ref::text
                AND task.payload #>> '{server_verified_result,target_kind}'=obligation.target_kind
                AND task.payload #>> '{server_verified_result,target_ref}'=obligation.target_ref
                AND task.payload #> '{server_verified_result,target_absent}'='true'::jsonb)
               OR (task.task_type='kb-qdrant-control-once' AND obligation.target_kind='qdrant_collection'
                   AND task.payload #>> '{server_verified_result,action_code}'='collection_delete'
                   AND task.payload #>> '{server_verified_result,target_ref}'=obligation.target_ref
                   AND task.payload #> '{server_verified_result,requested_postcondition_matches}'='true'::jsonb
                   AND 'sha256:'||pg_catalog.encode(obligation.result_digest,'hex')
                       =task.payload #>> '{server_verified_result,observed_postcondition_digest}')
           );
        IF cleanup_result_count <> (
               SELECT pg_catalog.count(*)
                 FROM kb_control.deletion_obligation AS obligation
                WHERE obligation.space_ref = p_space_ref
                  AND obligation.trigger_object_kind = 'build_attempt'
                  AND obligation.trigger_object_ref = p_attempt_ref::text
           )
           OR (
               phase = 'finalize_success'
               AND cleanup_result_count <> pg_catalog.cardinality(required_cleanup_targets)
           )
           OR EXISTS (
               SELECT 1
                 FROM kb_control.deletion_obligation AS obligation
                WHERE obligation.space_ref = p_space_ref
                  AND obligation.trigger_object_kind = 'build_attempt'
                  AND obligation.trigger_object_ref = p_attempt_ref::text
                GROUP BY obligation.target_kind, obligation.target_ref
               HAVING pg_catalog.count(*) <> 1
           )
           OR EXISTS (
               SELECT 1
                 FROM kb_control.deletion_obligation AS obligation
                WHERE obligation.space_ref = p_space_ref
                  AND obligation.trigger_object_kind = 'build_attempt'
                  AND obligation.trigger_object_ref = p_attempt_ref::text
                  AND obligation.target_kind = ANY (required_cleanup_targets)
                  AND obligation.target_ref IS DISTINCT FROM CASE obligation.target_kind
                      WHEN 'writer_credential' THEN attempt_row.writer_credential_ref::text
                      WHEN 'canonical_content' THEN p_knowledge_version_ref::text
                         WHEN 'qdrant_collection' THEN attempt_row.collection_ref
                      ELSE p_attempt_ref::text
                  END
           )
           OR EXISTS (
               SELECT 1
                 FROM kb_control.deletion_obligation AS obligation
                WHERE obligation.space_ref = p_space_ref
                  AND obligation.trigger_object_kind = 'build_attempt'
                  AND obligation.trigger_object_ref = p_attempt_ref::text
                  AND obligation.target_kind <> ALL (ARRAY[
                      'evidence_content', 'qdrant_collection', 'postgres_relation',
                      'postgres_wal', 'snapshot_staging', 'canonical_content', 'cache', 'build_workspace',
                      'writer_credential', 'task_workspace'
                  ]::text[])
           )
           OR EXISTS (
               SELECT 1
                 FROM pg_catalog.unnest(required_cleanup_targets) AS required(target_kind)
                WHERE NOT EXISTS (
                    SELECT 1
                      FROM kb_control.deletion_obligation AS obligation
                     WHERE obligation.space_ref = p_space_ref
                       AND obligation.trigger_object_kind = 'build_attempt'
                       AND obligation.trigger_object_ref = p_attempt_ref::text
                       AND obligation.target_kind = required.target_kind
                       AND obligation.target_ref = CASE required.target_kind
                           WHEN 'writer_credential' THEN
                               attempt_row.writer_credential_ref::text
                           WHEN 'canonical_content' THEN p_knowledge_version_ref::text
                         WHEN 'qdrant_collection' THEN attempt_row.collection_ref
                           ELSE p_attempt_ref::text
                       END
                )
           ) THEN
            RAISE EXCEPTION USING MESSAGE = 'build_cleanup_server_result_incomplete';
        END IF;

        IF phase = 'finalize_success' THEN
            IF writer_revoke_result ->> 'qdrant_record_inventory_digest'
                  IS DISTINCT FROM 'sha256:' || (commit -> 'retrieval_manifest'
                                                       ->> 'qdrant_record_inventory_digest_hex')
               OR writer_revoke_result ->> 'point_evidence_inventory_digest'
                  IS DISTINCT FROM 'sha256:' || (commit -> 'retrieval_manifest'
                                                       ->> 'point_evidence_inventory_digest_hex')
               OR writer_revoke_result ->> 'collection_schema_digest'
                  IS DISTINCT FROM 'sha256:' || (commit -> 'retrieval_manifest'
                                                       ->> 'collection_schema_digest_hex') THEN
                RAISE EXCEPTION USING MESSAGE = 'build_qdrant_manifest_result_mismatch';
            END IF;
            authoritative_commit := pg_catalog.jsonb_set(
                pg_catalog.jsonb_set(
                    pg_catalog.jsonb_set(
                        pg_catalog.jsonb_set(
                            commit,
                            '{index_finalization_record,qdrant_record_count}',
                            writer_revoke_result -> 'qdrant_record_count', false
                        ),
                        '{index_finalization_record,qdrant_record_inventory_digest_hex}',
                        pg_catalog.to_jsonb(pg_catalog.substr(
                            writer_revoke_result ->> 'qdrant_record_inventory_digest', 8
                        )), false
                    ),
                    '{index_finalization_record,writer_credential_negative_probe_verified}',
                    pg_catalog.to_jsonb(true), false
                ),
                '{index_finalization_record,temporary_attempt_resources_zero}',
                pg_catalog.to_jsonb(true), false
            );
        END IF;
    END IF;

    IF phase='append_file_receipts' THEN
        IF NOT p_succeeded OR p_failure_code IS NOT NULL OR attempt_row.state<>'running' OR version_row.state<>'building'
           OR attempt_row.reuse_base IS NULL OR clock_timestamp()>=least(attempt_row.started_at+interval '20 hours',attempt_row.credential_expires_at)
           OR jsonb_typeof(commit->'file_points') IS DISTINCT FROM 'object'
           OR (SELECT count(*) FROM jsonb_object_keys(commit->'file_points')) NOT BETWEEN 1 AND 256 THEN
            RAISE EXCEPTION USING MESSAGE='build_file_receipt_invalid';
        END IF;
        PERFORM set_config('kb_control.space_ref',p_space_ref::text,true);
        INSERT INTO kb_catalog.file_point_receipt(space_ref,knowledge_version_ref,attempt_ref,source_version_ref,origin_point_ref,point_write_digest)
        SELECT p_space_ref,p_knowledge_version_ref,p_attempt_ref,m.source_version_ref,e.evidence_unit_ref,decode(item.digest,'hex')
          FROM jsonb_each_text(commit->'file_points') item(ref,digest)
          JOIN kb_catalog.evidence_unit e ON (e.space_ref,e.evidence_unit_ref)=(p_space_ref,item.ref::uuid)
          JOIN kb_catalog.material mat ON (mat.space_ref,mat.material_ref)=(p_space_ref,e.material_ref)
          JOIN kb_catalog.file_evidence_member m ON (m.space_ref,m.attempt_ref,m.source_version_ref)=(p_space_ref,p_attempt_ref,mat.source_version_ref)
         WHERE m.origin_attempt_ref<>p_attempt_ref AND m.origin_attempt_ref=e.attempt_ref
           AND e.knowledge_version_ref=m.origin_version_ref AND item.digest ~ '^[0-9a-f]{64}$'
        ON CONFLICT DO NOTHING;
        GET DIAGNOSTICS added_file_points = ROW_COUNT;
        IF EXISTS (SELECT 1 FROM jsonb_each_text(commit->'file_points') i(ref,digest)
                    LEFT JOIN kb_catalog.file_point_receipt r ON (r.space_ref,r.attempt_ref,r.origin_point_ref)=
                         (p_space_ref,p_attempt_ref,i.ref::uuid)
                   WHERE r.origin_point_ref IS NULL OR i.digest IS DISTINCT FROM encode(r.point_write_digest,'hex')) THEN
            RAISE EXCEPTION USING MESSAGE='build_file_receipt_mismatch';
        END IF;
        UPDATE kb_control.build_attempt a SET reuse_summary=jsonb_set(a.reuse_summary,'{reused}',
               to_jsonb((a.reuse_summary->>'reused')::bigint+added_file_points))
         WHERE (a.space_ref,a.attempt_ref)=(p_space_ref,p_attempt_ref) AND added_file_points>0;
        RETURN QUERY SELECT a.* FROM kb_control.build_attempt a WHERE (a.space_ref,a.attempt_ref)=(p_space_ref,p_attempt_ref);
        RETURN;
    END IF;
    IF phase = 'append_evidence_batch' THEN
        IF attempt_row.state <> 'running'
           OR version_row.state <> 'building'
           OR version_row.accepted_attempt_ref IS NOT NULL
           OR pg_catalog.clock_timestamp() >= attempt_row.started_at + interval '20 hours'
           OR pg_catalog.clock_timestamp() >= attempt_row.credential_expires_at
           OR NOT p_succeeded
           OR p_failure_code IS NOT NULL THEN
            RAISE EXCEPTION USING MESSAGE = 'build_append_state_conflict';
        END IF;
        batch_reuse := commit->'reuse_summary';
        IF pg_catalog.jsonb_typeof(batch_reuse) IS DISTINCT FROM 'object'
           OR ARRAY(SELECT key FROM pg_catalog.jsonb_object_keys(batch_reuse) AS item(key) ORDER BY key)
              IS DISTINCT FROM ARRAY['reasons','recomputed','reused']::text[]
           OR NOT COALESCE(batch_reuse->>'reused' ~ '^(0|[1-9][0-9]?)$',false)
           OR NOT COALESCE(batch_reuse->>'recomputed' ~ '^(0|[1-9][0-9]?)$',false)
           OR pg_catalog.jsonb_typeof(batch_reuse->'reused') IS DISTINCT FROM 'number'
           OR pg_catalog.jsonb_typeof(batch_reuse->'recomputed') IS DISTINCT FROM 'number'
           OR pg_catalog.jsonb_typeof(batch_reuse->'reasons') IS DISTINCT FROM 'object'
           OR (batch_reuse->>'reused')::integer+(batch_reuse->>'recomputed')::integer
              IS DISTINCT FROM pg_catalog.jsonb_array_length(commit->'evidence_units')
           OR pg_catalog.jsonb_array_length(commit->'evidence_units') NOT BETWEEN 1 AND 16
           OR EXISTS (SELECT 1 FROM pg_catalog.jsonb_each(batch_reuse->'reasons') AS item(key,value)
                       WHERE key NOT IN ('no_base','base_unavailable','profile_changed','material_changed',
                                         'vector_missing','vector_invalid','read_unavailable')
                          OR pg_catalog.jsonb_typeof(value)<>'number' OR value::text !~ '^[1-9][0-9]?$')
           OR COALESCE((SELECT sum(value::integer) FROM pg_catalog.jsonb_each_text(batch_reuse->'reasons')),0)
              <> (batch_reuse->>'recomputed')::integer
           OR (attempt_row.reuse_base IS NULL AND (batch_reuse->>'reused')::integer>0) THEN
            RAISE EXCEPTION USING MESSAGE='build_reuse_summary_invalid';
        END IF;
        authoritative_commit := (commit-'cas_publication_ref'-'reuse_summary') || pg_catalog.jsonb_build_object(
            '_server_build_input_digest_hex',
            pg_catalog.encode(version_row.build_input_digest, 'hex'),
            '_server_source_version_refs',
            pg_catalog.jsonb_path_query_array(governance_snapshot, '$.sources[*].source_version_ref')
        );
        PERFORM kb_catalog.finish_import_package_processing(authoritative_commit);
        PERFORM kb_control.adopt_cas_publication_v1(commit,pg_catalog.decode(commit->>'batch_digest_hex','hex'));
        -- CAS 采用拒绝已结算批次；重复提交整体回滚，不重复累计。
        SELECT COALESCE(pg_catalog.jsonb_object_agg(reason,total),'{}'::jsonb) INTO reuse_reasons
          FROM (SELECT key AS reason,sum(value::bigint) AS total FROM (
              SELECT key,value FROM pg_catalog.jsonb_each_text(attempt_row.reuse_summary->'reasons')
              UNION ALL SELECT key,value FROM pg_catalog.jsonb_each_text(batch_reuse->'reasons')
          ) AS counts GROUP BY key) AS totals;
        UPDATE kb_control.build_attempt AS current SET reuse_summary=pg_catalog.jsonb_build_object(
            'reused',(attempt_row.reuse_summary->>'reused')::bigint+(batch_reuse->>'reused')::bigint,
            'recomputed',(attempt_row.reuse_summary->>'recomputed')::bigint+(batch_reuse->>'recomputed')::bigint,
            'reasons',reuse_reasons)
         WHERE current.space_ref=p_space_ref AND current.attempt_ref=p_attempt_ref;
        RETURN QUERY
        SELECT attempt.* FROM kb_control.build_attempt AS attempt
         WHERE attempt.space_ref = p_space_ref AND attempt.attempt_ref = p_attempt_ref;
        RETURN;
    END IF;

    IF phase IN ('request_success_revoke', 'request_failure_revoke') THEN
        IF attempt_row.state NOT IN ('running', 'revoking')
           OR version_row.state <> 'building' THEN
            RAISE EXCEPTION USING MESSAGE = 'build_revoke_request_state_conflict';
        END IF;
        IF phase = 'request_success_revoke' THEN
            IF NOT p_succeeded OR p_failure_code IS NOT NULL THEN
                RAISE EXCEPTION USING MESSAGE = 'build_success_revoke_envelope_invalid';
            END IF;
            cleanup_targets := ARRAY[
                'writer_credential', 'build_workspace'
            ]::text[];
            cleanup_reason_code := 'successful_index_finalization';
            -- 在任何撤销或清理副作用前，先证明每项预期材料都已有证据，且没有
            -- 快照外材料混入当前尝试。
            -- 只由 control owner 从已冻结、已复核的评审生成材料全集；工作器不能指定此字段。
            PERFORM kb_catalog.finish_import_package_processing(commit || pg_catalog.jsonb_build_object(
                '_server_source_version_refs',
                pg_catalog.jsonb_path_query_array(governance_snapshot, '$.sources[*].source_version_ref')
            ));
        ELSE
            IF p_succeeded
               OR p_failure_code IS NULL
               OR p_failure_code !~ '^[a-z][a-z0-9_]{0,127}$' THEN
                RAISE EXCEPTION USING MESSAGE = 'build_failure_revoke_envelope_invalid';
            END IF;
            cleanup_targets := ARRAY[
                'writer_credential', 'qdrant_collection', 'build_workspace', 'cache',
                'task_workspace', 'canonical_content'
            ]::text[];
            cleanup_reason_code := p_failure_code;
        END IF;
        SELECT pg_catalog.count(*),
               pg_catalog.min(existing_revoke.outbox_ref::text)::uuid
          INTO writer_revoke_count, writer_revoke_ref
          FROM kb_control.outbox AS existing_revoke
         WHERE existing_revoke.space_ref = p_space_ref
           AND existing_revoke.task_type = 'kb-qdrant-control-once'
           AND existing_revoke.payload ->> 'action_code' = 'writer_credential_revoke'
           AND existing_revoke.payload ->> 'attempt_ref' = p_attempt_ref::text;
        IF writer_revoke_count = 0 THEN
            INSERT INTO kb_control.outbox (
                outbox_ref, space_ref, operation_ref, task_type, payload, state
            ) VALUES (
                pg_catalog.uuidv7(), p_space_ref, attempt_row.created_operation_ref,
                'kb-qdrant-control-once',
                pg_catalog.jsonb_build_object(
                    'action_code', 'writer_credential_revoke',
                    'attempt_ref', p_attempt_ref,
                    'collection_ref', attempt_row.collection_ref,
                    'writer_credential_ref', attempt_row.writer_credential_ref,
                    'target_ref', attempt_row.writer_credential_ref,
                    'terminal_reason_code', cleanup_reason_code
                ) || CASE WHEN phase='request_success_revoke' THEN pg_catalog.jsonb_build_object(
                    'non_retrievable_segments_canonical_bytes_hex',commit->'non_retrievable_segments_canonical_bytes_hex'
                ) ELSE '{}'::jsonb END,
                'pending'
            );
        ELSIF writer_revoke_count = 1 THEN
            SELECT task.* INTO STRICT writer_revoke_task
              FROM kb_control.outbox AS task
             WHERE task.outbox_ref = writer_revoke_ref
             FOR UPDATE;
            IF writer_revoke_task.operation_ref IS DISTINCT FROM attempt_row.created_operation_ref
               OR writer_revoke_task.payload - 'reconciliation' - 'server_verified_result' - 'non_retrievable_segments_canonical_bytes_hex' - 'writer_operation_ref'
                  IS DISTINCT FROM pg_catalog.jsonb_build_object(
                      'action_code', 'writer_credential_revoke',
                      'attempt_ref', p_attempt_ref,
                      'collection_ref', attempt_row.collection_ref,
                      'writer_credential_ref', attempt_row.writer_credential_ref,
                      'target_ref', attempt_row.writer_credential_ref,
                      'terminal_reason_code',
                          writer_revoke_task.payload ->> 'terminal_reason_code'
               )
               OR (writer_revoke_task.payload ? 'writer_operation_ref'
                   AND writer_revoke_task.payload ->> 'writer_operation_ref'
                       IS DISTINCT FROM attempt_row.created_operation_ref::text)
               OR (
                   writer_revoke_task.payload ->> 'terminal_reason_code'
                       IS DISTINCT FROM cleanup_reason_code
                   AND NOT (
                       phase = 'request_failure_revoke'
                       AND writer_revoke_task.payload ->> 'terminal_reason_code' = 'successful_index_finalization'
                   )
               ) THEN
                RAISE EXCEPTION USING MESSAGE = 'build_writer_revoke_identity_mismatch';
            END IF;
            IF phase='request_success_revoke' AND
               writer_revoke_task.payload->'non_retrievable_segments_canonical_bytes_hex'
                   IS DISTINCT FROM commit->'non_retrievable_segments_canonical_bytes_hex' THEN
                RAISE EXCEPTION USING MESSAGE='build_degradation_revoke_identity_mismatch';
            END IF;
        ELSE
            RAISE EXCEPTION USING MESSAGE = 'build_writer_revoke_not_unique';
        END IF;

        IF EXISTS (
            SELECT 1 FROM kb_control.outbox AS existing_cleanup
             WHERE existing_cleanup.space_ref = p_space_ref
               AND existing_cleanup.operation_ref = attempt_row.created_operation_ref
               AND existing_cleanup.task_type IN ('kb-deletion-once', 'kb-qdrant-control-once')
               AND existing_cleanup.payload ->> 'attempt_ref' = p_attempt_ref::text
                AND existing_cleanup.payload ? 'terminal_reason_code'
                AND existing_cleanup.payload ->> 'terminal_reason_code' <> cleanup_reason_code
        ) AND NOT (
            -- 索引完成记录写入后发现旧凭据仍可用或清理任务明确失败时，只允许单向
            -- 升级为失败清理。已登记义务保留原始回执，新增义务使用同一个明确
            -- failure code；未知结果仍停留在 revoking，由对账任务处理。
            phase = 'request_failure_revoke'
            AND attempt_row.state = 'revoking'
            AND EXISTS (
                SELECT 1 FROM kb_control.outbox AS success_cleanup
                 WHERE success_cleanup.space_ref = p_space_ref
                   AND success_cleanup.operation_ref = attempt_row.created_operation_ref
                   AND success_cleanup.task_type IN (
                       'kb-deletion-once', 'kb-qdrant-control-once'
                   )
                   AND success_cleanup.payload ->> 'attempt_ref' = p_attempt_ref::text
                   AND success_cleanup.payload ->> 'terminal_reason_code' = 'successful_index_finalization'
            )
            AND NOT EXISTS (
                SELECT 1 FROM kb_control.outbox AS mismatched_cleanup
                 WHERE mismatched_cleanup.space_ref = p_space_ref
                   AND mismatched_cleanup.operation_ref = attempt_row.created_operation_ref
                   AND mismatched_cleanup.task_type IN (
                       'kb-deletion-once', 'kb-qdrant-control-once'
                   )
                   AND mismatched_cleanup.payload ->> 'attempt_ref' = p_attempt_ref::text
                   AND mismatched_cleanup.payload ? 'terminal_reason_code'
                   AND (
                       mismatched_cleanup.payload ->> 'terminal_reason_code'
                          NOT IN ('successful_index_finalization', cleanup_reason_code)
                       OR (
                           mismatched_cleanup.payload ->> 'terminal_reason_code' = 'successful_index_finalization'
                           AND mismatched_cleanup.payload ->> 'target_kind' NOT IN (
                               'writer_credential', 'build_workspace'
                           )
                       )
                   )
            )
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'build_cleanup_reason_mismatch';
        END IF;
        IF attempt_row.state = 'running' THEN
            UPDATE kb_control.build_attempt AS attempt
               SET state = 'revoking'
             WHERE attempt.space_ref = p_space_ref
               AND attempt.attempt_ref = p_attempt_ref
               AND attempt.state = 'running'
               AND attempt.worker_start_ref = p_worker_start_ref;
            IF NOT FOUND THEN
                RAISE EXCEPTION USING MESSAGE = 'build_revoke_request_conflict';
            END IF;
            PERFORM kb_control.signal_publication_step_v1(attempt_row.created_operation_ref);
        END IF;
    ELSIF phase = 'finalize_success' THEN
        IF attempt_row.state <> 'revoking'
           OR version_row.state <> 'building'
           OR version_row.accepted_attempt_ref IS NOT NULL
           OR NOT p_succeeded
           OR p_failure_code IS NOT NULL
           OR commit -> 'retrieval_manifest' ->> 'collection_ref'
              <> attempt_row.collection_ref
           OR (commit -> 'freshness_snapshot' ->> 'access_revision')::bigint
              > current_access_revision
           OR (commit -> 'freshness_snapshot' ->> 'access_revision')::bigint < version_row.built_access_revision THEN
            RAISE EXCEPTION USING MESSAGE = 'build_finalize_success_state_conflict';
        END IF;
        IF current_space_state <> 'active'
           OR pending_access_revision IS NOT NULL
           THEN
            RAISE EXCEPTION USING MESSAGE = 'build_access_revision_mismatch';
        END IF;
        -- 冲突评审和资料集合取受理时的冻结输入；当前授权已由共同检查核定。
        governance_previous_space := pg_catalog.current_setting('kb_control.space_ref',true);
        BEGIN
        PERFORM pg_catalog.set_config('kb_control.space_ref',p_space_ref::text,true);
        SELECT operation.* INTO STRICT governance_operation FROM kb_control.operation AS operation
         WHERE operation.operation_ref=attempt_row.created_operation_ref
           AND operation.command_type='knowledge_version.build.v1';
        IF governance_operation.build_request_canonical_bytes IS NULL THEN
            RAISE EXCEPTION USING MESSAGE='build_governance_review_missing';
        END IF;
        governance_review := pg_catalog.convert_from(governance_operation.build_request_canonical_bytes,'UTF8')::jsonb
            #> '{payload,source_governance_review}';
        governance_evaluated_at := (commit #>> '{freshness_snapshot,evaluated_at}')::timestamptz;
        IF governance_evaluated_at > pg_catalog.clock_timestamp() THEN
            RAISE EXCEPTION USING MESSAGE='build_freshness_observation_invalid';
        END IF;
        WITH sources AS (
            SELECT value FROM pg_catalog.jsonb_array_elements(governance_snapshot->'sources') AS source(value)
        )
        SELECT pg_catalog.jsonb_build_object('schema_version',1,'space_ref',p_space_ref,
                   'knowledge_version_ref',p_knowledge_version_ref,'source_versions',
                   pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                       'source_ref',value->'source_ref','source_version_ref',value->'source_version_ref'
                   ) ORDER BY value->>'source_ref',value->>'source_version_ref')),
               pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                   'source_ref',value->'source_ref','source_version_ref',value->'source_version_ref',
                   'current_source_version_ref',value->'current_source_version_ref',
                   'currentness',value->'currentness','access_state',value->'access_state',
                   'conflict_group_ref',value->'conflict_group_ref'
               ) ORDER BY value->>'source_ref',value->>'source_version_ref'),
               pg_catalog.min((value->>'rights_expires_at')::timestamptz)
          INTO governance_universe,governance_states,governance_valid_through FROM sources;
        IF governance_valid_through<=pg_catalog.clock_timestamp()
           OR (commit #>> '{freshness_snapshot,valid_through}')::timestamptz IS DISTINCT FROM governance_valid_through
           OR EXISTS (
               SELECT 1 FROM pg_catalog.jsonb_array_elements(commit #> '{freshness_snapshot,source_items}') AS supplied(value)
                 FULL JOIN pg_catalog.jsonb_array_elements(governance_snapshot->'sources') AS frozen(value)
                   ON frozen.value->>'source_version_ref'=supplied.value->>'source_version_ref'
                WHERE frozen.value IS NULL OR supplied.value IS NULL
                   OR supplied.value->'conflict_group_ref' IS DISTINCT FROM frozen.value->'conflict_group_ref'
           ) THEN
            RAISE EXCEPTION USING MESSAGE='build_governance_review_universe_changed';
        END IF;
        governance_lineages := governance_snapshot->'lineages';
        governance_supersession := pg_catalog.jsonb_build_object('schema_version',1,'space_ref',p_space_ref,
            'knowledge_version_ref',p_knowledge_version_ref,'source_states',governance_states,
            'lineage_declarations',governance_lineages);
        governance_policy := '{"schema_version":1,"time_intent":"current","required_currentness":"current","required_access_state":"readable","conflict_policy":"preserve_explicit_groups_for_query_guard","rights_effective_comparison":"inclusive","rights_expiry_comparison":"exclusive","business_effective_comparison":"metadata_only","valid_through_rule":"earliest_selected_rights_expiry"}'::jsonb;
        IF pg_catalog.decode(commit #>> '{freshness_snapshot,source_version_universe_digest_hex}','hex')
              IS DISTINCT FROM pg_catalog.sha256(kb_catalog.canonical_json_v1(governance_universe))
           OR pg_catalog.decode(commit #>> '{freshness_snapshot,supersession_digest_hex}','hex')
              IS DISTINCT FROM pg_catalog.sha256(kb_catalog.canonical_json_v1(governance_supersession))
           OR pg_catalog.decode(commit #>> '{freshness_snapshot,freshness_policy_digest_hex}','hex')
              IS DISTINCT FROM pg_catalog.sha256(kb_catalog.canonical_json_v1(governance_policy)) THEN
            RAISE EXCEPTION USING MESSAGE='build_freshness_governance_digest_mismatch';
        END IF;
        PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(governance_previous_space,''),true);
        EXCEPTION WHEN OTHERS THEN
            PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(governance_previous_space,''),true);
            RAISE;
        END;
        PERFORM kb_catalog.finish_import_package_processing(authoritative_commit || pg_catalog.jsonb_build_object(
            '_server_source_version_refs',
            pg_catalog.jsonb_path_query_array(governance_snapshot, '$.sources[*].source_version_ref')
        ));
        manifest_ref := (authoritative_commit -> 'retrieval_manifest'
                         ->> 'retrieval_manifest_ref')::uuid;
        UPDATE kb_control.build_attempt AS attempt
           SET state = 'succeeded', retrieval_manifest_ref = manifest_ref,
               failure_code = NULL, finished_at = pg_catalog.clock_timestamp()
         WHERE attempt.space_ref = p_space_ref
           AND attempt.attempt_ref = p_attempt_ref
           AND attempt.state = 'revoking';
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'build_finalize_success_conflict';
        END IF;
        UPDATE kb_control.knowledge_version AS version
           SET state = 'ready',
               state_revision = version.state_revision + 1,
               accepted_attempt_ref = p_attempt_ref,
               collection_ref = commit -> 'retrieval_manifest' ->> 'collection_ref'
         WHERE version.space_ref = p_space_ref
           AND version.knowledge_version_ref = p_knowledge_version_ref
           AND version.state = 'building'
           AND version.accepted_attempt_ref IS NULL;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'knowledge_version_index_finalization_conflict';
        END IF;
        UPDATE kb_control.operation AS operation
           SET state = 'succeeded',
               result_digest = pg_catalog.sha256(kb_catalog.canonical_json_v1(commit->'retrieval_manifest')),
               completed_at = pg_catalog.clock_timestamp()
         WHERE operation.operation_ref = attempt_row.created_operation_ref
           AND operation.state IN ('accepted','running','result_unknown');
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE='build_completion_operation_conflict';
        END IF;
        PERFORM kb_control.signal_publication_step_v1(attempt_row.created_operation_ref);
        RETURN QUERY
        SELECT attempt.* FROM kb_control.build_attempt AS attempt
         WHERE attempt.space_ref = p_space_ref AND attempt.attempt_ref = p_attempt_ref;
        RETURN;
    ELSIF phase = 'finalize_failure' THEN
        terminal_state := commit ->> 'terminal_state';
        IF attempt_row.state <> 'revoking'
           OR p_succeeded
           OR p_failure_code IS NULL
           OR p_failure_code !~ '^[a-z][a-z0-9_]{0,127}$'
           OR terminal_state NOT IN ('failed', 'orphaned') THEN
            RAISE EXCEPTION USING MESSAGE = 'build_finalize_failure_envelope_invalid';
        END IF;
        UPDATE kb_control.build_attempt AS attempt
           SET state = terminal_state, retrieval_manifest_ref = NULL,
               failure_code = p_failure_code, finished_at = pg_catalog.clock_timestamp()
         WHERE attempt.space_ref = p_space_ref
           AND attempt.attempt_ref = p_attempt_ref
           AND attempt.state = 'revoking';
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'build_finalize_failure_conflict';
        END IF;
        UPDATE kb_control.knowledge_version AS version
           SET state = 'failed', state_revision = version.state_revision + 1,
               accepted_attempt_ref = NULL, collection_ref = NULL
         WHERE version.space_ref = p_space_ref
           AND version.knowledge_version_ref = p_knowledge_version_ref
           AND version.state = 'building';
        UPDATE kb_control.operation AS operation
           SET state = 'failed_terminal',
               result_digest = pg_catalog.sha256(
                   operation.request_digest
                   || pg_catalog.convert_to(
                       '|operation_failure_v1|failed_terminal|' || p_failure_code, 'UTF8'
                   )
               ),
               failure_code = p_failure_code,
               completed_at = pg_catalog.clock_timestamp()
         WHERE operation.operation_ref = attempt_row.created_operation_ref
           AND operation.state IN ('accepted', 'running');
        RETURN QUERY
        SELECT attempt.* FROM kb_control.build_attempt AS attempt
         WHERE attempt.space_ref = p_space_ref AND attempt.attempt_ref = p_attempt_ref;
        RETURN;
    END IF;

    IF cleanup_targets IS NULL THEN
        RAISE EXCEPTION USING MESSAGE = 'build_phase_no_terminal_action';
    END IF;
    -- 一次完成请求只生成一个服务器截止时刻；obligation 与 outbox 必须
    -- 共享该值，删除服务领取时才能对不可变绑定执行精确 CAS。
    cleanup_due_at := pg_catalog.clock_timestamp();
    FOR cleanup_target, cleanup_target_ref IN
        SELECT distinct_target.target_kind, distinct_target.target_ref
          FROM (
            SELECT DISTINCT cleanup_union.target_kind, cleanup_union.target_ref
              FROM (
              SELECT fixed_target.target_kind,
                     CASE fixed_target.target_kind
                         WHEN 'writer_credential' THEN attempt_row.writer_credential_ref::text
                         WHEN 'canonical_content' THEN p_knowledge_version_ref::text
                         WHEN 'qdrant_collection' THEN attempt_row.collection_ref
                         ELSE p_attempt_ref::text
                     END AS target_ref
                FROM pg_catalog.unnest(cleanup_targets) AS fixed_target(target_kind)
              UNION ALL
              SELECT catalog_target.target_kind, catalog_target.target_ref
                FROM kb_catalog.process_catalog_deletion_v1(
                         'list_targets', p_space_ref, 'build_attempt',
                         p_attempt_ref::text,
                         NULL::uuid, NULL::uuid, NULL::text, NULL::text
                     ) AS catalog_target
               WHERE cleanup_reason_code <> 'successful_index_finalization'
              ) AS cleanup_union
          ) AS distinct_target
         ORDER BY pg_catalog.convert_to(distinct_target.target_kind, 'UTF8'),
                  pg_catalog.convert_to(distinct_target.target_ref, 'UTF8')
    LOOP
        IF NOT EXISTS (
            SELECT 1 FROM kb_control.deletion_obligation AS obligation
             WHERE obligation.space_ref = p_space_ref
               AND obligation.trigger_object_kind = 'build_attempt'
               AND obligation.trigger_object_ref = p_attempt_ref::text
               AND obligation.target_kind = cleanup_target
               AND obligation.target_ref = cleanup_target_ref
        ) THEN
            generated_outbox_ref := pg_catalog.uuidv7();
            generated_obligation_ref := pg_catalog.uuidv7();
            INSERT INTO kb_control.outbox (
                outbox_ref, space_ref, operation_ref, task_type, payload, state
            ) VALUES (
                generated_outbox_ref, p_space_ref, attempt_row.created_operation_ref,
                CASE WHEN cleanup_target='qdrant_collection'
                     THEN 'kb-qdrant-control-once' ELSE 'kb-deletion-once' END,
                pg_catalog.jsonb_build_object(
                    'action_code', CASE WHEN cleanup_target='qdrant_collection'
                                        THEN 'collection_delete' ELSE 'delete_target' END,
                    'obligation_ref', generated_obligation_ref,
                    'space_ref', p_space_ref,
                    'attempt_ref', p_attempt_ref,
                    'target_kind', cleanup_target,
                    'target_ref', cleanup_target_ref,
                    'due_at', cleanup_due_at,
                    'terminal_reason_code', cleanup_reason_code
                ) || CASE WHEN cleanup_target='qdrant_collection'
                          THEN pg_catalog.jsonb_build_object('collection_ref',attempt_row.collection_ref)
                          ELSE '{}'::jsonb END,
                'pending'
            );
            INSERT INTO kb_control.deletion_obligation (
                obligation_ref, space_ref, trigger_object_kind, trigger_object_ref,
                target_kind, target_ref, due_at, outbox_ref, state,
                created_operation_ref
            ) VALUES (
                generated_obligation_ref, p_space_ref, 'build_attempt', p_attempt_ref::text,
                cleanup_target, cleanup_target_ref, cleanup_due_at,
                generated_outbox_ref, 'pending', attempt_row.created_operation_ref
            );
        END IF;
    END LOOP;
    RETURN QUERY
    SELECT attempt.* FROM kb_control.build_attempt AS attempt
     WHERE attempt.space_ref = p_space_ref AND attempt.attempt_ref = p_attempt_ref;
END;
$_$;


ALTER FUNCTION kb_control.complete_build_attempt(commit jsonb, p_succeeded boolean, p_failure_code text) OWNER TO kb_control_owner;

--
