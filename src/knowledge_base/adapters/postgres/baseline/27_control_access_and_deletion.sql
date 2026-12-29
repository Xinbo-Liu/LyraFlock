
-- 访问变化的唯一生效事务；仅控制所有者可调用，外部回读校验由发布完成入口负责。
CREATE FUNCTION kb_control.commit_access_change_v1(p_space_ref uuid, p_operation_ref uuid, p_change_bytes bytea, p_result_digest bytea) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
    call_space_setting text := pg_catalog.current_setting('kb_control.space_ref',true);
    change_record jsonb := pg_catalog.convert_from(p_change_bytes, 'UTF8')::jsonb;
    change_digest bytea := pg_catalog.sha256(p_change_bytes);
    next_revision bigint;
    current_revision bigint;
    change_type text;
    object_kind text;
    object_ref text;
    closing_change_ref uuid;
    closing_change_record jsonb;
BEGIN
    -- 安全视图按显式参数读取，不能依赖前一次管理查询遗留的会话设置。
    PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(p_space_ref::text,''),true);
    IF change_record ->> 'space_ref' IS DISTINCT FROM p_space_ref::text
       OR change_record ->> 'operation_ref' IS DISTINCT FROM p_operation_ref::text
       OR kb_control.canonical_access_change_record_v1(change_record) IS DISTINCT FROM p_change_bytes
       OR pg_catalog.octet_length(p_result_digest) IS DISTINCT FROM 32 THEN
        RAISE EXCEPTION USING MESSAGE = 'access_change_commit_identity_invalid';
    END IF;
    SELECT registry.access_revision, registry.pending_access_revision
      INTO current_revision, next_revision
      FROM kb_control.space_registry AS registry
     WHERE registry.space_ref = p_space_ref
       AND registry.pending_access_operation_ref = p_operation_ref
       AND registry.pending_access_change_digest = change_digest
     FOR UPDATE;
    IF next_revision IS NULL
       OR next_revision IS DISTINCT FROM current_revision + 1
       OR next_revision IS DISTINCT FROM (change_record ->> 'access_revision')::bigint THEN
        RAISE EXCEPTION USING MESSAGE = 'access_change_pending_state_conflict';
    END IF;
    change_type := change_record ->> 'change_type';
    object_kind := change_record ->> 'object_kind';
    object_ref := change_record ->> 'object_ref';
    IF change_type = 'source_revoked' THEN
        PERFORM kb_catalog.apply_source_access_state(p_space_ref, object_ref::uuid, 'revoked');
        -- 需清理的索引由原删除目标路由退出供给，不扩大到未受影响的活动版本。
    ELSIF change_type = 'source_recycled' THEN
        PERFORM 1 FROM kb_catalog.query_evidence_metadata_v1 AS source
         WHERE source.record_kind = 'source' AND source.record_ref = object_ref
           AND source.record ->> 'access_state' = 'recycled'
           AND source.record ->> 'recycle_operation_ref' = p_operation_ref::text
           AND (source.record ->> 'purge_after')::timestamptz
               = (change_record #>> '{details,purge_after}')::timestamptz;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'source_recycle_publication_conflict';
        END IF;
    ELSIF change_type = 'source_restored' THEN
        PERFORM 1 FROM kb_catalog.query_evidence_metadata_v1 AS source
         WHERE source.record_kind = 'source' AND source.record_ref = object_ref
           AND source.record ->> 'access_state' = 'readable';
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'source_restore_state_conflict';
        END IF;
    ELSIF change_type='source_rights_confirmed' THEN
        IF EXISTS(SELECT 1 FROM pg_catalog.jsonb_array_elements_text(change_record#>'{details,source_version_refs}') AS item(ref)
            WHERE NOT EXISTS(SELECT 1 FROM kb_catalog.query_evidence_metadata_v1 AS version
                WHERE version.record_kind='source_version' AND version.record_ref=item.ref
                  AND version.record->>'rights_confirmation_operation_ref'=p_operation_ref::text)) THEN
            RAISE EXCEPTION USING MESSAGE='source_rights_publication_conflict';
        END IF;
    ELSIF change_type = 'source_rights_expired' THEN
        PERFORM kb_catalog.apply_source_access_state(
            p_space_ref, object_ref::uuid,
            'rights_expired|'
                || (change_record -> 'details' ->> 'source_version_ref')
                || '|' || (change_record -> 'details' ->> 'rights_expires_at')
        );
    ELSIF change_type = 'material_policy_assigned' THEN
        PERFORM kb_catalog.assign_material_policy(
            p_space_ref, object_ref::uuid,
            (change_record -> 'details' ->> 'acl_policy_ref')::uuid,
            (change_record -> 'details' ->> 'acl_policy_version')::bigint,
            next_revision, p_operation_ref
        );
    ELSIF change_type='source_policy_assigned' THEN
        PERFORM kb_catalog.assign_source_policy_v1(p_space_ref,object_ref::uuid,
            (change_record#>>'{details,acl_policy_ref}')::uuid,
            (change_record#>>'{details,acl_policy_version}')::bigint,next_revision,p_operation_ref);
    ELSIF change_type = 'space_closing' THEN
        UPDATE kb_control.space_registry AS registry
           SET state = 'closing', active_knowledge_version_ref = NULL
         WHERE registry.space_ref = p_space_ref AND registry.state = 'active';
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'space_closing_state_conflict';
        END IF;
    ELSIF change_type = 'space_closed' THEN
        PERFORM 1 FROM kb_control.space_registry AS registry
         WHERE registry.space_ref = p_space_ref AND registry.state = 'closing'
         FOR UPDATE;
        IF NOT FOUND OR EXISTS (
            SELECT 1 FROM kb_control.deletion_obligation AS obligation
             WHERE obligation.space_ref = p_space_ref
               AND obligation.trigger_object_kind = 'space'
               AND obligation.trigger_object_ref = p_space_ref::text
               AND obligation.state <> 'succeeded'
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'space_closed_deletion_aggregate_incomplete';
        END IF;
    ELSE
        RAISE EXCEPTION USING MESSAGE = 'access_change_type_invalid';
    END IF;
    INSERT INTO kb_control.access_change (
        schema_version, space_ref, access_revision, change_ref, change_type, object_kind,
        object_ref, details, operation_ref, changed_at, change_canonical_bytes, change_digest
    ) VALUES (
        1, p_space_ref, next_revision, (change_record ->> 'change_ref')::uuid, change_type,
        object_kind, object_ref, change_record -> 'details', p_operation_ref,
        (change_record ->> 'changed_at')::timestamptz, p_change_bytes, change_digest
    );
    UPDATE kb_control.space_registry AS registry
       SET access_revision = next_revision, pending_access_revision = NULL,
           pending_access_change_digest = NULL, pending_access_operation_ref = NULL,
           state = CASE WHEN change_type = 'space_closed' THEN 'closed'
                        ELSE registry.state END,
           closed_at = CASE WHEN change_type = 'space_closed'
                            THEN pg_catalog.clock_timestamp() ELSE registry.closed_at END,
           active_knowledge_version_ref = CASE
               WHEN change_type IN ('space_closing', 'space_closed') THEN NULL
               ELSE registry.active_knowledge_version_ref END
     WHERE registry.space_ref = p_space_ref;
    IF change_type = 'space_closing'
       AND NOT EXISTS (
           SELECT 1 FROM kb_control.deletion_obligation AS obligation
            WHERE obligation.space_ref = p_space_ref
              AND obligation.trigger_object_kind = 'space'
              AND obligation.trigger_object_ref = p_space_ref::text
              AND obligation.state <> 'succeeded'
       ) THEN
        closing_change_ref := pg_catalog.uuidv7();
        closing_change_record := pg_catalog.jsonb_build_object(
            'schema_version', 1, 'space_ref', p_space_ref,
            'access_revision', next_revision + 1, 'change_ref', closing_change_ref,
            'change_type', 'space_closed', 'object_kind', 'space',
            'object_ref', p_space_ref, 'details',
                pg_catalog.jsonb_build_object('closing_operation_ref', p_operation_ref),
            'operation_ref', p_operation_ref,
            'changed_at', pg_catalog.clock_timestamp()
        );
        PERFORM kb_control.stage_access_change_v1(closing_change_record, p_result_digest);
    END IF;
    IF change_type = 'space_closed'
       OR (
           change_type <> 'space_closing'
           AND NOT EXISTS (
               SELECT 1 FROM kb_control.deletion_obligation AS obligation
                WHERE obligation.created_operation_ref = p_operation_ref
                  AND obligation.state <> 'succeeded'
           )
       ) THEN
        UPDATE kb_control.operation AS operation
           SET state = 'succeeded', result_digest = p_result_digest,
               completed_at = pg_catalog.clock_timestamp()
         WHERE operation.operation_ref = p_operation_ref
           AND operation.state IN ('accepted', 'running', 'result_unknown', 'failed_retryable');
    END IF;
    PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(call_space_setting,''),true);
    RETURN next_revision;
END;
$$;
ALTER FUNCTION kb_control.commit_access_change_v1(uuid, uuid, bytea, bytea) OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.commit_access_change_v1(uuid, uuid, bytea, bytea) FROM PUBLIC;

-- 历史备份记录不会由保留期清理删除；首次备份受理后永久要求异机同步。
CREATE FUNCTION kb_control.stage_access_change_v1(p_change jsonb, p_result_digest bytea) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
    change_bytes bytea := kb_control.canonical_access_change_record_v1(p_change);
    change_digest bytea := pg_catalog.sha256(change_bytes);
    selected_space uuid := (p_change ->> 'space_ref')::uuid;
    selected_operation uuid := (p_change ->> 'operation_ref')::uuid;
    next_revision bigint := (p_change ->> 'access_revision')::bigint;
BEGIN
    PERFORM pg_catalog.pg_advisory_xact_lock_shared(1230263115, 1112944691);
    UPDATE kb_control.space_registry AS registry
       SET pending_access_revision = next_revision,
           pending_access_change_digest = change_digest,
           pending_access_operation_ref = selected_operation
     WHERE registry.space_ref = selected_space AND registry.pending_access_revision IS NULL
       AND registry.access_revision + 1 = next_revision;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING MESSAGE = 'access_change_pending_state_conflict';
    END IF;
    IF EXISTS (SELECT 1 FROM kb_control.backup_set) THEN
        INSERT INTO kb_control.outbox (
            outbox_ref, space_ref, operation_ref, task_type, payload,
            payload_canonical_bytes, payload_digest, state
        ) VALUES (
            pg_catalog.uuidv7(), selected_space, selected_operation,
            'kb-access-change-publish-once', p_change, change_bytes, change_digest, 'pending'
        );
        RETURN next_revision;
    END IF;
    RETURN kb_control.commit_access_change_v1(selected_space, selected_operation, change_bytes, p_result_digest);
END;
$$;
ALTER FUNCTION kb_control.stage_access_change_v1(jsonb, bytea) OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.stage_access_change_v1(jsonb, bytea) FROM PUBLIC;

-- 同一个读取定义同时服务永久删除、历史读取和首次备份状态基准的校验。
CREATE FUNCTION kb_control.access_change_has_remote_copy_v1(p_space_ref uuid, p_access_revision bigint) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO ''
    AS $$
    SELECT EXISTS (
        SELECT 1 FROM kb_control.access_change AS change
        JOIN kb_control.outbox AS publication
          ON (publication.space_ref, publication.operation_ref) = (change.space_ref, change.operation_ref)
         AND publication.task_type = 'kb-access-change-publish-once' AND publication.state = 'succeeded'
         AND publication.external_result_digest IS NOT NULL
         AND publication.payload_canonical_bytes = change.change_canonical_bytes
         AND publication.payload_digest = change.change_digest
        WHERE change.space_ref = p_space_ref AND change.access_revision = p_access_revision
          AND pg_catalog.sha256(change.change_canonical_bytes) = change.change_digest
          AND publication.payload #>> '{server_verified_result,space_ref}' = change.space_ref::text
          AND publication.payload #>> '{server_verified_result,access_revision}' = change.access_revision::text
          AND publication.payload #>> '{server_verified_result,readback_matches}' = 'true'
          AND publication.payload #>> '{server_verified_result,record_digest}' = 'sha256:' || pg_catalog.encode(change.change_digest, 'hex')
          AND publication.payload #>> '{server_verified_result,readback_digest}' = 'sha256:' || pg_catalog.encode(change.change_digest, 'hex')
          AND pg_catalog.length(publication.payload #>> '{server_verified_result,repository_snapshot_ref}') > 0
    );
$$;
ALTER FUNCTION kb_control.access_change_has_remote_copy_v1(uuid, bigint) OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.access_change_has_remote_copy_v1(uuid, bigint) FROM PUBLIC;

-- 没有备份也没有任何发布任务的环境无需安装异机发布运行时；已有任务仍需对账和清理。
CREATE FUNCTION kb_control.access_change_publication_required_v1() RETURNS boolean
    LANGUAGE sql VOLATILE SECURITY DEFINER
    SET search_path TO ''
    AS $$
    SELECT EXISTS (SELECT 1 FROM kb_control.backup_set)
        OR EXISTS (SELECT 1 FROM kb_control.outbox WHERE task_type = 'kb-access-change-publish-once');
$$;
ALTER FUNCTION kb_control.access_change_publication_required_v1() OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.access_change_publication_required_v1() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.access_change_publication_required_v1() TO kb_control_service;

-- 首份备份前由受信 root 入口调用；只登记已有原字节，不替远端写入或回读作证。
CREATE FUNCTION kb_control.prepare_access_change_baseline_v1() RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
    queued_count bigint;
BEGIN
    PERFORM pg_catalog.pg_advisory_xact_lock(1230263115, 1112944691);
    IF EXISTS (SELECT 1 FROM kb_control.backup_set) THEN
        RAISE EXCEPTION USING MESSAGE = 'access_change_baseline_already_backed_up';
    END IF;
    IF EXISTS (
        SELECT 1 FROM kb_control.space_registry AS registry
          CROSS JOIN LATERAL (
              SELECT count(*) AS change_count,
                     min(change.access_revision) AS first_revision,
                     max(change.access_revision) AS last_revision
                FROM kb_control.access_change AS change
               WHERE change.space_ref = registry.space_ref
          ) AS revisions
         WHERE registry.pending_access_revision IS NOT NULL
            OR registry.access_revision IS DISTINCT FROM revisions.change_count
            OR revisions.first_revision IS DISTINCT FROM 1
            OR revisions.last_revision IS DISTINCT FROM registry.access_revision
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'access_change_baseline_revision_gap';
    END IF;
    IF EXISTS (
        SELECT 1 FROM kb_control.access_change AS change
          JOIN kb_control.outbox AS publication
            ON publication.space_ref = change.space_ref
           AND publication.task_type = 'kb-access-change-publish-once'
           AND publication.payload ->> 'access_revision' = change.access_revision::text
         WHERE publication.operation_ref IS DISTINCT FROM change.operation_ref
            OR publication.payload_canonical_bytes IS DISTINCT FROM change.change_canonical_bytes
            OR publication.payload_digest IS DISTINCT FROM change.change_digest
    ) OR EXISTS (
        SELECT 1 FROM kb_control.access_change AS change
          JOIN kb_control.outbox AS publication
            ON publication.space_ref = change.space_ref
           AND publication.task_type = 'kb-access-change-publish-once'
           AND publication.payload_digest = change.change_digest
         GROUP BY change.space_ref, change.access_revision
        HAVING count(*) <> 1
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'access_change_baseline_task_conflict';
    END IF;
    INSERT INTO kb_control.outbox (
        outbox_ref, space_ref, operation_ref, task_type, payload,
        payload_canonical_bytes, payload_digest, state
    )
    SELECT pg_catalog.uuidv7(), change.space_ref, change.operation_ref,
           'kb-access-change-publish-once',
           pg_catalog.convert_from(change.change_canonical_bytes, 'UTF8')::jsonb,
           change.change_canonical_bytes, change.change_digest, 'pending'
      FROM kb_control.access_change AS change
     WHERE NOT EXISTS (
         SELECT 1 FROM kb_control.outbox AS publication
          WHERE publication.space_ref = change.space_ref
            AND publication.task_type = 'kb-access-change-publish-once'
            AND publication.payload_digest = change.change_digest
     )
     ORDER BY change.space_ref, change.access_revision;
    GET DIAGNOSTICS queued_count = ROW_COUNT;
    RETURN queued_count;
END;
$$;
ALTER FUNCTION kb_control.prepare_access_change_baseline_v1() OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.prepare_access_change_baseline_v1() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.prepare_access_change_baseline_v1() TO kb_control_service;

-- 只读观察当前本地和远端证明；最终备份事务仍须在同一锁下重新核对。
CREATE FUNCTION kb_control.access_change_baseline_ready_v1() RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO ''
    AS $$
    SELECT NOT EXISTS (SELECT 1 FROM kb_control.backup_set)
       AND NOT EXISTS (
           SELECT 1 FROM kb_control.space_registry AS registry
             CROSS JOIN LATERAL (
                 SELECT count(*) AS change_count,
                        min(change.access_revision) AS first_revision,
                        max(change.access_revision) AS last_revision
                   FROM kb_control.access_change AS change
                  WHERE change.space_ref = registry.space_ref
             ) AS revisions
            WHERE registry.pending_access_revision IS NOT NULL
               OR registry.access_revision IS DISTINCT FROM revisions.change_count
               OR revisions.first_revision IS DISTINCT FROM 1
               OR revisions.last_revision IS DISTINCT FROM registry.access_revision
       )
       AND NOT EXISTS (
           SELECT 1 FROM kb_control.access_change AS change
            WHERE NOT kb_control.access_change_has_remote_copy_v1(
                change.space_ref, change.access_revision
            )
       )
       AND NOT EXISTS (
           SELECT 1 FROM kb_control.outbox AS publication
            WHERE publication.task_type = 'kb-access-change-publish-once'
              AND publication.state <> 'succeeded'
       );
$$;
ALTER FUNCTION kb_control.access_change_baseline_ready_v1() OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.access_change_baseline_ready_v1() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.access_change_baseline_ready_v1() TO kb_control_service;

-- 导入和空间注册本身已经提交的记录也需要进入连续异机日志，不能只发布收紧权限的变更。
CREATE FUNCTION kb_control.queue_committed_access_change_v1() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
    -- 所有访问变化生产者都与首次基准登记共用实例锁；准备事务提交后
    -- 新变化必能观察到首批发布任务并自动入队。
    PERFORM pg_catalog.pg_advisory_xact_lock_shared(1230263115, 1112944691);
    IF kb_control.access_change_publication_required_v1() AND NOT EXISTS (
        SELECT 1 FROM kb_control.outbox AS task
         WHERE task.space_ref = NEW.space_ref AND task.operation_ref = NEW.operation_ref
           AND task.task_type = 'kb-access-change-publish-once' AND task.payload_digest = NEW.change_digest
    ) THEN
        INSERT INTO kb_control.outbox (
            outbox_ref, space_ref, operation_ref, task_type, payload,
            payload_canonical_bytes, payload_digest, state
        ) VALUES (
            pg_catalog.uuidv7(), NEW.space_ref, NEW.operation_ref, 'kb-access-change-publish-once',
            pg_catalog.convert_from(NEW.change_canonical_bytes, 'UTF8')::jsonb,
            NEW.change_canonical_bytes, NEW.change_digest, 'pending'
        );
    END IF;
    RETURN NEW;
END;
$$;
ALTER FUNCTION kb_control.queue_committed_access_change_v1() OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.queue_committed_access_change_v1() FROM PUBLIC;

CREATE FUNCTION kb_control.finalize_access_change_publish_v1(p_space_ref uuid, p_operation_ref uuid, p_outbox_ref uuid, p_external_result_digest bytea) RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
    task kb_control.outbox%ROWTYPE;
    verified_result jsonb;
    expected_record_digest text;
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
    SELECT * INTO task FROM kb_control.outbox AS outbox_row
     WHERE outbox_row.space_ref = p_space_ref AND outbox_row.outbox_ref = p_outbox_ref
       AND outbox_row.operation_ref = p_operation_ref AND outbox_row.task_type = 'kb-access-change-publish-once'
       AND outbox_row.state = 'succeeded'
       AND outbox_row.external_result_digest = p_external_result_digest
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING MESSAGE = 'access_change_publish_result_conflict';
    END IF;
    verified_result := task.payload -> 'server_verified_result';
    expected_record_digest := 'sha256:' || pg_catalog.encode(task.payload_digest, 'hex');
    IF pg_catalog.jsonb_typeof(verified_result) IS DISTINCT FROM 'object'
       OR ARRAY(
           SELECT key FROM pg_catalog.jsonb_object_keys(verified_result) AS item(key)
            ORDER BY pg_catalog.convert_to(key, 'UTF8')
       ) IS DISTINCT FROM ARRAY[
           'access_revision', 'readback_digest', 'readback_matches', 'record_digest',
           'repository_snapshot_ref', 'space_ref'
       ]::text[]
       OR verified_result ->> 'space_ref' IS DISTINCT FROM p_space_ref::text
       OR (verified_result ->> 'access_revision')::bigint
          IS DISTINCT FROM (task.payload ->> 'access_revision')::bigint
       OR (verified_result ->> 'readback_matches')::boolean IS DISTINCT FROM true
       OR verified_result ->> 'record_digest' IS DISTINCT FROM expected_record_digest
       OR verified_result ->> 'readback_digest' IS DISTINCT FROM expected_record_digest
       OR verified_result ->> 'repository_snapshot_ref' IS NULL
       OR pg_catalog.octet_length(verified_result ->> 'repository_snapshot_ref')
          NOT BETWEEN 1 AND 1024
       OR verified_result ->> 'repository_snapshot_ref' ~ '[[:cntrl:]]' THEN
        RAISE EXCEPTION USING MESSAGE = 'access_change_remote_readback_invalid';
    END IF;
    -- 首次启用备份时可以发布已经生效的历史基准；只核对同一原件，不重复应用业务变化。
    IF EXISTS (
        SELECT 1 FROM kb_control.access_change AS change
         WHERE change.space_ref = p_space_ref
           AND change.access_revision = (task.payload ->> 'access_revision')::bigint
           AND change.operation_ref = p_operation_ref
           AND change.change_canonical_bytes = task.payload_canonical_bytes
           AND change.change_digest = task.payload_digest
    ) THEN
        RETURN (task.payload ->> 'access_revision')::bigint;
    END IF;
    RETURN kb_control.commit_access_change_v1(
        p_space_ref, p_operation_ref, task.payload_canonical_bytes, p_external_result_digest
    );
END;
$$;
ALTER FUNCTION kb_control.finalize_access_change_publish_v1(p_space_ref uuid, p_operation_ref uuid, p_outbox_ref uuid, p_external_result_digest bytea) OWNER TO kb_control_owner;

--
-- Name: governed_deletion_context_v1(kb_control.outbox); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.governed_deletion_context_v1(p_task kb_control.outbox) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    SET "TimeZone" TO 'UTC'
    AS $$
DECLARE
    obligation kb_control.deletion_obligation%ROWTYPE;
    operation_row kb_control.operation%ROWTYPE;
    registry kb_control.space_registry%ROWTYPE;
    version_row kb_control.knowledge_version%ROWTYPE;
    change kb_control.access_change%ROWTYPE;
    result jsonb;
    effect_kind text;
    effect_ref uuid;
    effect_digest bytea;
    effect_revision bigint;
    application_target boolean;
BEGIN
    IF (p_task.task_type<>'kb-deletion-once' AND NOT (
           p_task.task_type='kb-qdrant-control-once' AND p_task.payload->>'action_code'='collection_delete'
       )) OR p_task.state<>'running' OR p_task.space_ref IS NULL THEN
        RAISE EXCEPTION USING MESSAGE='governed_deletion_task_invalid';
    END IF;
    SELECT own.* INTO STRICT obligation FROM kb_control.deletion_obligation AS own
     WHERE own.outbox_ref=p_task.outbox_ref AND own.state='running'
       AND own.obligation_ref=(p_task.payload->>'obligation_ref')::uuid
       AND own.space_ref=p_task.space_ref AND own.space_ref=(p_task.payload->>'space_ref')::uuid
       AND own.created_operation_ref=p_task.operation_ref
       AND own.target_kind=p_task.payload->>'target_kind' AND own.target_ref=p_task.payload->>'target_ref'
       AND own.due_at=(p_task.payload->>'due_at')::timestamptz;
    application_target:=obligation.target_kind IN ('cache','grounded_answer');
    IF obligation.trigger_object_kind NOT IN ('space','source_version','source_lineage','knowledge_version','operation')
       OR obligation.target_kind NOT IN ('source_cas','canonical_content','evidence_content','cache','grounded_answer',
                                        'qdrant_collection','postgres_relation','postgres_wal','identifier_alias')
       OR (application_target AND (obligation.target_ref<>obligation.trigger_object_ref
           OR (obligation.trigger_object_kind='knowledge_version' AND obligation.target_kind<>'grounded_answer'))) THEN
        RAISE EXCEPTION USING MESSAGE='governed_deletion_scope_invalid';
    END IF;
    SELECT current.* INTO STRICT registry FROM kb_control.space_registry AS current
     WHERE current.space_ref=p_task.space_ref FOR UPDATE;
    SELECT current.* INTO STRICT operation_row FROM kb_control.operation AS current
     WHERE current.operation_ref=p_task.operation_ref AND current.space_ref=p_task.space_ref
       AND (current.state IN ('accepted','running','result_unknown','succeeded')
            OR (current.state='failed_retryable' AND current.failure_code='outbox_task_failed'));
    IF obligation.trigger_object_kind='knowledge_version' THEN
        SELECT current.* INTO STRICT version_row FROM kb_control.knowledge_version AS current
         WHERE current.space_ref=p_task.space_ref AND current.knowledge_version_ref=obligation.trigger_object_ref::uuid
           AND current.state IN ('ready','inactive','failed');
        IF operation_row.command_type<>'knowledge_version.delete.v1'
           OR registry.active_knowledge_version_ref=version_row.knowledge_version_ref THEN
            RAISE EXCEPTION USING MESSAGE='governed_deletion_active_version_protected';
        END IF;
        effect_kind:='version_delete_accepted'; effect_ref:=operation_row.operation_ref;
        effect_digest:=operation_row.request_digest; effect_revision:=version_row.state_revision;
    ELSE
        -- 生效依据是原不可变记录；已有备份时还必须具备异机回读，不等待本义务所在操作聚合成功。
        SELECT current.* INTO STRICT change FROM kb_control.access_change AS current
         WHERE current.space_ref=p_task.space_ref AND current.operation_ref=p_task.operation_ref
           AND current.access_revision<=registry.access_revision
           AND current.changed_at<=pg_catalog.clock_timestamp()
           AND pg_catalog.sha256(current.change_canonical_bytes)=current.change_digest
           AND (
             (obligation.trigger_object_kind='space' AND operation_row.command_type='space.close.v1'
              AND current.change_type='space_closing' AND current.object_kind='space'
              AND current.object_ref=p_task.space_ref::text AND obligation.trigger_object_ref=current.object_ref)
             OR (obligation.trigger_object_kind='source_lineage' AND operation_row.command_type='source.revoke.v1'
                 AND current.change_type='source_revoked' AND current.object_kind='source'
                 AND obligation.trigger_object_ref=current.object_ref)
             OR (obligation.trigger_object_kind='source_version'
                 AND operation_row.command_type='source.rights_expire.internal.v1'
                 AND current.change_type='source_rights_expired' AND current.object_kind='source'
                 AND obligation.trigger_object_ref=current.details->>'source_version_ref')
             OR (obligation.trigger_object_kind='operation' AND application_target
                 AND ((operation_row.command_type='material_access.assign.v1'
                       AND current.change_type='material_policy_assigned' AND current.object_kind='material'
                       AND current.object_ref=current.details->>'material_ref')
                   OR (operation_row.command_type='source_access.assign.v1'
                       AND current.change_type='source_policy_assigned' AND current.object_kind='source'
                       AND current.object_ref=current.details->>'source_ref'))
                 AND obligation.trigger_object_ref=p_task.operation_ref::text)
           );
        IF registry.pending_access_revision IS NOT NULL THEN
            RAISE EXCEPTION USING MESSAGE='governed_deletion_access_publication_pending';
        END IF;
        IF EXISTS (SELECT 1 FROM kb_control.backup_set)
           AND NOT kb_control.access_change_has_remote_copy_v1(change.space_ref, change.access_revision) THEN
            RAISE EXCEPTION USING MESSAGE = 'governed_deletion_access_publication_pending';
        END IF;
        effect_kind:='committed_access_change'; effect_ref:=change.change_ref;
        effect_digest:=change.change_digest; effect_revision:=change.access_revision;
    END IF;
    IF obligation.target_kind IN ('source_cas','canonical_content','evidence_content','qdrant_collection') AND NOT EXISTS (
        SELECT 1 FROM kb_control.list_governed_deletion_targets_v1(
            obligation.space_ref,obligation.trigger_object_kind,obligation.trigger_object_ref,
            pg_catalog.clock_timestamp()) AS target
        WHERE target.target_kind=obligation.target_kind AND target.target_ref=obligation.target_ref
    ) THEN RAISE EXCEPTION USING MESSAGE='governed_deletion_target_no_longer_exclusive'; END IF;
    IF obligation.target_kind='qdrant_collection' AND (
        p_task.task_type<>'kb-qdrant-control-once'
        OR p_task.payload->>'action_code' IS DISTINCT FROM 'collection_delete'
        OR p_task.payload->>'collection_ref' IS DISTINCT FROM obligation.target_ref
        OR NOT EXISTS (SELECT 1 FROM kb_control.build_attempt AS attempt
            WHERE attempt.space_ref=p_task.space_ref AND attempt.collection_ref=obligation.target_ref
              AND attempt.attempt_ref::text=p_task.payload->>'attempt_ref'
              AND attempt.knowledge_version_ref::text=p_task.payload->>'knowledge_version_ref')
    ) THEN RAISE EXCEPTION USING MESSAGE='governed_qdrant_payload_identity_invalid'; END IF;
    result:=pg_catalog.jsonb_build_object(
        'schema_version',1,'space_ref',obligation.space_ref,'obligation_ref',obligation.obligation_ref,
        'governance_operation_ref',obligation.created_operation_ref,
        'trigger_object_kind',obligation.trigger_object_kind,'trigger_object_ref',obligation.trigger_object_ref,
        'target_kind',obligation.target_kind,'target_ref',obligation.target_ref,
        'effect_kind',effect_kind,'effect_ref',effect_ref,
        'effect_digest','sha256:'||pg_catalog.encode(effect_digest,'hex'),'effect_revision',effect_revision
    );
    IF obligation.target_kind IN ('source_cas','canonical_content') THEN
        result:=result||pg_catalog.jsonb_build_object('cas_slot',kb_control.claim_cas_deletion_slot_v1(
            p_task.space_ref,pg_catalog.decode(pg_catalog.substr(obligation.target_ref,8),'hex'),p_task.outbox_ref));
    END IF;
    IF application_target THEN
        IF obligation.trigger_object_kind='knowledge_version' THEN
            result:=result||pg_catalog.jsonb_build_object(
                'effective_at',pg_catalog.to_char(operation_row.accepted_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
                'change_object_kind','knowledge_version','change_object_ref',obligation.trigger_object_ref);
        ELSE
            result:=result||pg_catalog.jsonb_build_object(
                'effective_at',pg_catalog.to_char(change.changed_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
                'change_object_kind',change.object_kind,'change_object_ref',change.object_ref);
        END IF;
    END IF;
    IF p_task.payload ? 'server_governance_context'
       AND p_task.payload->'server_governance_context' IS DISTINCT FROM result THEN
        RAISE EXCEPTION USING MESSAGE='governed_deletion_context_changed';
    END IF;
    RETURN result;
END;
$$;


ALTER FUNCTION kb_control.governed_deletion_context_v1(p_task kb_control.outbox) OWNER TO kb_control_owner;

--
-- Name: heartbeat_import_package(uuid, uuid, bigint, uuid, timestamp with time zone); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.heartbeat_import_package(p_space_ref uuid, p_import_package_ref uuid, p_expected_revision bigint, p_processing_claim_ref uuid, p_processing_claim_expires_at timestamp with time zone) RETURNS SETOF kb_catalog.import_package
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
    package_row kb_catalog.import_package%ROWTYPE;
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
    PERFORM 1 FROM kb_control.space_registry WHERE space_ref=p_space_ref FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='import_heartbeat_space_missing'; END IF;
    SELECT * INTO package_row
      FROM kb_catalog.advance_import_package_processing(
          p_space_ref, p_import_package_ref, p_expected_revision, p_processing_claim_ref,
          NULL, p_processing_claim_expires_at, NULL, NULL
      );
    IF NOT FOUND THEN
        RAISE EXCEPTION USING MESSAGE = 'import_heartbeat_result_missing';
    END IF;
    PERFORM 1
      FROM kb_control.operation AS operation
     WHERE operation.operation_ref = package_row.processing_operation_ref
       AND operation.space_ref = p_space_ref
       AND operation.command_type = 'import_package.accept.v1'
       AND operation.state = 'running'
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING MESSAGE = 'import_heartbeat_operation_state_conflict';
    END IF;
    RETURN NEXT package_row;
    RETURN;
END;
$$;


ALTER FUNCTION kb_control.heartbeat_import_package(p_space_ref uuid, p_import_package_ref uuid, p_expected_revision bigint, p_processing_claim_ref uuid, p_processing_claim_expires_at timestamp with time zone) OWNER TO kb_control_owner;

--
-- Name: list_governed_content_targets_v1(uuid, text, text, timestamp with time zone); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.list_governed_content_targets_v1(p_space_ref uuid, p_trigger_object_kind text, p_trigger_object_ref text, p_observed_at timestamp with time zone) RETURNS TABLE(target_kind text, target_ref text)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
    scope_ref uuid;
BEGIN
    IF p_trigger_object_kind IS NULL OR p_trigger_object_kind NOT IN
       ('space','source_version','source_lineage','knowledge_version')
       OR p_trigger_object_ref IS NULL OR p_observed_at IS NULL OR NOT pg_catalog.isfinite(p_observed_at) THEN
        RAISE EXCEPTION USING MESSAGE='governed_content_scope_invalid';
    END IF;
    scope_ref:=p_trigger_object_ref::uuid;
    IF scope_ref::text<>p_trigger_object_ref
       OR pg_catalog.get_byte(pg_catalog.uuid_send(scope_ref),6)>>4<>7
       OR pg_catalog.get_byte(pg_catalog.uuid_send(scope_ref),8)>>6<>2
       OR (p_trigger_object_kind='space' AND scope_ref<>p_space_ref) THEN
        RAISE EXCEPTION USING MESSAGE='governed_content_scope_invalid';
    END IF;
    -- 与导入/构建领取及治理义务运行态使用同一行锁；不产生另一份锁或通过记录。
    PERFORM 1 FROM kb_control.space_registry AS registry WHERE registry.space_ref=p_space_ref FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='governed_content_space_missing'; END IF;
    PERFORM pg_catalog.set_config('kb_control.space_ref',p_space_ref::text,true);
    -- FK 正常时该分支不可达；仍将缺失尝试/版本作为完整性失败，而不是可删的“非合法引用”。
    IF EXISTS (
        SELECT 1 FROM kb_catalog.read_deletion_content_references_v1(p_space_ref) AS reference
        LEFT JOIN kb_control.build_attempt AS attempt
          ON (attempt.space_ref,attempt.attempt_ref,attempt.knowledge_version_ref)
             =(p_space_ref,reference.attempt_ref,reference.knowledge_version_ref)
        LEFT JOIN kb_control.knowledge_version AS version
          ON (version.space_ref,version.knowledge_version_ref)=(p_space_ref,reference.knowledge_version_ref)
        WHERE reference.attempt_ref IS NOT NULL
          AND (attempt.attempt_ref IS NULL OR version.knowledge_version_ref IS NULL)
    ) THEN RAISE EXCEPTION USING MESSAGE='governed_content_control_reference_missing'; END IF;
    RETURN QUERY
    WITH content_refs AS MATERIALIZED (
        SELECT reference.*,
               CASE p_trigger_object_kind
                 WHEN 'space' THEN true
                 WHEN 'source_version' THEN reference.source_version_ref=scope_ref
                 WHEN 'source_lineage' THEN reference.source_ref=scope_ref
                 WHEN 'knowledge_version' THEN reference.knowledge_version_ref=scope_ref
               END IS TRUE AS selected,
               reference.package_state='accepted' AND (
                   reference.source_access_state='readable' OR (
                       reference.source_access_state='recycled' AND reference.source_purge_after>p_observed_at
                   )
                 )
                 AND (reference.rights_expires_at IS NULL OR reference.rights_expires_at>p_observed_at)
                 AND (reference.attempt_ref IS NULL OR (
                     version.state IN ('ready','active','inactive') AND attempt.state='succeeded'
                     AND version.accepted_attempt_ref=reference.attempt_ref
                 )) IS TRUE AS legally_retained
          FROM kb_catalog.read_deletion_content_references_v1(p_space_ref) AS reference
          LEFT JOIN kb_control.knowledge_version AS version
            ON version.space_ref=p_space_ref AND version.knowledge_version_ref=reference.knowledge_version_ref
          LEFT JOIN kb_control.build_attempt AS attempt
            ON attempt.space_ref=p_space_ref AND attempt.attempt_ref=reference.attempt_ref
           AND attempt.knowledge_version_ref=reference.knowledge_version_ref
    ), physical AS (
        SELECT reference.*,
               CASE WHEN reference.reference_kind='evidence_copy' THEN 'evidence_content' ELSE 'space_cas' END AS physical_kind,
               CASE WHEN reference.reference_kind='evidence_copy'
                    THEN reference.knowledge_version_ref::text||'|'||reference.attempt_ref::text||'|'||reference.content_object_ref
                    ELSE reference.content_object_ref END AS physical_ref
          FROM content_refs AS reference
    ), shared_content AS (
        SELECT physical.physical_kind,physical.physical_ref,physical.selected,physical.legally_retained,
               physical.reference_kind='source_cas' AS original_file FROM physical
    )
    SELECT CASE WHEN physical.physical_kind='evidence_content' THEN 'evidence_content'
                WHEN pg_catalog.bool_or(physical.original_file AND physical.selected) THEN 'source_cas'
                ELSE 'canonical_content' END,
           physical.physical_ref
      FROM shared_content AS physical
     GROUP BY physical.physical_kind,physical.physical_ref
    HAVING pg_catalog.bool_or(physical.selected)
       AND NOT pg_catalog.bool_or(NOT physical.selected AND physical.legally_retained)
       AND (physical.physical_kind='evidence_content' OR NOT kb_control.cas_publication_protected_v1(
           p_space_ref,pg_catalog.decode(pg_catalog.substr(physical.physical_ref,8),'hex')))
     ORDER BY 1,2;
END;
$$;


ALTER FUNCTION kb_control.list_governed_content_targets_v1(p_space_ref uuid, p_trigger_object_kind text, p_trigger_object_ref text, p_observed_at timestamp with time zone) OWNER TO kb_control_owner;

--
-- Name: list_governed_deletion_targets_v1(uuid, text, text, timestamp with time zone); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.list_governed_deletion_targets_v1(p_space_ref uuid, p_trigger_object_kind text, p_trigger_object_ref text, p_observed_at timestamp with time zone) RETURNS TABLE(target_kind text, target_ref text)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
    -- 元数据删除目标由目录所有者枚举；正文删除目标由引用感知选择器判定。
    RETURN QUERY SELECT item.target_kind,item.target_ref
      FROM kb_catalog.process_catalog_deletion_v1(
        'list_metadata_targets',p_space_ref,p_trigger_object_kind,p_trigger_object_ref,
        NULL::uuid,NULL::uuid,NULL::text,NULL::text) AS item;
    IF p_trigger_object_kind IN ('space','source_version','source_lineage','knowledge_version') THEN
        RETURN QUERY SELECT item.target_kind,item.target_ref
          FROM kb_control.list_governed_content_targets_v1(
            p_space_ref,p_trigger_object_kind,p_trigger_object_ref,p_observed_at) AS item;
    END IF;
END;
$$;


ALTER FUNCTION kb_control.list_governed_deletion_targets_v1(p_space_ref uuid, p_trigger_object_kind text, p_trigger_object_ref text, p_observed_at timestamp with time zone) OWNER TO kb_control_owner;

--
-- Name: local_deletion_context_v1(kb_control.outbox); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.local_deletion_context_v1(p_task kb_control.outbox) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
    obligation kb_control.deletion_obligation%ROWTYPE;
    attempt kb_control.build_attempt%ROWTYPE;
    version kb_control.knowledge_version%ROWTYPE;
    selected_attempt uuid;
    selected_version uuid;
    identities jsonb;
    prior_space text;
    result jsonb;
    revoke_task kb_control.outbox%ROWTYPE;
BEGIN
    IF NOT (p_task.task_type='kb-deletion-once' OR (p_task.task_type='kb-qdrant-control-once' AND p_task.payload->>'action_code'='collection_delete' AND p_task.payload->>'target_kind'='qdrant_collection')) OR p_task.state <> 'running'
       OR p_task.space_ref IS NULL
       OR p_task.payload ->> 'target_kind' NOT IN ('build_workspace','evidence_content','snapshot_staging','cache','writer_credential','task_workspace','canonical_content','qdrant_collection') THEN
        RAISE EXCEPTION USING MESSAGE='local_deletion_task_invalid';
    END IF;
    SELECT row.* INTO STRICT obligation FROM kb_control.deletion_obligation AS row
     WHERE row.outbox_ref=p_task.outbox_ref AND row.state='running'
       AND row.obligation_ref=(p_task.payload->>'obligation_ref')::uuid
       AND row.space_ref=p_task.space_ref
       AND row.space_ref=(p_task.payload->>'space_ref')::uuid
       AND row.created_operation_ref=p_task.operation_ref
       AND row.target_kind=p_task.payload->>'target_kind'
       AND row.target_ref=p_task.payload->>'target_ref'
       AND row.due_at=(p_task.payload->>'due_at')::timestamptz;
    IF (SELECT pg_catalog.count(*) FROM kb_control.deletion_obligation AS row
         WHERE row.space_ref=obligation.space_ref AND row.target_kind=obligation.target_kind
           AND row.target_ref=obligation.target_ref AND row.state<>'succeeded'
           AND row.trigger_object_kind=obligation.trigger_object_kind AND row.trigger_object_ref=obligation.trigger_object_ref)<>1 THEN
        RAISE EXCEPTION USING MESSAGE='local_deletion_obligation_ambiguous';
    END IF;
    IF obligation.target_kind IN ('build_workspace','snapshot_staging','cache','writer_credential','task_workspace','canonical_content','qdrant_collection') THEN
        selected_attempt:=obligation.trigger_object_ref::uuid;
        IF obligation.target_kind NOT IN ('writer_credential','canonical_content','qdrant_collection') AND obligation.target_ref <> selected_attempt::text THEN
            RAISE EXCEPTION USING MESSAGE='local_deletion_attempt_target_invalid';
        END IF;
        IF obligation.trigger_object_kind<>'build_attempt' OR obligation.trigger_object_ref<>selected_attempt::text THEN
            RAISE EXCEPTION USING MESSAGE='local_deletion_attempt_scope_invalid';
        END IF;
    ELSE
        prior_space:=pg_catalog.current_setting('kb_control.space_ref',true);
        PERFORM pg_catalog.set_config('kb_control.space_ref',p_task.space_ref::text,true);
        SELECT pg_catalog.jsonb_agg(identity) INTO identities FROM (
            SELECT DISTINCT pg_catalog.jsonb_build_object(
                'attempt_ref',record->>'attempt_ref','knowledge_version_ref',record->>'knowledge_version_ref'
            ) AS identity FROM kb_catalog.query_evidence_metadata_v1
             WHERE space_ref=p_task.space_ref AND record_kind='evidence_unit'
               AND record->>'content_object_ref'=obligation.target_ref
               AND (obligation.trigger_object_kind<>'build_attempt' OR record->>'attempt_ref'=obligation.trigger_object_ref)
               AND (obligation.trigger_object_kind<>'knowledge_version' OR record->>'knowledge_version_ref'=obligation.trigger_object_ref)
        ) AS found;
        PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(prior_space,''),true);
        IF identities IS NULL OR pg_catalog.jsonb_array_length(identities)<>1 THEN
            RAISE EXCEPTION USING MESSAGE='local_deletion_evidence_identity_ambiguous';
        END IF;
        selected_attempt:=(identities#>>'{0,attempt_ref}')::uuid;
        selected_version:=(identities#>>'{0,knowledge_version_ref}')::uuid;
        IF (obligation.trigger_object_kind='build_attempt' AND obligation.trigger_object_ref<>selected_attempt::text)
           OR (obligation.trigger_object_kind='knowledge_version' AND obligation.trigger_object_ref<>selected_version::text) THEN
            RAISE EXCEPTION USING MESSAGE='local_deletion_evidence_scope_invalid';
        END IF;
    END IF;
    SELECT row.* INTO STRICT attempt FROM kb_control.build_attempt AS row
     WHERE row.space_ref=p_task.space_ref AND row.attempt_ref=selected_attempt;
    SELECT row.* INTO STRICT version FROM kb_control.knowledge_version AS row
     WHERE row.space_ref=p_task.space_ref AND row.knowledge_version_ref=attempt.knowledge_version_ref;
    IF attempt.state NOT IN ('revoking','succeeded','failed','canceled','orphaned')
       OR (selected_version IS NOT NULL AND selected_version<>version.knowledge_version_ref)
       OR (obligation.target_kind IN ('evidence_content','canonical_content','qdrant_collection') AND version.accepted_attempt_ref IS NOT NULL AND
           (version.accepted_attempt_ref<>attempt.attempt_ref OR version.state NOT IN ('deleting','deleted'))) THEN
        RAISE EXCEPTION USING MESSAGE='local_deletion_live_attempt_protected';
    END IF;
    SELECT task.* INTO STRICT revoke_task FROM kb_control.outbox AS task
     WHERE task.space_ref=attempt.space_ref AND task.task_type='kb-qdrant-control-once'
       AND task.payload->>'action_code'='writer_credential_revoke'
       AND task.payload->>'attempt_ref'=attempt.attempt_ref::text AND task.state='succeeded'
       AND task.payload->>'writer_credential_ref'=attempt.writer_credential_ref::text
       AND task.payload#>>'{server_verified_result,writer_credential_ref}'=attempt.writer_credential_ref::text
       AND task.payload#>>'{server_verified_result,attempt_ref}'=attempt.attempt_ref::text
       AND task.payload#>>'{server_verified_result,collection_ref}'=attempt.collection_ref
       AND task.payload#>'{server_verified_result,requested_postcondition_matches}'='true'::jsonb
       AND task.payload#>'{server_verified_result,writer_credential_negative_probe_verified}'='true'::jsonb
       AND task.external_result_digest IS NOT NULL;
    IF obligation.target_kind='writer_credential' AND obligation.target_ref<>attempt.writer_credential_ref::text THEN
        RAISE EXCEPTION USING MESSAGE='local_deletion_writer_identity_invalid';
    END IF;
    IF obligation.target_kind='canonical_content' AND (obligation.target_ref<>version.knowledge_version_ref::text OR version.accepted_attempt_ref IS NOT NULL OR version.state NOT IN ('building','failed') OR attempt.state NOT IN ('revoking','failed','orphaned') OR p_task.payload->>'terminal_reason_code' IS NULL OR p_task.payload->>'terminal_reason_code'='successful_index_finalization') THEN
        RAISE EXCEPTION USING MESSAGE='build_canonical_deletion_identity_invalid';
    END IF;
    IF obligation.target_kind='qdrant_collection' AND (obligation.target_ref<>attempt.collection_ref OR p_task.payload->>'collection_ref' IS DISTINCT FROM attempt.collection_ref) THEN
        RAISE EXCEPTION USING MESSAGE='build_collection_deletion_identity_invalid';
    END IF;
    result:=pg_catalog.jsonb_build_object(
        'schema_version',1,'space_ref',p_task.space_ref,'obligation_ref',obligation.obligation_ref,
        'build_operation_ref',attempt.created_operation_ref,'knowledge_version_ref',version.knowledge_version_ref,
        'attempt_ref',attempt.attempt_ref,'accepted_attempt_ref',version.accepted_attempt_ref,
        'version_state',version.state,'attempt_state',attempt.state,
        'target_kind',obligation.target_kind,'target_ref',obligation.target_ref,
        'writer_credential_ref',attempt.writer_credential_ref,
        'writer_revoke_outbox_ref',revoke_task.outbox_ref,
        'writer_revoke_result_digest','sha256:'||pg_catalog.encode(revoke_task.external_result_digest,'hex')
    );
    IF p_task.payload ? 'server_context' AND
       ((p_task.payload->'server_context')-'attempt_state'-'version_state'-'accepted_attempt_ref')
       IS DISTINCT FROM (result-'attempt_state'-'version_state'-'accepted_attempt_ref') THEN
        RAISE EXCEPTION USING MESSAGE='local_deletion_context_changed';
    END IF;
    -- 仍用原输入身份；生命周期可单向前进，但必须已通过上面的当前状态保护。
    RETURN COALESCE(p_task.payload->'server_context',result);
END;
$$;


ALTER FUNCTION kb_control.local_deletion_context_v1(p_task kb_control.outbox) OWNER TO kb_control_owner;

--
-- Name: postgres_deletion_files_v1(oid[]); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.postgres_deletion_files_v1(p_relations oid[]) RETURNS text[]
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $_$
DECLARE
    result text[];
BEGIN
    IF CURRENT_USER <> 'kb_control_owner' OR p_relations IS NULL OR cardinality(p_relations) = 0
       OR EXISTS (SELECT 1 FROM unnest(p_relations) AS requested(oid)
           LEFT JOIN pg_catalog.pg_class AS c ON c.oid=requested.oid
           LEFT JOIN pg_catalog.pg_namespace AS n ON n.oid=c.relnamespace
           WHERE c.oid IS NULL OR c.relkind <> 'r' OR n.nspname NOT IN ('kb_catalog','kb_control')) THEN
        RAISE EXCEPTION USING MESSAGE='postgres_deletion_relation_invalid';
    END IF;
    WITH main AS (
        SELECT c.oid,c.reltoastrelid FROM pg_catalog.pg_class AS c WHERE c.oid=ANY(p_relations)
    ), heaps AS (
        SELECT oid FROM main UNION SELECT reltoastrelid FROM main WHERE reltoastrelid<>0
    ), members AS (
        SELECT oid FROM heaps UNION SELECT i.indexrelid FROM pg_catalog.pg_index AS i JOIN heaps h ON h.oid=i.indrelid
    ), prefixes AS (
        SELECT pg_catalog.pg_relation_filepath(oid) AS path FROM members
    ), locations AS (
        SELECT pg_catalog.regexp_replace(path,'/[^/]+$','') AS directory,
               pg_catalog.regexp_replace(path,'^.*/','') AS prefix FROM prefixes WHERE path IS NOT NULL
    ), directories AS (
        SELECT DISTINCT directory FROM locations
    ), files AS MATERIALIZED (
        SELECT d.directory,f.name FROM directories d CROSS JOIN LATERAL pg_catalog.pg_ls_dir(d.directory) AS f(name)
    )
    SELECT array_agg(DISTINCT f.directory||'/'||f.name ORDER BY f.directory||'/'||f.name) INTO result
      FROM files f JOIN locations l ON f.directory=l.directory
     WHERE f.name ~ ('^'||l.prefix||'(_fsm|_vm|_init)?(\.[0-9]+)?$');
    RETURN COALESCE(result,ARRAY[]::text[]);
END;
$_$;


ALTER FUNCTION kb_control.postgres_deletion_files_v1(p_relations oid[]) OWNER TO kb_control_owner;

--
-- Name: preserve_build_request_identity_v1(); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.preserve_build_request_identity_v1() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
    IF (TG_OP='INSERT' AND NEW.build_governance_snapshot IS NOT NULL) OR (TG_OP='UPDATE'
       AND NEW.build_governance_snapshot IS DISTINCT FROM OLD.build_governance_snapshot AND (
        OLD.build_governance_snapshot IS NOT NULL OR OLD.state<>'accepted'
        OR OLD.command_type<>'knowledge_version.build.v1'
        OR pg_catalog.jsonb_typeof(NEW.build_governance_snapshot) IS DISTINCT FROM 'object'
    )) THEN
        RAISE EXCEPTION USING MESSAGE='build_governance_snapshot_immutable';
    END IF;
    IF TG_OP = 'UPDATE' AND (
        NEW.build_request_canonical_bytes IS DISTINCT FROM OLD.build_request_canonical_bytes
        OR (OLD.build_request_canonical_bytes IS NOT NULL AND (
            NEW.request_digest IS DISTINCT FROM OLD.request_digest
            OR NEW.caller_uid IS DISTINCT FROM OLD.caller_uid
            OR NEW.command_type IS DISTINCT FROM OLD.command_type
            OR NEW.space_ref IS DISTINCT FROM OLD.space_ref
            OR NEW.operation_ref IS DISTINCT FROM OLD.operation_ref
        ))
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'build_request_identity_immutable';
    END IF;
    IF TG_OP = 'INSERT' AND NEW.command_type = 'knowledge_version.build.v1'
       AND NEW.build_request_canonical_bytes IS NULL THEN
        RAISE EXCEPTION USING MESSAGE = 'build_governance_review_missing';
    END IF;
    RETURN NEW;
END;
$$;


ALTER FUNCTION kb_control.preserve_build_request_identity_v1() OWNER TO kb_control_owner;

--
-- Name: preserve_postgres_retirement_identity_v1(); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.preserve_postgres_retirement_identity_v1() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
    IF (TG_OP='INSERT' AND NEW.postgres_retirement_wal_file IS NOT NULL)
       OR (TG_OP='UPDATE' AND OLD.postgres_retirement_wal_file IS NOT NULL
           AND NEW.postgres_retirement_wal_file IS DISTINCT FROM OLD.postgres_retirement_wal_file) THEN
        RAISE EXCEPTION USING MESSAGE='postgres_retirement_identity_immutable';
    END IF;
    RETURN NEW;
END;
$$;


ALTER FUNCTION kb_control.preserve_postgres_retirement_identity_v1() OWNER TO kb_control_owner;

--
