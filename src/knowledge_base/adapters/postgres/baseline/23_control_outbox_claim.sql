-- Name: outbox; Type: TABLE; Schema: kb_control; Owner: kb_control_owner
--

CREATE TABLE kb_control.outbox (
    outbox_ref uuid NOT NULL,
    space_ref uuid,
    operation_ref uuid NOT NULL,
    task_type text NOT NULL,
    payload jsonb NOT NULL,
    payload_canonical_bytes bytea,
    payload_digest bytea,
    state text NOT NULL,
    attempt_count integer DEFAULT 0 NOT NULL,
    next_attempt_at timestamp(6) with time zone,
    external_result_digest bytea,
    created_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    completed_at timestamp(6) with time zone,
    CONSTRAINT outbox_attempt_count_check CHECK ((attempt_count >= 0)),
    CONSTRAINT outbox_check CHECK (((payload_canonical_bytes IS NULL) = (payload_digest IS NULL))),
    CONSTRAINT outbox_check1 CHECK (((task_type = 'kb-access-change-publish-once'::text) = ((payload_canonical_bytes IS NOT NULL) AND (payload_digest IS NOT NULL)))),
    CONSTRAINT outbox_check2 CHECK (((payload_canonical_bytes IS NULL) OR (sha256(payload_canonical_bytes) = payload_digest))),
    CONSTRAINT outbox_check3 CHECK (((next_attempt_at IS NULL) OR (state = 'failed'::text))),
    CONSTRAINT outbox_check4 CHECK (((state = ANY (ARRAY['succeeded'::text, 'failed'::text])) = (completed_at IS NOT NULL))),
    CONSTRAINT outbox_external_result_digest_check CHECK (((external_result_digest IS NULL) OR (octet_length(external_result_digest) = 32))),
    CONSTRAINT outbox_outbox_ref_check CHECK ((((get_byte(uuid_send(outbox_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(outbox_ref), 8) >> 6) = 2))),
    CONSTRAINT outbox_payload_digest_check CHECK (((payload_digest IS NULL) OR (octet_length(payload_digest) = 32))),
    CONSTRAINT outbox_state_check CHECK ((state = ANY (ARRAY['pending'::text, 'running'::text, 'succeeded'::text, 'failed'::text, 'result_unknown'::text]))),
    CONSTRAINT outbox_task_type_check CHECK ((task_type = ANY (ARRAY['kb-access-change-publish-once'::text, 'kb-backup-once'::text, 'kb-backup-retention-once'::text, 'kb-deletion-once'::text, 'kb-postgres-backup-once'::text, 'kb-postgres-restore-verify-once'::text, 'kb-qdrant-control-once'::text, 'kb-qdrant-restore-verify-once'::text, 'kb-qdrant-snapshot-once'::text, 'kb-recovery-verify-once'::text, 'kb-release-evaluation-once'::text, 'kb-restic-restore-once'::text])))
);

ALTER TABLE ONLY kb_control.outbox FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_control.outbox OWNER TO kb_control_owner;

--

-- 冻结判断和任务前置条件由领取、对账与进度摘要共用；不承担任务状态更新或行锁。
CREATE FUNCTION kb_control.backup_member_freeze_active_v1() RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
SELECT EXISTS (
        SELECT 1 FROM kb_control.backup_set AS active_backup
         WHERE active_backup.state = 'creating'
           AND NOT EXISTS (
               SELECT 1 FROM kb_control.outbox AS release_task
                WHERE release_task.operation_ref = active_backup.created_operation_ref
                  AND release_task.task_type = 'kb-backup-once'
           )
    );
$$;
ALTER FUNCTION kb_control.backup_member_freeze_active_v1() OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.backup_member_freeze_active_v1() FROM PUBLIC;

CREATE FUNCTION kb_control.outbox_dependencies_ready_v1(p_task kb_control.outbox,p_backup_freeze_active boolean) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
SELECT COALESCE((
        (p_task).task_type <> 'kb-qdrant-control-once' OR (p_task).payload->>'action_code'<>'collection_delete'
        OR NOT (p_task).payload ? 'obligation_ref' OR EXISTS (
            SELECT 1 FROM kb_control.deletion_obligation AS governed
             WHERE governed.outbox_ref=(p_task).outbox_ref AND governed.space_ref=(p_task).space_ref
               AND governed.created_operation_ref=(p_task).operation_ref
               AND governed.target_kind='qdrant_collection' AND governed.target_ref=(p_task).payload->>'collection_ref'
               AND governed.trigger_object_kind IN ('space','source_version','source_lineage','knowledge_version')
        ) OR EXISTS (
            SELECT 1 FROM kb_control.build_attempt AS attempt
            JOIN kb_control.outbox AS revoke ON revoke.space_ref=attempt.space_ref
             AND revoke.payload->>'attempt_ref'=attempt.attempt_ref::text
             AND revoke.task_type='kb-qdrant-control-once'
             AND revoke.payload->>'action_code'='writer_credential_revoke'
             AND revoke.state='succeeded'
             AND revoke.payload#>'{server_verified_result,writer_credential_negative_probe_verified}'='true'::jsonb
            WHERE attempt.space_ref=(p_task).space_ref
              AND EXISTS (SELECT 1 FROM kb_control.deletion_obligation AS own
                           WHERE own.outbox_ref=(p_task).outbox_ref AND own.space_ref=attempt.space_ref
                             AND own.created_operation_ref=(p_task).operation_ref
                             AND own.trigger_object_kind='build_attempt'
                             AND own.trigger_object_ref=attempt.attempt_ref::text)
              AND attempt.attempt_ref::text=(p_task).payload->>'attempt_ref'
              AND attempt.collection_ref=(p_task).payload->>'target_ref'
              AND attempt.state IN ('revoking','failed','orphaned','canceled')
        )
    )
    AND ((p_task).task_type<>'kb-deletion-once' OR (p_task).payload->>'target_kind' NOT IN ('build_workspace','snapshot_staging')
         OR NOT EXISTS (SELECT 1 FROM kb_control.outbox AS sibling
                         WHERE sibling.outbox_ref<>(p_task).outbox_ref AND sibling.space_ref=(p_task).space_ref
                           AND sibling.task_type='kb-deletion-once'
                           AND sibling.payload->>'target_kind' IN ('build_workspace','snapshot_staging')
                           AND sibling.payload->>'target_ref'=(p_task).payload->>'target_ref'
                           AND sibling.state IN ('running','result_unknown')))
    AND NOT EXISTS (
        SELECT 1 FROM kb_control.deletion_obligation AS own
          JOIN kb_control.space_registry AS registry ON registry.space_ref=own.space_ref
         WHERE own.outbox_ref=(p_task).outbox_ref
           AND own.trigger_object_kind IN ('space','source_version','source_lineage','operation')
           AND registry.pending_access_revision IS NOT NULL
    )
    -- 新领取与本空间实际写入互斥。对账沿用原尝试；无关空间和构建自身的收尾可继续。
    AND ((p_task).state IN ('running','result_unknown') OR NOT EXISTS (
        SELECT 1 FROM kb_control.deletion_obligation own
        WHERE own.outbox_ref=(p_task).outbox_ref AND own.space_ref=(p_task).space_ref
          AND own.trigger_object_kind IN ('space','source_version','source_lineage','knowledge_version','operation')
          AND (EXISTS (SELECT 1 FROM kb_control.operation writer
                       LEFT JOIN kb_control.import_cleanup_wait blocked ON blocked.operation_ref=writer.operation_ref
                       WHERE writer.space_ref=own.space_ref
                       AND writer.command_type='import_package.accept.v1'
                       AND kb_control.pending_cas_cleanup_v1(writer.space_ref,blocked.object_digests) IS NULL
                       AND (writer.state='running' OR (
                           writer.state='accepted' AND writer.accepted_authority#>>'{actor,identity_source}'='workbench'
                           AND kb_catalog.available_import_slots_v1()>0
                           -- 从受理后本空间首个完成项起，留出一轮工作台唤醒时间。停摆的导入不能无限延后清理。
                           AND statement_timestamp() < interval '30 seconds' + (
                               SELECT min(done.completed_at) FROM kb_control.deletion_obligation done
                               WHERE done.space_ref=own.space_ref AND done.completed_at>=writer.accepted_at)
                       )))
               OR EXISTS (SELECT 1 FROM kb_control.build_attempt writer WHERE writer.space_ref=own.space_ref
                          AND writer.state='running'))
    ))
    AND ((p_task).task_type<>'kb-deletion-once' OR (p_task).payload->>'target_kind'<>'postgres_relation'
         OR NOT EXISTS (SELECT 1 FROM kb_control.deletion_obligation AS own
                         JOIN kb_control.deletion_obligation AS prior
                           ON prior.space_ref=own.space_ref AND prior.trigger_object_kind=own.trigger_object_kind
                          AND prior.trigger_object_ref=own.trigger_object_ref
                         WHERE own.outbox_ref=(p_task).outbox_ref AND prior.outbox_ref<>(p_task).outbox_ref
                           AND prior.target_kind NOT IN ('postgres_relation','postgres_wal','identifier_alias')
                           AND prior.state<>'succeeded'))
       AND ((p_task).task_type <> 'kb-deletion-once' OR (p_task).payload ->> 'target_kind' IN ('publication_cas','source_cas','grounded_answer','build_workspace','evidence_content','snapshot_staging','cache','writer_credential','task_workspace','canonical_content','postgres_relation','postgres_wal','identifier_alias'))
       AND (
           NOT p_backup_freeze_active
           OR (p_task).task_type IN (
               'kb-postgres-backup-once', 'kb-qdrant-snapshot-once', 'kb-backup-once'
           )
       )
       AND (
           (p_task).task_type <> 'kb-deletion-once'
           OR (p_task).payload ->> 'target_kind' NOT IN ('identifier_alias', 'postgres_wal')
           OR (
               pg_catalog.jsonb_typeof((p_task).payload -> 'server_dependency') = 'object'
               AND EXISTS (
                   SELECT 1
                     FROM kb_control.outbox AS source_task
                     WHERE source_task.outbox_ref =
                               ((p_task).payload #>> '{server_dependency,source_outbox_ref}')::uuid
                       AND source_task.state = 'succeeded'
                       AND source_task.payload #>> '{server_preparation,preparation_ref}'
                           = (p_task).payload #>> '{server_dependency,preparation_ref}'
                       AND (
                           (p_task).payload ->> 'target_kind' = 'identifier_alias'
                           OR source_task.payload #>> '{server_preparation,deletion_wal_file}'
                              = (p_task).payload #>> '{server_dependency,deletion_wal_file}'
                       )
                )
           )
       )
        AND (
            NOT ((p_task).task_type = 'kb-deletion-once' OR (
                (p_task).task_type = 'kb-qdrant-control-once'
                AND (p_task).payload ->> 'action_code' = 'collection_delete'))
            OR NOT EXISTS (
                SELECT 1
                  FROM kb_control.deletion_obligation AS build_obligation
                 WHERE build_obligation.outbox_ref = (p_task).outbox_ref
                   AND build_obligation.trigger_object_kind = 'build_attempt'
            )
            OR EXISTS (
                SELECT 1
                  FROM kb_control.deletion_obligation AS build_obligation
                  JOIN kb_control.build_attempt AS attempt
                    ON attempt.space_ref = build_obligation.space_ref
                   AND attempt.attempt_ref::text = build_obligation.trigger_object_ref
                  JOIN kb_control.outbox AS writer_revoke
                    ON writer_revoke.space_ref = build_obligation.space_ref
                   AND writer_revoke.operation_ref = build_obligation.created_operation_ref
                   AND writer_revoke.task_type = 'kb-qdrant-control-once'
                   AND writer_revoke.payload ->> 'action_code' = 'writer_credential_revoke'
                   AND writer_revoke.payload ->> 'attempt_ref'
                       = build_obligation.trigger_object_ref
                 WHERE build_obligation.outbox_ref = (p_task).outbox_ref
                   AND build_obligation.trigger_object_kind = 'build_attempt'
                   AND build_obligation.space_ref IS NOT DISTINCT FROM (p_task).space_ref
                   AND build_obligation.created_operation_ref = (p_task).operation_ref
                   AND (p_task).payload ->> 'target_kind' = build_obligation.target_kind
                   AND (p_task).payload ->> 'target_ref' = build_obligation.target_ref
                   AND writer_revoke.space_ref IS NOT DISTINCT FROM (p_task).space_ref
                   AND writer_revoke.operation_ref = (p_task).operation_ref
                   AND writer_revoke.payload ->> 'collection_ref'
                       = attempt.collection_ref
                   AND writer_revoke.payload ->> 'writer_credential_ref' = attempt.writer_credential_ref::text
                   AND writer_revoke.state = 'succeeded'
                   AND writer_revoke.external_result_digest IS NOT NULL
                   AND pg_catalog.jsonb_typeof(
                           writer_revoke.payload -> 'server_verified_result'
                       ) = 'object'
                   AND writer_revoke.payload #>> '{server_verified_result,attempt_ref}'
                       = build_obligation.trigger_object_ref
                   AND writer_revoke.payload #>> '{server_verified_result,collection_ref}'
                       = attempt.collection_ref
                   AND writer_revoke.payload #>> '{server_verified_result,action_code}'
                       = 'writer_credential_revoke'
                   AND writer_revoke.payload #>> '{server_verified_result,writer_credential_ref}'
                       = writer_revoke.payload ->> 'writer_credential_ref'
                   AND writer_revoke.payload #>> '{server_verified_result,target_ref}'
                       = writer_revoke.payload ->> 'writer_credential_ref'
                   AND writer_revoke.payload
                           #> '{server_verified_result,requested_postcondition_matches}'
                       = 'true'::jsonb
                   AND writer_revoke.payload
                           #> '{server_verified_result,writer_credential_negative_probe_verified}'
                       = 'true'::jsonb
            )
        ),false);
$$;
ALTER FUNCTION kb_control.outbox_dependencies_ready_v1(kb_control.outbox,boolean) OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.outbox_dependencies_ready_v1(kb_control.outbox,boolean) FROM PUBLIC;

CREATE FUNCTION kb_control.claim_outbox_task_v1(p_action_code text, p_task_type text, p_caller_uid bigint) RETURNS SETOF kb_control.outbox
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
    claimed_ref uuid;
    claimed_task kb_control.outbox%ROWTYPE;
    initial_candidate kb_control.outbox%ROWTYPE;
    backup_freeze_active boolean;
    observed_at timestamptz;
    prior_space_setting text;
    candidate_space record;
    due_source record;
    due_payload jsonb;
    generated_operation_ref uuid;
    generated_request_digest bytea;
    generated_obligation_ref uuid;
    generated_outbox_ref uuid;
    due_backup kb_control.backup_set%ROWTYPE;
    due_evaluation kb_control.outbox%ROWTYPE;
    evaluation_retention_due_at timestamptz;
    retention_target record;
    schedule_slot timestamptz;
    schedule_slot_text text;
    inspected_outbox_ref_text text;
    action_task kb_control.outbox%ROWTYPE;
    action_obligation kb_control.deletion_obligation%ROWTYPE;
    preparation jsonb;
    prepared_payload jsonb;
    generated_preparation_ref uuid;
    catalog_result record;
    dependent_count bigint;
    scope_kind text;
    scope_ref text;
    prepared_relation_oids oid[];
    prepared_relation_names text[];
    prepared_relation_paths text[];
    prepared_lsn pg_lsn;
    prepared_wal_file text;
    control_affected_rows bigint;
    control_relation_oid oid;
    writer_operation_ref uuid;
BEGIN
    IF p_action_code IS NULL
       OR p_action_code NOT IN (
           'claim_next', 'inspect_next', 'claim_inspected', 'inspect_reconcile_due', 'reconcile_next', 'scan_due'
       ) THEN
        RAISE EXCEPTION USING MESSAGE = 'outbox_claim_action_invalid';
    END IF;
    IF (p_action_code = 'scan_due' AND NOT (
           p_caller_uid = 10034
           OR (p_caller_uid = 0 AND p_task_type IN ('source.rights_expire.internal.v1','kb-deletion-once'))
       )) OR (p_action_code = 'scan_due' AND p_caller_uid IS NULL)
       OR (p_action_code <> 'scan_due' AND p_caller_uid IS NOT NULL) THEN
        RAISE EXCEPTION USING MESSAGE = 'outbox_claim_caller_identity_invalid';
    END IF;
    IF p_action_code IN ('inspect_next','claim_inspected')
       AND (p_task_type IS NULL OR p_task_type NOT IN ('kb-deletion-once','kb-qdrant-control-once')) THEN
        RAISE EXCEPTION USING MESSAGE='deletion_claim_task_type_invalid';
    END IF;
    IF p_action_code='claim_inspected' THEN
        inspected_outbox_ref_text:=pg_catalog.current_setting('kb_control.deletion_inspected_outbox_ref',true);
        IF inspected_outbox_ref_text IS NULL OR inspected_outbox_ref_text=''
           OR pg_catalog.current_setting('kb_control.deletion_inspected_task_type',true) IS DISTINCT FROM p_task_type THEN
            RAISE EXCEPTION USING MESSAGE='deletion_claim_inspection_missing';
        END IF;
    END IF;
    IF p_action_code = 'scan_due'
       AND p_task_type = 'kb-restic-restore-once'
       AND pg_catalog.current_setting('transaction_isolation') IS DISTINCT FROM 'serializable' THEN
        RAISE EXCEPTION USING MESSAGE = 'backup_verify_due_requires_serializable_transaction';
    END IF;
    IF p_task_type IS NOT NULL AND p_task_type NOT IN (
        'kb-access-change-publish-once', 'kb-backup-once', 'kb-backup-retention-once',
        'kb-deletion-once', 'kb-postgres-backup-once',
        'kb-postgres-restore-verify-once', 'kb-qdrant-control-once',
        'kb-qdrant-restore-verify-once', 'kb-qdrant-snapshot-once',
        'kb-recovery-verify-once', 'kb-release-evaluation-once',
        'kb-restic-restore-once', 'source.rights_expire.internal.v1'
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'outbox_claim_task_type_invalid';
    END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock_shared(1230263115, 1112944691);
    backup_freeze_active:=kb_control.backup_member_freeze_active_v1();

    IF p_action_code = 'scan_due' THEN
        observed_at := pg_catalog.clock_timestamp();
        IF p_task_type = 'source.rights_expire.internal.v1' THEN
            -- 扫描重放先返回仍绑定在 pending 修订上的原发布任务，不能为同一到期
            -- 事实生成第二个 operation，也不能因为 pending 阻断而把原任务伪装成未命中。
            SELECT task.* INTO claimed_task
              FROM kb_control.outbox AS task
              JOIN kb_control.space_registry AS registry
                ON registry.space_ref = task.space_ref
               AND registry.pending_access_operation_ref = task.operation_ref
               AND registry.pending_access_revision =
                   (task.payload ->> 'access_revision')::bigint
             WHERE task.task_type = 'kb-access-change-publish-once'
               AND task.payload ->> 'change_type' = 'source_rights_expired'
             ORDER BY task.created_at, task.outbox_ref
             FOR UPDATE OF task SKIP LOCKED
             LIMIT 1;
            IF FOUND THEN
                RETURN NEXT claimed_task;
                RETURN;
            END IF;
            prior_space_setting :=
                pg_catalog.current_setting('kb_control.space_ref', true);
            FOR candidate_space IN
                SELECT registry.space_ref, registry.access_revision
                  FROM kb_control.space_registry AS registry
                 WHERE registry.state = 'active'
                   AND registry.pending_access_revision IS NULL
                 ORDER BY registry.space_ref
            LOOP
                PERFORM pg_catalog.set_config(
                    'kb_control.space_ref', candidate_space.space_ref::text, true
                );
                SELECT (version_record.record ->> 'source_ref')::uuid AS source_ref,
                       version_record.record_ref::uuid AS source_version_ref,
                       (version_record.record ->> 'rights_expires_at')::timestamptz
                            AS rights_expires_at
                  INTO due_source
                  FROM kb_catalog.query_evidence_metadata_v1 AS version_record
                  JOIN kb_catalog.resolve_source_currentness_v1(candidate_space.space_ref, observed_at) AS accepted
                    ON accepted.source_version_ref::text = version_record.record_ref
                 WHERE version_record.space_ref = candidate_space.space_ref
                   AND version_record.record_kind = 'source_version'
                   AND version_record.record ->> 'access_state' IN ('readable', 'recycled')
                   AND (version_record.record ->> 'rights_expires_at')::timestamptz
                        <= observed_at
                   AND NOT EXISTS (
                       -- 本地提交可以没有发布队列；删除义务才是已经处理该版本的持久事实。
                       -- 不按义务状态过滤：失败重试和物理删除完成都必须沿用原操作与期限。
                       SELECT 1
                         FROM kb_control.deletion_obligation AS existing_expiry
                        WHERE existing_expiry.space_ref = candidate_space.space_ref
                          AND existing_expiry.trigger_object_kind = 'source_version'
                          AND existing_expiry.trigger_object_ref = version_record.record_ref
                          AND existing_expiry.target_kind = 'postgres_relation'
                   )
                  ORDER BY (version_record.record ->> 'rights_expires_at')::timestamptz,
                          (version_record.record ->> 'source_ref')::uuid,
                          version_record.record_ref::uuid
                 LIMIT 1;
                IF FOUND THEN
                    PERFORM 1
                      FROM kb_catalog.apply_source_access_state(
                          candidate_space.space_ref,
                          due_source.source_ref,
                          'inspect_rights_expired|' || due_source.source_version_ref::text
                              || '|' || due_source.rights_expires_at::text
                      );
                    due_payload := pg_catalog.jsonb_build_object(
                        'source_ref', due_source.source_ref,
                        'source_version_ref', due_source.source_version_ref,
                        'rights_expires_at', due_source.rights_expires_at,
                        'database_observed_at', observed_at
                    );
                    generated_operation_ref := pg_catalog.uuidv7();
                    generated_request_digest := pg_catalog.sha256(
                        pg_catalog.convert_to(
                            pg_catalog.jsonb_build_object(
                                'schema_version', 1,
                                'operation_ref', generated_operation_ref,
                                'command_type', 'source.rights_expire.internal.v1',
                                'space_ref', candidate_space.space_ref,
                                'expected_access_revision', candidate_space.access_revision,
                                'payload', due_payload
                            )::text,
                            'UTF8'
                        )
                    );
                    PERFORM 1
                      FROM kb_control.apply_administrative_command_v1(
                          'apply_command', generated_operation_ref,
                          candidate_space.space_ref,
                          'source.rights_expire.internal.v1', generated_request_digest,
                          10034, candidate_space.access_revision, due_payload,
                          NULL, NULL, NULL, NULL
                      );
                    SELECT task.* INTO claimed_task
                      FROM kb_control.outbox AS task
                     WHERE task.operation_ref = generated_operation_ref
                     ORDER BY (task.task_type = 'kb-access-change-publish-once') DESC, task.outbox_ref
                     LIMIT 1;
                    PERFORM pg_catalog.set_config(
                        'kb_control.space_ref', COALESCE(prior_space_setting, ''), true
                    );
                    RETURN NEXT claimed_task;
                    RETURN;
                END IF;
                -- 权利到期先处理；剩余资料沿用同一维护入口检查回收截止。
                SELECT source.record_ref::uuid AS source_ref INTO due_source
                  FROM kb_catalog.query_evidence_metadata_v1 AS source
                 WHERE source.space_ref = candidate_space.space_ref AND source.record_kind = 'source'
                   AND source.record ->> 'access_state' = 'recycled'
                   AND (source.record ->> 'purge_after')::timestamptz <= observed_at
                 ORDER BY (source.record ->> 'purge_after')::timestamptz, source.record_ref
                 LIMIT 1;
                IF FOUND THEN
                    due_payload := pg_catalog.jsonb_build_object('source_ref', due_source.source_ref);
                    generated_operation_ref := pg_catalog.uuidv7();
                    generated_request_digest := pg_catalog.sha256(kb_catalog.canonical_json_v1(
                        pg_catalog.jsonb_build_object('schema_version', 1, 'operation_ref', generated_operation_ref,
                            'command_type', 'source.revoke.v1', 'space_ref', candidate_space.space_ref,
                            'expected_access_revision', candidate_space.access_revision::text, 'payload', due_payload)
                    ));
                    PERFORM 1 FROM kb_control.apply_administrative_command_v1(
                        'apply_command', generated_operation_ref, candidate_space.space_ref,
                        'source.revoke.v1', generated_request_digest, 10034, candidate_space.access_revision,
                        due_payload, NULL, NULL, NULL, NULL
                    );
                    SELECT task.* INTO claimed_task FROM kb_control.outbox AS task
                     WHERE task.operation_ref = generated_operation_ref
                     ORDER BY (task.task_type = 'kb-access-change-publish-once') DESC, task.outbox_ref
                     LIMIT 1;
                    PERFORM pg_catalog.set_config('kb_control.space_ref', COALESCE(prior_space_setting, ''), true);
                    RETURN NEXT claimed_task;
                    RETURN;
                END IF;
            END LOOP;
            PERFORM pg_catalog.set_config(
                'kb_control.space_ref', COALESCE(prior_space_setting, ''), true
            );
            RETURN;
        ELSIF p_task_type = 'kb-restic-restore-once' THEN
            -- 调度器只提供“本周到期”事实，待备份对象、slot 与首阶段任务
            -- 都在同一 SERIALIZABLE 数据库事务中由服务端生成。
            schedule_slot := (
                CASE
                    WHEN (
                        pg_catalog.date_trunc(
                            'week', pg_catalog.transaction_timestamp() AT TIME ZONE 'UTC'
                        ) + interval '6 days 2 hours'
                    ) AT TIME ZONE 'UTC' <= pg_catalog.transaction_timestamp()
                    THEN pg_catalog.date_trunc(
                             'week', pg_catalog.transaction_timestamp() AT TIME ZONE 'UTC'
                         ) + interval '6 days 2 hours'
                    ELSE pg_catalog.date_trunc(
                             'week', pg_catalog.transaction_timestamp() AT TIME ZONE 'UTC'
                         ) - interval '1 day' + interval '2 hours'
                END
            ) AT TIME ZONE 'UTC';
            schedule_slot_text := pg_catalog.to_char(
                schedule_slot AT TIME ZONE 'UTC',
                'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'
            );

            SELECT backup.* INTO due_backup
              FROM kb_control.backup_set AS backup
              JOIN kb_control.operation AS created_operation
                ON created_operation.operation_ref = backup.created_operation_ref
             WHERE backup.state IN ('complete', 'verified')
               AND created_operation.state = 'succeeded'
               AND created_operation.completed_at IS NOT NULL
               AND created_operation.completed_at <= schedule_slot
               AND backup.repository_snapshot_ref IS NOT NULL
               AND backup.postgres_backup_ref IS NOT NULL
               AND backup.source_inventory_repository_ref IS NOT NULL
               AND backup.artifact_inventory_repository_ref IS NOT NULL
               AND pg_catalog.jsonb_typeof(
                       pg_catalog.convert_from(
                           backup.artifact_inventory_canonical_bytes, 'UTF8'
                       )::jsonb -> 'recovery_key_refs'
                   ) = 'array'
               AND pg_catalog.jsonb_array_length(
                       pg_catalog.convert_from(
                           backup.artifact_inventory_canonical_bytes, 'UTF8'
                       )::jsonb -> 'recovery_key_refs'
                   ) > 0
               AND NOT EXISTS (
                   SELECT 1
                     FROM kb_control.outbox AS retention
                    WHERE retention.task_type = 'kb-backup-retention-once'
                      AND retention.state = 'succeeded'
                      AND retention.payload ->> 'backup_set_ref' = backup.backup_set_ref::text
               )
               AND NOT EXISTS (
                   SELECT 1
                     FROM kb_control.outbox AS verification
                    WHERE verification.task_type IN (
                              'kb-restic-restore-once',
                              'kb-postgres-restore-verify-once',
                              'kb-qdrant-restore-verify-once',
                              'kb-recovery-verify-once'
                          )
                      AND verification.state IN ('running', 'result_unknown')
                      AND verification.payload ->> 'backup_set_ref' = backup.backup_set_ref::text
               )
             ORDER BY created_operation.completed_at DESC NULLS LAST,
                      backup.backup_set_ref DESC
             FOR UPDATE OF backup SKIP LOCKED
             LIMIT 1;
            IF NOT FOUND THEN
                RETURN;
            END IF;
            IF EXISTS (
                SELECT 1
                  FROM kb_control.outbox AS existing_schedule
                 WHERE existing_schedule.task_type = 'kb-restic-restore-once'
                   AND existing_schedule.payload #>> '{server_context,trigger_code}' =
                       'weekly_latest_complete_backup_verification'
                   AND existing_schedule.payload #>> '{server_context,schedule_slot_utc}' =
                       schedule_slot_text
                   AND existing_schedule.payload #>> '{server_context,backup_set_ref}' =
                       due_backup.backup_set_ref::text
            ) THEN
                RETURN;
            END IF;

            generated_operation_ref := pg_catalog.uuidv7();
            generated_request_digest := pg_catalog.sha256(
                pg_catalog.convert_to(
                    pg_catalog.jsonb_build_object(
                        'trigger_code', 'weekly_latest_complete_backup_verification',
                        'schedule_slot_utc', schedule_slot_text,
                        'backup_set_ref', due_backup.backup_set_ref
                    )::text,
                    'UTF8'
                )
            );
            PERFORM 1
              FROM kb_control.apply_administrative_command_v1(
                  'apply_command', generated_operation_ref, NULL, 'backup.verify.v1',
                  generated_request_digest, 10034, NULL,
                  pg_catalog.jsonb_build_object(
                      'backup_set_ref', due_backup.backup_set_ref
                  ),
                  NULL, NULL, NULL, NULL
              );
            UPDATE kb_control.outbox AS first_stage
               SET payload = pg_catalog.jsonb_set(
                   first_stage.payload,
                   '{server_context}',
                   (first_stage.payload -> 'server_context')
                       || pg_catalog.jsonb_build_object(
                           'trigger_code',
                               'weekly_latest_complete_backup_verification',
                           'schedule_slot_utc', schedule_slot_text,
                           'backup_set_ref', due_backup.backup_set_ref
                       ),
                   true
               )
             WHERE first_stage.operation_ref = generated_operation_ref
               AND first_stage.task_type = 'kb-restic-restore-once'
            RETURNING first_stage.* INTO claimed_task;
            IF NOT FOUND THEN
                RAISE EXCEPTION USING MESSAGE = 'backup_verify_due_first_stage_missing';
            END IF;
            RETURN NEXT claimed_task;
            RETURN;
        ELSIF p_task_type = 'kb-backup-retention-once' THEN
            SELECT retention.* INTO claimed_task
              FROM kb_control.outbox AS retention
             WHERE retention.task_type = 'kb-backup-retention-once'
               AND retention.state IN ('pending', 'running', 'failed', 'result_unknown')
             ORDER BY retention.created_at, retention.outbox_ref
             FOR UPDATE SKIP LOCKED
             LIMIT 1;
            IF FOUND THEN
                RETURN NEXT claimed_task;
                RETURN;
            END IF;
            SELECT backup.* INTO due_backup
              FROM kb_control.backup_set AS backup
             WHERE backup.state IN ('complete', 'verified')
               AND backup.repository_snapshot_ref IS NOT NULL
               AND backup.created_at <= observed_at - interval '30 days'
               AND NOT EXISTS (
                   SELECT 1 FROM kb_control.outbox AS retention
                    WHERE retention.operation_ref = backup.created_operation_ref
                      AND retention.task_type = 'kb-backup-retention-once'
               )
             ORDER BY backup.created_at, backup.backup_set_ref
             FOR UPDATE SKIP LOCKED
             LIMIT 1;
            IF NOT FOUND THEN
                RETURN;
            END IF;
            INSERT INTO kb_control.outbox (
                outbox_ref, operation_ref, task_type, payload, state
            ) VALUES (
                pg_catalog.uuidv7(), due_backup.created_operation_ref,
                'kb-backup-retention-once',
                pg_catalog.jsonb_build_object(
                    'backup_set_ref', due_backup.backup_set_ref,
                    'repository_snapshot_ref', due_backup.repository_snapshot_ref,
                    'retention_stage', 'inventory_before_forget'
                ), 'pending'
            ) RETURNING * INTO claimed_task;
            RETURN NEXT claimed_task;
            RETURN;
        ELSIF p_task_type = 'kb-release-evaluation-once' THEN
            SELECT evaluation.* INTO due_evaluation
              FROM kb_control.evaluation_run AS run
              JOIN kb_control.outbox AS evaluation ON evaluation.outbox_ref=run.run_ref
             WHERE run.execution_finished_at <= observed_at - interval '720 hours'
               AND kb_control.evaluation_run_retention_due_v1(run.space_ref,run.run_ref)<=observed_at
               AND EXISTS(SELECT 1 FROM kb_control.evaluation_run_axis AS item
                    WHERE (item.space_ref,item.run_ref)=(run.space_ref,run.run_ref) AND item.retired_at IS NULL)
               AND NOT EXISTS (
                   SELECT 1
                     FROM kb_control.deletion_obligation AS obligation
                    WHERE obligation.space_ref = evaluation.space_ref
                      AND obligation.trigger_object_kind = 'evaluation_run'
                      AND obligation.trigger_object_ref = evaluation.outbox_ref::text
               )
             ORDER BY run.execution_finished_at, evaluation.outbox_ref
             FOR UPDATE OF evaluation SKIP LOCKED
             LIMIT 1;
            IF NOT FOUND THEN
                RETURN;
            END IF;
            evaluation_retention_due_at:=kb_control.evaluation_run_retention_due_v1(
                due_evaluation.space_ref,due_evaluation.outbox_ref);
            FOR retention_target IN
                SELECT target.target_kind, target.target_ref
                  FROM (VALUES
                      (
                          'postgres_relation'::text,
                          'postgres_relation|evaluation_run|'
                              || due_evaluation.outbox_ref::text
                      ),
                      (
                          'postgres_wal'::text,
                          'postgres_wal|evaluation_run|'
                              || due_evaluation.outbox_ref::text
                      )
                  ) AS target(target_kind, target_ref)
            LOOP
                IF retention_target.target_ref IS NULL
                   OR pg_catalog.octet_length(retention_target.target_ref) NOT BETWEEN 1 AND 2048
                   OR retention_target.target_ref ~ '[[:cntrl:]]' THEN
                    RAISE EXCEPTION USING MESSAGE =
                        'evaluation_run_target_identity_invalid';
                END IF;
                generated_obligation_ref := pg_catalog.uuidv7();
                generated_outbox_ref := pg_catalog.uuidv7();
                INSERT INTO kb_control.outbox (
                    outbox_ref, space_ref, operation_ref, task_type, payload, state
                ) VALUES (
                    generated_outbox_ref, due_evaluation.space_ref,
                    due_evaluation.operation_ref, 'kb-deletion-once',
                    pg_catalog.jsonb_build_object(
                        'obligation_ref', generated_obligation_ref,
                        'space_ref', due_evaluation.space_ref,
                        'target_kind', retention_target.target_kind,
                        'target_ref', retention_target.target_ref,
                        'due_at', evaluation_retention_due_at
                    ), 'pending'
                ) RETURNING * INTO claimed_task;
                INSERT INTO kb_control.deletion_obligation (
                    obligation_ref, space_ref, trigger_object_kind, trigger_object_ref,
                    target_kind, target_ref, due_at, outbox_ref, state,
                    created_operation_ref
                ) VALUES (
                    generated_obligation_ref, due_evaluation.space_ref,
                    'evaluation_run', due_evaluation.outbox_ref::text,
                    retention_target.target_kind, retention_target.target_ref,
                    evaluation_retention_due_at,
                    generated_outbox_ref, 'pending', due_evaluation.operation_ref
                );
            END LOOP;
            RETURN NEXT claimed_task;
            RETURN;
        ELSIF p_task_type = 'kb-deletion-once' THEN
            SELECT task.* INTO claimed_task
              FROM kb_control.outbox AS task
              JOIN kb_control.deletion_obligation AS obligation
                ON obligation.outbox_ref = task.outbox_ref
             WHERE task.task_type = 'kb-deletion-once'
               AND task.state IN ('pending', 'failed', 'result_unknown')
               AND obligation.state <> 'succeeded'
               AND obligation.due_at <= observed_at
             ORDER BY obligation.due_at, task.outbox_ref
             FOR UPDATE OF task SKIP LOCKED
            LIMIT 1;
            IF FOUND THEN
                -- 到期判断已使用义务的数据库期限；扫描不得覆盖已领取任务的执行上下文。
                RETURN NEXT claimed_task;
            END IF;
            RETURN;
        ELSE
            RAISE EXCEPTION USING MESSAGE = 'scan_due_task_type_invalid';
        END IF;
    END IF;

    IF p_action_code IN ('inspect_reconcile_due', 'reconcile_next')
       AND (
           p_task_type IS NULL
           OR p_task_type NOT IN (
               'kb-access-change-publish-once', 'kb-backup-once',
               'kb-backup-retention-once', 'kb-deletion-once',
               'kb-postgres-backup-once', 'kb-postgres-restore-verify-once',
               'kb-qdrant-control-once', 'kb-qdrant-restore-verify-once',
               'kb-qdrant-snapshot-once', 'kb-recovery-verify-once',
               'kb-release-evaluation-once', 'kb-restic-restore-once'
           )
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'outbox_reconcile_task_type_required';
    END IF;
    IF p_action_code = 'inspect_reconcile_due' THEN
        inspected_outbox_ref_text := pg_catalog.current_setting(
            'kb_control.reconcile_inspected_outbox_ref', true
        );
        IF inspected_outbox_ref_text IS NOT NULL
           AND inspected_outbox_ref_text <> '' THEN
            RAISE EXCEPTION USING MESSAGE = 'outbox_reconcile_candidate_already_inspected';
        END IF;
        SELECT task.* INTO initial_candidate
          FROM kb_control.outbox AS task
         WHERE task.task_type = p_task_type
       AND kb_control.outbox_dependencies_ready_v1(task,backup_freeze_active)
           AND task.state IN ('running', 'result_unknown')
           AND task.payload #>> '{reconciliation,claimed_at}' IS NOT NULL
           -- 只锁定原尝试供宿主观察。宿主核验退出或原截止后才能领取对账；
           -- SQL 不先等待完整预算，以免已退出但登记中断的任务阻塞同类后续任务。
         ORDER BY task.created_at, task.outbox_ref
                  LIMIT 1;

        IF initial_candidate.outbox_ref IS NULL THEN RETURN; END IF;
        -- 仅物理删除领取参与空间排他；评测观察必须允许独立宿主结束原运行。
        IF initial_candidate.space_ref IS NOT NULL
           AND (initial_candidate.task_type='kb-deletion-once' OR initial_candidate.payload ? 'obligation_ref'
            OR p_action_code IN ('inspect_next','claim_inspected')) THEN
            PERFORM 1 FROM kb_control.space_registry WHERE space_ref=initial_candidate.space_ref FOR UPDATE;
            IF NOT FOUND THEN RETURN; END IF;
        END IF;
        SELECT task.* INTO claimed_task
          FROM kb_control.outbox AS task
         WHERE task.task_type = p_task_type
       AND kb_control.outbox_dependencies_ready_v1(task,backup_freeze_active)
           AND task.state IN ('running', 'result_unknown')
           AND task.payload #>> '{reconciliation,claimed_at}' IS NOT NULL
           -- 只锁定原尝试供宿主观察。宿主核验退出或原截止后才能领取对账；
           -- SQL 不先等待完整预算，以免已退出但登记中断的任务阻塞同类后续任务。
         AND task.outbox_ref=initial_candidate.outbox_ref
         ORDER BY task.created_at, task.outbox_ref
         FOR UPDATE SKIP LOCKED
         LIMIT 1;
        IF NOT FOUND THEN
            RETURN;
        END IF;
        IF (claimed_task.space_ref,claimed_task.operation_ref,claimed_task.task_type)
           IS DISTINCT FROM (initial_candidate.space_ref,initial_candidate.operation_ref,initial_candidate.task_type) THEN RETURN; END IF;
        PERFORM pg_catalog.set_config(
            'kb_control.reconcile_inspected_outbox_ref', claimed_task.outbox_ref::text, true
        );
        PERFORM pg_catalog.set_config(
            'kb_control.reconcile_inspected_task_type', claimed_task.task_type, true
        );
        RETURN NEXT claimed_task;
        RETURN;
    END IF;

    IF p_action_code = 'reconcile_next' THEN
        inspected_outbox_ref_text := pg_catalog.current_setting(
            'kb_control.reconcile_inspected_outbox_ref', true
        );
        IF inspected_outbox_ref_text IS NULL
           OR inspected_outbox_ref_text = ''
           OR pg_catalog.current_setting(
                  'kb_control.reconcile_inspected_task_type', true
              ) IS DISTINCT FROM p_task_type THEN
            RAISE EXCEPTION USING MESSAGE = 'outbox_reconcile_inspection_missing';
        END IF;
    END IF;

    -- 每份资料一次只领一项。按原操作最近一次完成时间轮转，无执行记录时从入队时间起算。
    WITH deletion_turns AS MATERIALIZED (
        SELECT prior.operation_ref,max(prior.completed_at) AS last_served FROM kb_control.outbox prior
        WHERE p_task_type='kb-deletion-once' AND p_action_code='inspect_next'
          AND prior.task_type=p_task_type AND prior.completed_at IS NOT NULL
          AND prior.operation_ref IN (SELECT waiting.operation_ref FROM kb_control.outbox waiting
             WHERE waiting.task_type=p_task_type AND (waiting.state='pending'
                   OR (waiting.state='failed' AND waiting.next_attempt_at<=statement_timestamp())))
        GROUP BY prior.operation_ref
    )
    SELECT task.*
      INTO initial_candidate
      FROM kb_control.outbox AS task
      LEFT JOIN deletion_turns turn ON turn.operation_ref=task.operation_ref
     WHERE (
           (
               p_action_code IN ('claim_next','inspect_next','claim_inspected')
               AND (p_action_code<>'claim_inspected' OR (
                   task.outbox_ref=inspected_outbox_ref_text::uuid
                   AND task.xmax=pg_catalog.pg_current_xact_id_if_assigned()::xid
               ))
               AND (
                   task.state = 'pending'
                   OR (
                       task.state = 'failed'
                       AND task.next_attempt_at IS NOT NULL
                       AND task.next_attempt_at <= pg_catalog.clock_timestamp()
                   )
               )
           )
           OR (
               p_action_code = 'reconcile_next'
               AND task.outbox_ref = inspected_outbox_ref_text::uuid
               -- inspect 的 FOR UPDATE 已把本事务 xid 写入系统列 xmax；仅伪造
               -- transaction-local GUC 而未实际锁定该行时不能领取。
               AND task.xmax = pg_catalog.pg_current_xact_id_if_assigned()::xid
               AND task.state IN ('running', 'result_unknown')
               AND task.payload #>> '{reconciliation,claimed_at}' IS NOT NULL
           )
       )
       AND (p_task_type IS NULL OR task.task_type = p_task_type)
       AND kb_control.outbox_dependencies_ready_v1(task,backup_freeze_active)
     ORDER BY COALESCE(turn.last_served,task.created_at),task.created_at,task.outbox_ref
          LIMIT 1;

    IF initial_candidate.outbox_ref IS NULL THEN RETURN; END IF;
    IF initial_candidate.space_ref IS NOT NULL
       AND (initial_candidate.task_type='kb-deletion-once' OR initial_candidate.payload ? 'obligation_ref'
            OR p_action_code IN ('inspect_next','claim_inspected')) THEN
        PERFORM 1 FROM kb_control.space_registry WHERE space_ref=initial_candidate.space_ref FOR UPDATE;
        IF NOT FOUND THEN RETURN; END IF;
    END IF;
    SELECT task.outbox_ref
      INTO claimed_ref
      FROM kb_control.outbox AS task
     WHERE (
           (
               p_action_code IN ('claim_next','inspect_next','claim_inspected')
               AND (p_action_code<>'claim_inspected' OR (
                   task.outbox_ref=inspected_outbox_ref_text::uuid
                   AND task.xmax=pg_catalog.pg_current_xact_id_if_assigned()::xid
               ))
               AND (
                   task.state = 'pending'
                   OR (
                       task.state = 'failed'
                       AND task.next_attempt_at IS NOT NULL
                       AND task.next_attempt_at <= pg_catalog.clock_timestamp()
                   )
               )
           )
           OR (
               p_action_code = 'reconcile_next'
               AND task.outbox_ref = inspected_outbox_ref_text::uuid
               -- inspect 的 FOR UPDATE 已把本事务 xid 写入系统列 xmax；仅伪造
               -- transaction-local GUC 而未实际锁定该行时不能领取。
               AND task.xmax = pg_catalog.pg_current_xact_id_if_assigned()::xid
               AND task.state IN ('running', 'result_unknown')
               AND task.payload #>> '{reconciliation,claimed_at}' IS NOT NULL
           )
       )
       AND (p_task_type IS NULL OR task.task_type = p_task_type)
       AND kb_control.outbox_dependencies_ready_v1(task,backup_freeze_active)
     AND task.outbox_ref=initial_candidate.outbox_ref
     ORDER BY task.created_at, task.outbox_ref
     FOR UPDATE SKIP LOCKED
     LIMIT 1;
    IF claimed_ref IS NULL THEN
        RETURN;
    END IF;
    SELECT task.* INTO claimed_task FROM kb_control.outbox AS task WHERE task.outbox_ref=claimed_ref;
    IF (claimed_task.space_ref,claimed_task.operation_ref,claimed_task.task_type)
       IS DISTINCT FROM (initial_candidate.space_ref,initial_candidate.operation_ref,initial_candidate.task_type) THEN RETURN; END IF;
    IF p_action_code IN ('inspect_next','claim_next','claim_inspected')
       AND claimed_task.task_type='kb-qdrant-control-once'
       AND claimed_task.payload->>'action_code'='writer_credential_revoke' THEN
        -- 领取前观察与正式领取共享原构建身份；观察只补充返回值，不改变未领取行。
        SELECT attempt.created_operation_ref INTO STRICT writer_operation_ref
          FROM kb_control.build_attempt AS attempt
         WHERE attempt.space_ref=claimed_task.space_ref
           AND attempt.attempt_ref::text=claimed_task.payload->>'attempt_ref'
           AND attempt.collection_ref=claimed_task.payload->>'collection_ref'
           AND attempt.writer_credential_ref::text=claimed_task.payload->>'writer_credential_ref'
           AND attempt.state='revoking';
        claimed_task.payload:=pg_catalog.jsonb_set(claimed_task.payload,'{writer_operation_ref}',
                                                  pg_catalog.to_jsonb(writer_operation_ref::text),true);
    END IF;
    IF p_action_code IN ('inspect_next','claim_inspected') THEN
        IF claimed_task.space_ref IS NOT NULL THEN
            PERFORM 1 FROM kb_control.space_registry WHERE space_ref=claimed_task.space_ref FOR UPDATE;
            IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='deletion_claim_space_missing'; END IF;
        END IF;
        IF p_action_code='inspect_next' THEN
            IF COALESCE(pg_catalog.current_setting('kb_control.deletion_inspected_outbox_ref',true),'')<>'' THEN
                RAISE EXCEPTION USING MESSAGE='deletion_claim_already_inspected';
            END IF;
            PERFORM pg_catalog.set_config('kb_control.deletion_inspected_outbox_ref',claimed_ref::text,true);
            PERFORM pg_catalog.set_config('kb_control.deletion_inspected_task_type',claimed_task.task_type,true);
            SELECT own.* INTO action_obligation FROM kb_control.deletion_obligation AS own
             WHERE own.outbox_ref=claimed_ref AND own.state IN ('pending','failed')
               AND own.created_operation_ref=claimed_task.operation_ref
               AND own.space_ref IS NOT DISTINCT FROM claimed_task.space_ref;
            IF FOUND THEN
                IF action_obligation.obligation_ref::text IS DISTINCT FROM claimed_task.payload->>'obligation_ref'
                   OR action_obligation.target_kind IS DISTINCT FROM claimed_task.payload->>'target_kind'
                   OR action_obligation.target_ref IS DISTINCT FROM claimed_task.payload->>'target_ref' THEN
                    RAISE EXCEPTION USING MESSAGE='deletion_claim_obligation_mismatch';
                END IF;
                -- 该对象只随锁定候选返回，不写入业务 payload；第二次领取仍使用同一行锁。
                claimed_task.payload:=claimed_task.payload||pg_catalog.jsonb_build_object('server_claim_context',
                    pg_catalog.jsonb_build_object('schema_version',1,'space_ref',action_obligation.space_ref,
                        'obligation_ref',action_obligation.obligation_ref,'operation_ref',action_obligation.created_operation_ref,
                        'trigger_object_kind',action_obligation.trigger_object_kind,'trigger_object_ref',action_obligation.trigger_object_ref,
                        'target_kind',action_obligation.target_kind,'target_ref',action_obligation.target_ref));
            ELSIF claimed_task.task_type='kb-deletion-once' OR claimed_task.payload ? 'obligation_ref' THEN
                RAISE EXCEPTION USING MESSAGE='deletion_claim_obligation_missing';
            END IF;
            RETURN NEXT claimed_task;
            RETURN;
        END IF;
        PERFORM pg_catalog.set_config('kb_control.deletion_inspected_outbox_ref','',true);
        PERFORM pg_catalog.set_config('kb_control.deletion_inspected_task_type','',true);
    ELSIF p_action_code='claim_next' AND EXISTS (
        SELECT 1 FROM kb_control.deletion_obligation AS own WHERE own.outbox_ref=claimed_ref
         AND own.trigger_object_kind IN ('space','source_version','source_lineage','knowledge_version','operation')
    ) THEN
        RAISE EXCEPTION USING MESSAGE='governed_deletion_host_preclaim_required';
    END IF;
    IF claimed_task.task_type='kb-deletion-once'
       AND claimed_task.payload->>'target_kind' IN ('build_workspace','snapshot_staging') THEN
        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(
            'build_workspace|'||claimed_task.space_ref::text||'|'||(claimed_task.payload->>'target_ref'),0));
        IF EXISTS (SELECT 1 FROM kb_control.outbox AS sibling
                    WHERE sibling.outbox_ref<>claimed_ref AND sibling.space_ref=claimed_task.space_ref
                      AND sibling.task_type='kb-deletion-once'
                      AND sibling.payload->>'target_kind' IN ('build_workspace','snapshot_staging')
                      AND sibling.payload->>'target_ref'=claimed_task.payload->>'target_ref'
                      AND sibling.state IN ('running','result_unknown')) THEN
            RETURN;
        END IF;
    END IF;
    -- 仅原已验证的应用部分失败可重试；先解除 operation 失败终态，再生成本次治理上下文。
    IF p_action_code IN ('claim_next','claim_inspected') THEN
        UPDATE kb_control.operation AS operation
           SET state='running',result_digest=NULL,failure_code=NULL,completed_at=NULL
          FROM kb_control.outbox AS prior JOIN kb_control.deletion_obligation AS own
            ON own.outbox_ref=prior.outbox_ref AND own.space_ref=prior.space_ref
           AND own.created_operation_ref=prior.operation_ref
           AND own.obligation_ref::text=prior.payload->>'obligation_ref'
           AND own.target_kind=prior.payload->>'target_kind' AND own.target_ref=prior.payload->>'target_ref'
         WHERE prior.outbox_ref=claimed_ref AND prior.task_type='kb-deletion-once' AND prior.state='failed'
           AND prior.payload->>'target_kind' IN ('cache','grounded_answer') AND own.state='failed'
           AND prior.next_attempt_at<=pg_catalog.clock_timestamp()
           AND prior.payload#>'{server_verified_result,terminated_incomplete}'='true'::jsonb
           AND prior.payload#>'{server_verified_result,reconcile_only}'='true'::jsonb
           AND prior.payload#>>'{server_verified_result,outbox_ref}'=prior.outbox_ref::text
           AND prior.payload#>>'{server_verified_result,obligation_ref}'=own.obligation_ref::text
           AND prior.external_result_digest=pg_catalog.sha256(
               kb_control.canonical_application_interruption_v1(prior.payload->'server_verified_result'))
           AND operation.operation_ref=prior.operation_ref AND operation.space_ref=prior.space_ref
           AND operation.state='failed_retryable' AND operation.failure_code='outbox_task_failed';
    END IF;
    UPDATE kb_control.outbox AS task
       SET state = 'running',
           attempt_count = task.attempt_count
               + CASE WHEN p_action_code IN ('claim_next','claim_inspected') THEN 1 ELSE 0 END,
           next_attempt_at = NULL,
           external_result_digest = NULL,
           completed_at = NULL,
           payload = pg_catalog.jsonb_set(
               CASE WHEN p_action_code IN ('claim_next','claim_inspected') AND task.task_type='kb-deletion-once'
                          AND task.payload->>'target_kind' IN ('cache','grounded_answer')
                          AND task.payload#>'{server_verified_result,terminated_incomplete}'='true'::jsonb
                    THEN task.payload-'server_verified_result' ELSE task.payload END,
               '{reconciliation}',
               CASE
                   WHEN p_action_code = 'reconcile_next' THEN
                       pg_catalog.jsonb_build_object(
                           'claimed_at', task.payload #> '{reconciliation,claimed_at}',
                           'reconcile_only', true
                       )
                   ELSE pg_catalog.jsonb_build_object(
                       'claimed_at', pg_catalog.clock_timestamp()
                   )
               END,
               true
           )
     WHERE task.outbox_ref = claimed_ref
    RETURNING task.* INTO claimed_task;
    IF p_action_code = 'reconcile_next' THEN
        PERFORM pg_catalog.set_config(
            'kb_control.reconcile_inspected_outbox_ref', '', true
        );
        PERFORM pg_catalog.set_config(
            'kb_control.reconcile_inspected_task_type', '', true
        );
    END IF;
    IF claimed_task.task_type='kb-deletion-once' OR (
        claimed_task.task_type='kb-qdrant-control-once'
        AND claimed_task.payload->>'action_code'='collection_delete'
        AND claimed_task.payload ? 'obligation_ref'
    ) THEN
        UPDATE kb_control.deletion_obligation AS obligation
           SET state = 'running', result_digest = NULL, completed_at = NULL
         WHERE obligation.outbox_ref = claimed_task.outbox_ref
            AND obligation.obligation_ref = (claimed_task.payload ->> 'obligation_ref')::uuid
            AND obligation.space_ref IS NOT DISTINCT FROM claimed_task.space_ref
            AND obligation.space_ref IS NOT DISTINCT FROM
                (claimed_task.payload ->> 'space_ref')::uuid
            AND obligation.created_operation_ref = claimed_task.operation_ref
            AND obligation.target_kind = claimed_task.payload ->> 'target_kind'
           AND obligation.target_ref = claimed_task.payload ->> 'target_ref'
           AND obligation.due_at = (claimed_task.payload ->> 'due_at')::timestamptz
           AND obligation.state IN ('pending', 'failed', 'running');
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'deletion_obligation_claim_binding_conflict';
        END IF;
        IF EXISTS (SELECT 1 FROM kb_control.deletion_obligation AS own
                    WHERE own.outbox_ref=claimed_task.outbox_ref
                      AND own.trigger_object_kind IN ('space','source_version','source_lineage','knowledge_version','operation')) THEN
            prepared_payload:=kb_control.governed_deletion_context_v1(claimed_task);
            UPDATE kb_control.outbox AS task
               SET payload=pg_catalog.jsonb_set(task.payload,'{server_governance_context}',prepared_payload,true)
             WHERE task.outbox_ref=claimed_task.outbox_ref RETURNING task.* INTO claimed_task;
        ELSIF claimed_task.payload->>'target_kind'='publication_cas' THEN
            prepared_payload:=kb_control.cas_publication_deletion_context_v1(claimed_task);
            UPDATE kb_control.outbox AS task SET payload=pg_catalog.jsonb_set(task.payload,'{server_cas_context}',prepared_payload,true)
             WHERE task.outbox_ref=claimed_task.outbox_ref RETURNING task.* INTO claimed_task;
        ELSIF claimed_task.payload->>'target_kind' IN ('build_workspace','evidence_content','snapshot_staging','cache','writer_credential','task_workspace','canonical_content','qdrant_collection') THEN
            prepared_payload:=kb_control.local_deletion_context_v1(claimed_task);
            UPDATE kb_control.outbox AS task
               SET payload=pg_catalog.jsonb_set(task.payload,'{server_context}',prepared_payload,true)
             WHERE task.outbox_ref=claimed_task.outbox_ref RETURNING task.* INTO claimed_task;
        END IF;
        IF p_action_code IN ('claim_next','claim_inspected')
           AND claimed_task.payload ->> 'target_kind' = 'postgres_relation' THEN
            -- PostgreSQL 关系删除的目录变更和不可变准备结果属于同一领取事务；
            -- 登录角色只能领取强类型任务，不能绕过此 owner 边界单独执行删除。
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
    -- 与评测保存和来源治理使用同一空间锁，不能在共享正文引用登记时并行清除它。
    PERFORM 1 FROM kb_control.space_registry WHERE space_ref=claimed_task.space_ref FOR UPDATE;
    SELECT task.*
      INTO action_task
      FROM kb_control.outbox AS task
      JOIN kb_control.deletion_obligation AS obligation
        ON obligation.outbox_ref = task.outbox_ref
     WHERE task.outbox_ref = claimed_task.outbox_ref
       AND task.task_type = 'kb-deletion-once'
       AND task.state = 'running'
       AND task.payload ->> 'target_kind' = 'postgres_relation'
       AND obligation.state = 'running'
       AND obligation.obligation_ref = (task.payload ->> 'obligation_ref')::uuid
       AND obligation.space_ref IS NOT DISTINCT FROM (task.payload ->> 'space_ref')::uuid
       AND obligation.target_kind = task.payload ->> 'target_kind'
       AND obligation.target_ref = task.payload ->> 'target_ref'
       AND obligation.due_at = (task.payload ->> 'due_at')::timestamptz
     FOR UPDATE OF task, obligation;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING MESSAGE = 'deletion_action_prepare_state_conflict';
    END IF;
    SELECT obligation.*
      INTO STRICT action_obligation
      FROM kb_control.deletion_obligation AS obligation
     WHERE obligation.outbox_ref = action_task.outbox_ref;
    scope_kind := action_obligation.trigger_object_kind;
    scope_ref := action_obligation.trigger_object_ref;
    IF action_obligation.target_ref IS DISTINCT FROM
           'postgres_relation|' || scope_kind || '|' || scope_ref
       OR scope_kind NOT IN (
           'space', 'source_version', 'source_lineage', 'knowledge_version',
           'build_attempt', 'evaluation_run'
       ) THEN
        RAISE EXCEPTION USING MESSAGE = 'deletion_action_static_registry_mismatch';
    END IF;

    preparation := action_task.payload -> 'server_preparation';
    IF preparation IS NULL THEN
        prepared_relation_oids := ARRAY[]::oid[];
        prepared_relation_names := ARRAY[]::text[];
        prepared_relation_paths := ARRAY[]::text[];
        IF scope_kind IN (
            'space', 'source_version', 'source_lineage', 'knowledge_version', 'build_attempt'
        ) THEN
            SELECT * INTO catalog_result
              FROM kb_catalog.process_catalog_deletion_v1(
                       'apply_verified_target', action_obligation.space_ref,
                       NULL::text, NULL::text,
                       action_task.outbox_ref, action_obligation.obligation_ref,
                       action_obligation.target_kind, action_obligation.target_ref
                   );
            prepared_relation_oids := catalog_result.deleted_relation_oids;
            prepared_relation_names := catalog_result.deleted_relation_names;
            prepared_relation_paths := catalog_result.old_relation_paths;
        END IF;

        IF scope_kind = 'evaluation_run' THEN
            IF kb_control.evaluation_run_retention_due_v1(action_obligation.space_ref,scope_ref::uuid)
                   IS DISTINCT FROM action_obligation.due_at
               OR action_obligation.due_at>pg_catalog.clock_timestamp()
            THEN RAISE EXCEPTION USING MESSAGE='evaluation_run_retention_conflict'; END IF;
            UPDATE kb_control.evaluation_run_axis SET retired_at=pg_catalog.clock_timestamp()
             WHERE (space_ref,run_ref)=(action_obligation.space_ref,scope_ref::uuid) AND retired_at IS NULL;
            UPDATE kb_control.outbox AS evaluation
               SET payload = evaluation.payload - 'server_verified_result'
             WHERE evaluation.outbox_ref = scope_ref::uuid
               AND evaluation.space_ref IS NOT DISTINCT FROM action_obligation.space_ref
               AND evaluation.operation_ref = action_obligation.created_operation_ref
               AND evaluation.task_type = 'kb-release-evaluation-once'
               AND evaluation.payload ? 'server_verified_result';
            GET DIAGNOSTICS control_affected_rows = ROW_COUNT;
        ELSIF scope_kind = 'knowledge_version' THEN
            UPDATE kb_control.evaluation_run_axis AS item SET retired_at=pg_catalog.clock_timestamp()
              FROM kb_control.outbox AS evaluation
             WHERE evaluation.outbox_ref=item.run_ref AND item.space_ref=action_obligation.space_ref
               AND evaluation.payload->>'knowledge_version_ref'=scope_ref AND item.retired_at IS NULL;
            UPDATE kb_control.outbox AS evaluation
               SET payload = evaluation.payload - 'server_verified_result'
             WHERE evaluation.space_ref = action_obligation.space_ref
               AND evaluation.task_type = 'kb-release-evaluation-once'
               AND evaluation.payload ->> 'knowledge_version_ref' = scope_ref
               AND evaluation.payload ? 'server_verified_result';
            GET DIAGNOSTICS control_affected_rows = ROW_COUNT;
        ELSE
            control_affected_rows := 0;
        END IF;
        IF control_affected_rows > 0 THEN
            control_relation_oid := pg_catalog.to_regclass('kb_control.outbox')::oid;
            IF NOT control_relation_oid = ANY(prepared_relation_oids) THEN
                prepared_relation_oids := pg_catalog.array_append(
                    prepared_relation_oids, control_relation_oid
                );
                prepared_relation_names := pg_catalog.array_append(
                    prepared_relation_names, 'kb_control.outbox'
                );
                prepared_relation_paths := pg_catalog.array_append(
                    prepared_relation_paths,
                    pg_catalog.pg_relation_filepath(control_relation_oid)
                );
            END IF;
        END IF;

        IF scope_kind IN ('evaluation_run','knowledge_version') THEN
            DELETE FROM kb_control.evaluation_content AS content
             WHERE content.space_ref=action_obligation.space_ref
               AND EXISTS(SELECT 1 FROM kb_control.evaluation_run_axis AS item
                   JOIN kb_control.outbox AS evaluation ON evaluation.outbox_ref=item.run_ref
                    WHERE item.space_ref=content.space_ref AND item.content_digest=content.content_digest
                      AND item.retired_at IS NOT NULL AND (
                          (scope_kind='evaluation_run' AND item.run_ref=scope_ref::uuid)
                          OR (scope_kind='knowledge_version' AND evaluation.payload->>'knowledge_version_ref'=scope_ref)))
               AND NOT kb_control.evaluation_content_retained_v1(content.space_ref,content.content_digest);
        END IF;
        IF EXISTS (
            SELECT 1 FROM kb_control.evaluation_definition_object AS item
             WHERE item.space_ref=action_obligation.space_ref AND item.retired_at IS NOT NULL
               AND (scope_kind='space' OR (scope_kind='source_version' AND scope_ref::uuid=ANY(item.source_version_refs))
                    OR (scope_kind='source_lineage' AND scope_ref::uuid=ANY(item.source_refs)))
            UNION ALL
            SELECT 1 FROM kb_control.evaluation_run_axis AS item
             WHERE item.space_ref=action_obligation.space_ref AND item.retired_at IS NOT NULL
               AND (scope_kind='space' OR (scope_kind='source_version' AND scope_ref::uuid=ANY(item.source_version_refs))
                    OR (scope_kind='source_lineage' AND scope_ref::uuid=ANY(item.source_refs)))
            UNION ALL
            SELECT 1 FROM kb_control.evaluation_run_axis AS item
              JOIN kb_control.outbox AS evaluation ON evaluation.outbox_ref=item.run_ref
             WHERE item.space_ref=action_obligation.space_ref AND item.retired_at IS NOT NULL
               AND ((scope_kind='evaluation_run' AND item.run_ref=scope_ref::uuid)
                 OR (scope_kind='knowledge_version' AND evaluation.payload->>'knowledge_version_ref'=scope_ref))
        ) THEN
            control_relation_oid := pg_catalog.to_regclass('kb_control.evaluation_content')::oid;
            prepared_relation_oids := pg_catalog.array_append(prepared_relation_oids,control_relation_oid);
            prepared_relation_names := pg_catalog.array_append(prepared_relation_names,'kb_control.evaluation_content');
            prepared_relation_paths := pg_catalog.array_append(prepared_relation_paths,
                pg_catalog.pg_relation_filepath(control_relation_oid));
        END IF;

        prepared_relation_paths:=prepared_relation_paths || ARRAY(
            SELECT name FROM pg_catalog.unnest(kb_control.postgres_deletion_files_v1(prepared_relation_oids)) AS paths(name)
             WHERE NOT name=ANY(prepared_relation_paths) ORDER BY name COLLATE "C");
        prepared_lsn := pg_catalog.pg_current_wal_insert_lsn();
        prepared_wal_file := pg_catalog.pg_walfile_name(prepared_lsn);
        IF prepared_lsn IS NULL
           OR prepared_wal_file IS NULL
           OR pg_catalog.cardinality(prepared_relation_oids) < 1
           OR pg_catalog.cardinality(prepared_relation_oids)
              <> pg_catalog.cardinality(prepared_relation_names)
           OR pg_catalog.cardinality(prepared_relation_oids)
              > pg_catalog.cardinality(prepared_relation_paths) THEN
            RAISE EXCEPTION USING MESSAGE = 'deletion_catalog_preparation_invalid';
        END IF;
        generated_preparation_ref := pg_catalog.uuidv7();
        preparation := pg_catalog.jsonb_build_object(
            'preparation_ref', generated_preparation_ref,
            'deleted_relation_oids', prepared_relation_oids,
            'deleted_relation_names', prepared_relation_names,
            'deletion_lsn', prepared_lsn::text,
            'old_relation_paths', prepared_relation_paths,
            'deletion_wal_file', prepared_wal_file
        );
        prepared_payload := pg_catalog.jsonb_set(
            action_task.payload, '{server_preparation}', preparation, true
        );
        UPDATE kb_control.outbox AS task
           SET payload = prepared_payload
         WHERE task.outbox_ref = action_task.outbox_ref
           AND task.payload -> 'server_preparation' IS NULL;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'deletion_preparation_write_conflict';
        END IF;

        UPDATE kb_control.outbox AS dependent_task
           SET payload = pg_catalog.jsonb_set(
               dependent_task.payload,
               '{server_dependency}',
               pg_catalog.jsonb_strip_nulls(pg_catalog.jsonb_build_object(
                   'source_outbox_ref', action_task.outbox_ref,
                   'preparation_ref', generated_preparation_ref,
                   'deletion_wal_file', CASE
                       WHEN dependent_obligation.target_kind = 'postgres_wal'
                        THEN prepared_wal_file ELSE NULL END
               )),
               true
           )
          FROM kb_control.deletion_obligation AS dependent_obligation
         WHERE dependent_obligation.outbox_ref = dependent_task.outbox_ref
           AND dependent_obligation.space_ref IS NOT DISTINCT FROM action_obligation.space_ref
           AND dependent_obligation.trigger_object_kind = action_obligation.trigger_object_kind
           AND dependent_obligation.trigger_object_ref = action_obligation.trigger_object_ref
           AND dependent_obligation.target_kind IN ('identifier_alias', 'postgres_wal')
           AND dependent_obligation.state = 'pending'
           AND dependent_task.task_type = 'kb-deletion-once'
           AND dependent_task.state = 'pending'
           AND dependent_task.payload -> 'server_dependency' IS NULL;
        GET DIAGNOSTICS dependent_count = ROW_COUNT;
        IF dependent_count < 1 THEN
            RAISE EXCEPTION USING MESSAGE = 'deletion_dependent_binding_missing';
        END IF;
    ELSE
        IF pg_catalog.jsonb_typeof(preparation) IS DISTINCT FROM 'object'
           OR preparation ->> 'preparation_ref' IS NULL
           OR pg_catalog.jsonb_typeof(preparation -> 'deleted_relation_oids') IS DISTINCT FROM 'array'
           OR pg_catalog.jsonb_typeof(preparation -> 'deleted_relation_names') IS DISTINCT FROM 'array'
           OR pg_catalog.jsonb_typeof(preparation -> 'old_relation_paths') IS DISTINCT FROM 'array'
           OR preparation ->> 'deletion_lsn' IS NULL
           OR preparation ->> 'deletion_wal_file' IS NULL THEN
            RAISE EXCEPTION USING MESSAGE = 'deletion_preparation_mismatch';
        END IF;
        generated_preparation_ref := (preparation ->> 'preparation_ref')::uuid;
        prepared_payload := action_task.payload;
    END IF;

    IF ARRAY(
           SELECT key
             FROM pg_catalog.jsonb_object_keys(preparation) AS preparation_key(key)
            ORDER BY pg_catalog.convert_to(key, 'UTF8')
       ) IS DISTINCT FROM ARRAY[
           'deleted_relation_names', 'deleted_relation_oids', 'deletion_lsn',
           'deletion_wal_file', 'old_relation_paths', 'preparation_ref'
       ]::text[]
       OR NOT EXISTS (
           SELECT 1
             FROM kb_control.deletion_obligation AS dependent_obligation
             JOIN kb_control.outbox AS dependent_task
               ON dependent_task.outbox_ref = dependent_obligation.outbox_ref
            WHERE dependent_obligation.space_ref IS NOT DISTINCT FROM action_obligation.space_ref
              AND dependent_obligation.trigger_object_kind = action_obligation.trigger_object_kind
              AND dependent_obligation.trigger_object_ref = action_obligation.trigger_object_ref
              AND dependent_obligation.target_kind = 'postgres_wal'
              AND dependent_task.payload #>> '{server_dependency,source_outbox_ref}'
                  IS NOT DISTINCT FROM action_task.outbox_ref::text
              AND dependent_task.payload #>> '{server_dependency,preparation_ref}'
                  IS NOT DISTINCT FROM generated_preparation_ref::text
              AND dependent_task.payload #>> '{server_dependency,deletion_wal_file}'
                  IS NOT DISTINCT FROM preparation ->> 'deletion_wal_file'
       ) OR EXISTS (
           SELECT 1
             FROM kb_control.deletion_obligation AS dependent_obligation
             JOIN kb_control.outbox AS dependent_task
               ON dependent_task.outbox_ref = dependent_obligation.outbox_ref
            WHERE dependent_obligation.space_ref IS NOT DISTINCT FROM action_obligation.space_ref
              AND dependent_obligation.trigger_object_kind = action_obligation.trigger_object_kind
              AND dependent_obligation.trigger_object_ref = action_obligation.trigger_object_ref
              AND dependent_obligation.target_kind IN ('identifier_alias', 'postgres_wal')
              AND (
                  dependent_task.payload #>> '{server_dependency,source_outbox_ref}'
                      IS DISTINCT FROM action_task.outbox_ref::text
                  OR dependent_task.payload #>> '{server_dependency,preparation_ref}'
                      IS DISTINCT FROM generated_preparation_ref::text
              )
       ) THEN
        RAISE EXCEPTION USING MESSAGE = 'deletion_preparation_dependency_mismatch';
    END IF;

            SELECT task.* INTO claimed_task
              FROM kb_control.outbox AS task
             WHERE task.outbox_ref = claimed_ref
               AND task.state = 'running'
               AND pg_catalog.jsonb_typeof(task.payload -> 'server_preparation') = 'object'
             FOR UPDATE;
            IF NOT FOUND THEN
                RAISE EXCEPTION USING MESSAGE = 'deletion_claim_prepared_readback_missing';
            END IF;
        END IF;
    END IF;
    IF writer_operation_ref IS NOT NULL THEN
        UPDATE kb_control.outbox AS task
           SET payload = pg_catalog.jsonb_set(task.payload, '{writer_operation_ref}',
                                             pg_catalog.to_jsonb(writer_operation_ref::text), true)
         WHERE task.outbox_ref = claimed_ref RETURNING task.* INTO claimed_task;
    END IF;
    UPDATE kb_control.operation AS operation
       SET state = 'running', result_digest = NULL, failure_code = NULL, completed_at = NULL
     WHERE operation.operation_ref = claimed_task.operation_ref
       AND operation.state = 'failed_retryable'
       AND claimed_task.payload->>'target_kind' IS DISTINCT FROM 'publication_cas';
    RETURN NEXT claimed_task;
    RETURN;
END;
$$;


ALTER FUNCTION kb_control.claim_outbox_task_v1(p_action_code text, p_task_type text, p_caller_uid bigint) OWNER TO kb_control_owner;

--
