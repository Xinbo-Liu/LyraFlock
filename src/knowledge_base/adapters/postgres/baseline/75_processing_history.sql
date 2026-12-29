-- 阶段在真实业务状态变更的同一事务写入；outbox 继续使用其原记录。
SET LOCAL ROLE kb_control_owner;
CREATE TABLE kb_control.import_cleanup_wait (
    operation_ref uuid PRIMARY KEY REFERENCES kb_control.operation(operation_ref) ON DELETE CASCADE,
    object_digests text[] NOT NULL
);
ALTER TABLE kb_control.import_cleanup_wait ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.import_cleanup_wait FORCE ROW LEVEL SECURITY;
CREATE POLICY import_cleanup_wait_owner ON kb_control.import_cleanup_wait TO kb_control_owner USING (true) WITH CHECK (true);

CREATE TABLE kb_control.processing_stage (
    stage_ref uuid PRIMARY KEY DEFAULT pg_catalog.uuidv7(),
    operation_ref uuid NOT NULL REFERENCES kb_control.operation(operation_ref) ON DELETE CASCADE,
    kind text NOT NULL CHECK (kind IN ('import','build')),
    stage text NOT NULL,
    state text NOT NULL CHECK (state IN ('running','succeeded','failed','result_unknown','canceled')),
    attempt_ref uuid NOT NULL,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    completed_at timestamptz,
    heartbeat_at timestamptz,
    failure_code text,
    CHECK ((state='running')=(completed_at IS NULL))
);
CREATE UNIQUE INDEX processing_stage_open ON kb_control.processing_stage(operation_ref,kind,attempt_ref)
    WHERE completed_at IS NULL;
CREATE INDEX processing_preview_package ON kb_control.processing_stage(attempt_ref)
    WHERE kind='import' AND stage='preview_readability';
CREATE INDEX processing_stage_operation ON kb_control.processing_stage(operation_ref,stage_ref DESC);
ALTER TABLE kb_control.processing_stage ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.processing_stage FORCE ROW LEVEL SECURITY;
CREATE POLICY processing_stage_owner ON kb_control.processing_stage TO kb_control_owner USING (true) WITH CHECK (true);

CREATE FUNCTION kb_control.claim_import_preview_probe_v1()
RETURNS TABLE(operation_ref uuid,space_ref uuid,package_ref uuid,request_digest bytea)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    PERFORM pg_catalog.pg_advisory_xact_lock_shared(1230263115, 1112944691);
    IF kb_control.backup_member_freeze_active_v1() THEN RETURN; END IF;
    RETURN QUERY WITH candidate AS (
        SELECT stage.stage_ref FROM kb_control.processing_stage stage
         WHERE stage.kind='import' AND stage.stage='preview_readability' AND stage.state='running' AND stage.completed_at IS NULL
           AND (stage.heartbeat_at IS NULL OR stage.heartbeat_at < clock_timestamp()-interval '30 seconds')
         ORDER BY stage.heartbeat_at NULLS FIRST, stage.stage_ref LIMIT 1 FOR UPDATE SKIP LOCKED
    ), claimed AS (
        UPDATE kb_control.processing_stage stage SET heartbeat_at=clock_timestamp()
         FROM candidate WHERE stage.stage_ref=candidate.stage_ref RETURNING stage.operation_ref,stage.attempt_ref
    )
    SELECT op.operation_ref,op.space_ref,claimed.attempt_ref,op.request_digest FROM claimed
      JOIN kb_control.operation op ON op.operation_ref=claimed.operation_ref AND op.state='succeeded';
END;
$$;

CREATE FUNCTION kb_control.finish_import_preview_probe_v1(p_space uuid,p_package uuid,p_readable boolean,p_viewer jsonb DEFAULT NULL)
RETURNS timestamptz LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE stage_id uuid; first_read timestamptz; imported_at timestamptz;
BEGIN
    IF p_readable IS NULL THEN
        RETURN (SELECT s.completed_at FROM kb_control.processing_stage s JOIN kb_control.operation op
                  ON op.operation_ref=s.operation_ref AND op.space_ref=p_space
                 WHERE s.kind='import' AND s.stage='preview_readability' AND s.attempt_ref=p_package
                   AND s.state='succeeded' AND (p_viewer IS NULL OR op.accepted_authority=p_viewer));
    END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock_shared(1230263115, 1112944691);
    SELECT s.stage_ref, CASE WHEN s.state='succeeded' THEN s.completed_at END, op.completed_at
      INTO stage_id,first_read,imported_at FROM kb_control.processing_stage s JOIN kb_control.operation op
        ON (op.operation_ref,op.space_ref,op.state)=(s.operation_ref,p_space,'succeeded')
     WHERE s.kind='import' AND s.stage='preview_readability' AND s.attempt_ref=p_package
       AND (p_viewer IS NULL OR op.accepted_authority=p_viewer) FOR UPDATE OF s;
    IF stage_id IS NULL OR first_read IS NOT NULL THEN RETURN first_read; END IF;
    IF kb_control.backup_member_freeze_active_v1() THEN RETURN NULL; END IF;
    UPDATE kb_control.processing_stage SET state=CASE WHEN p_readable THEN 'succeeded' ELSE 'failed' END,
           started_at=imported_at, completed_at=clock_timestamp(),
           failure_code=CASE WHEN NOT p_readable THEN 'upload_access_revoked' END
     WHERE stage_ref=stage_id RETURNING completed_at INTO first_read;
    RETURN CASE WHEN p_readable THEN first_read END;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.claim_import_preview_probe_v1(),
    kb_control.finish_import_preview_probe_v1(uuid,uuid,boolean,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.claim_import_preview_probe_v1(),
    kb_control.finish_import_preview_probe_v1(uuid,uuid,boolean,jsonb) TO kb_control_service;

CREATE FUNCTION kb_control.record_import_processing_stage_v1() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE op uuid; claim uuid;
BEGIN
    op:=COALESCE(NEW.processing_operation_ref,NEW.terminal_operation_ref);
    claim:=NEW.processing_claim_ref;
    IF TG_OP='UPDATE' THEN
        IF (OLD.processing_stage,OLD.processing_claim_ref,OLD.state) IS DISTINCT FROM
           (NEW.processing_stage,NEW.processing_claim_ref,NEW.state) THEN
            UPDATE kb_control.processing_stage SET
                state=CASE WHEN NEW.state='processing' AND OLD.processing_claim_ref IS DISTINCT FROM NEW.processing_claim_ref
                           THEN 'result_unknown' WHEN NEW.state IN ('processing','accepted') THEN 'succeeded'
                           WHEN NEW.state='canceled' THEN 'canceled' ELSE 'failed' END,
                completed_at=COALESCE(NEW.finished_at,clock_timestamp()),
                failure_code=CASE WHEN NEW.state='processing' AND OLD.processing_claim_ref IS DISTINCT FROM NEW.processing_claim_ref
                    THEN 'import_attempt_superseded' ELSE NEW.terminal_failure_codes[1] END
              WHERE operation_ref=OLD.processing_operation_ref AND kind='import'
                AND attempt_ref=OLD.processing_claim_ref AND completed_at IS NULL;
        ELSE
            UPDATE kb_control.processing_stage SET heartbeat_at=NEW.processing_last_heartbeat_at
              WHERE operation_ref=op AND kind='import' AND attempt_ref=claim AND completed_at IS NULL;
            RETURN NEW;
        END IF;
    END IF;
    IF NEW.state='processing' THEN
        INSERT INTO kb_control.processing_stage(operation_ref,kind,stage,state,attempt_ref,heartbeat_at)
          VALUES(op,'import',NEW.processing_stage,'running',claim,NEW.processing_last_heartbeat_at);
    ELSIF NEW.state='accepted' AND OLD.state='processing' AND EXISTS (
        SELECT 1 FROM kb_control.operation WHERE operation_ref=op AND accepted_authority#>>'{actor,identity_source}'='workbench'
    ) THEN
        -- 与导入提交一起登记可读性观测，后续独立领取，不阻塞下一份文件。
        INSERT INTO kb_control.processing_stage(operation_ref,kind,stage,state,attempt_ref)
          VALUES(op,'import','preview_readability','running',NEW.import_package_ref);
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.record_import_processing_stage_v1() FROM PUBLIC;
-- 仅安装触发器时授予目录 owner 访问，服务账号没有写阶段历史的函数入口。
GRANT EXECUTE ON FUNCTION kb_control.record_import_processing_stage_v1() TO kb_catalog_owner;
SET LOCAL ROLE kb_catalog_owner;
CREATE TRIGGER import_processing_stage_history AFTER INSERT OR UPDATE ON kb_catalog.import_package
    FOR EACH ROW EXECUTE FUNCTION kb_control.record_import_processing_stage_v1();
SET LOCAL ROLE kb_control_owner;
REVOKE EXECUTE ON FUNCTION kb_control.record_import_processing_stage_v1() FROM kb_catalog_owner;

CREATE FUNCTION kb_control.record_build_processing_stage_v1() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE computation_reason text;
BEGIN
    IF TG_OP='UPDATE' THEN
        IF OLD.state=NEW.state THEN
            IF OLD.heartbeat_boottime_ns IS DISTINCT FROM NEW.heartbeat_boottime_ns THEN
                UPDATE kb_control.processing_stage SET heartbeat_at=clock_timestamp()
                  WHERE operation_ref=NEW.created_operation_ref AND kind='build'
                    AND attempt_ref=NEW.attempt_ref AND completed_at IS NULL;
            END IF;
            RETURN NEW;
        END IF;
        SELECT payload->>'terminal_reason_code' INTO computation_reason FROM kb_control.outbox
          WHERE operation_ref=NEW.created_operation_ref AND payload->>'attempt_ref'=NEW.attempt_ref::text
            AND payload->>'action_code'='writer_credential_revoke' LIMIT 1;
        -- 撤销写入凭据也可能由计算失败或取消触发，不能把进入清理直接写成计算成功。
        UPDATE kb_control.processing_stage SET
            state=CASE WHEN NEW.state='revoking' THEN CASE
                           WHEN computation_reason='successful_index_finalization' THEN 'succeeded'
                           WHEN computation_reason IS NULL THEN 'result_unknown' ELSE 'failed' END
                       WHEN NEW.state='succeeded' THEN 'succeeded'
                       WHEN NEW.state='canceled' THEN 'canceled' ELSE 'failed' END,
            completed_at=COALESCE(NEW.finished_at,clock_timestamp()),
            failure_code=COALESCE(NEW.failure_code,NULLIF(computation_reason,'successful_index_finalization'))
          WHERE operation_ref=NEW.created_operation_ref AND kind='build'
            AND attempt_ref=NEW.attempt_ref AND completed_at IS NULL;
        IF NEW.state NOT IN ('running','revoking') THEN
            UPDATE kb_control.processing_stage SET
                state=CASE WHEN computation_reason='successful_index_finalization' THEN 'succeeded'
                           WHEN NEW.state='canceled' THEN 'canceled' ELSE 'failed' END,
                failure_code=CASE WHEN computation_reason='successful_index_finalization' THEN NULL
                                  ELSE COALESCE(NEW.failure_code,computation_reason) END
              WHERE operation_ref=NEW.created_operation_ref AND attempt_ref=NEW.attempt_ref
                AND kind='build' AND stage='computation' AND state='result_unknown';
        END IF;
    END IF;
    IF NEW.state IN ('running','revoking') THEN
        INSERT INTO kb_control.processing_stage(operation_ref,kind,stage,state,attempt_ref)
          VALUES(NEW.created_operation_ref,'build',CASE NEW.state WHEN 'running' THEN 'computation'
                 ELSE 'cleanup_and_verification' END,'running',NEW.attempt_ref);
    END IF;
    RETURN NEW;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.record_build_processing_stage_v1() FROM PUBLIC;
CREATE TRIGGER build_processing_stage_history AFTER INSERT OR UPDATE ON kb_control.build_attempt
    FOR EACH ROW EXECUTE FUNCTION kb_control.record_build_processing_stage_v1();

CREATE FUNCTION kb_control.read_processing_stages_v1(p_operation uuid,p_authority jsonb,p_after uuid DEFAULT NULL)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE result jsonb; space uuid;
BEGIN
    SELECT space_ref INTO space FROM kb_control.operation WHERE operation_ref=p_operation;
    IF space IS NULL OR p_authority IS NULL OR NOT kb_control.management_operation_visible_v1(p_operation,p_authority)
    THEN RAISE EXCEPTION USING MESSAGE='management_access_denied'; END IF;
    PERFORM kb_control.require_management_access_context_v1(p_authority,space,'read',NULL);
    WITH stages AS (
        SELECT stage_ref,operation_ref,kind,stage,state,attempt_ref,
               dense_rank() OVER (PARTITION BY kind ORDER BY attempt_ref)::integer AS attempt_count,
               NULL::text AS target_kind,NULL::timestamptz AS queued_at,started_at,completed_at,heartbeat_at,
               NULL::timestamptz AS next_attempt_at,failure_code
          FROM kb_control.processing_stage WHERE operation_ref=p_operation
        UNION ALL
        SELECT task.outbox_ref,task.operation_ref,'outbox',COALESCE(task.payload->>'action_code',task.task_type),
               task.state,(task.payload->>'attempt_ref')::uuid,task.attempt_count,
               obligation.target_kind,task.created_at,(task.payload#>>'{reconciliation,claimed_at}')::timestamptz,
               task.completed_at,NULL::timestamptz,task.next_attempt_at,
               CASE WHEN task.state IN ('failed','result_unknown') THEN task.payload->>'terminal_reason_code' END
          FROM kb_control.outbox task
          LEFT JOIN kb_control.deletion_obligation obligation ON obligation.outbox_ref=task.outbox_ref
            AND obligation.created_operation_ref=task.operation_ref
          WHERE task.operation_ref=p_operation
    ), cleanup AS (
        SELECT target_kind,count(*) FILTER (WHERE state='pending') AS pending,
               count(*) FILTER (WHERE state='running') AS running,count(*) FILTER (WHERE state='succeeded') AS succeeded,
               count(*) FILTER (WHERE state='failed') AS failed,count(*) FILTER (WHERE state='result_unknown') AS result_unknown
        FROM stages WHERE target_kind IS NOT NULL GROUP BY target_kind
    ), page AS MATERIALIZED (
        SELECT * FROM stages WHERE p_after IS NULL OR stage_ref<p_after ORDER BY stage_ref DESC LIMIT 51
    ) SELECT jsonb_build_object(
        'items',COALESCE((SELECT jsonb_agg(to_jsonb(item) ORDER BY stage_ref DESC)
                          FROM (SELECT * FROM page ORDER BY stage_ref DESC LIMIT 50) item),'[]'::jsonb),
        'cleanup',COALESCE((SELECT jsonb_agg(to_jsonb(cleanup) ORDER BY target_kind) FROM cleanup),'[]'::jsonb),
        'next_after_ref',CASE WHEN (SELECT count(*) FROM page)>50 THEN
                          (SELECT stage_ref FROM page ORDER BY stage_ref DESC OFFSET 49 LIMIT 1) END,
        'observed_at',statement_timestamp()) INTO result;
    RETURN result;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.read_processing_stages_v1(uuid,jsonb,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_processing_stages_v1(uuid,jsonb,uuid) TO kb_control_service;

SET LOCAL ROLE kb_catalog_owner;
CREATE FUNCTION kb_catalog.processing_subjects_v1(p_space uuid,p_operation uuid,p_versions uuid[],p_sources uuid[])
RETURNS TABLE(source_ref uuid,source_label text) LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT source.source_ref,source.source_label FROM kb_catalog.source source WHERE source.space_ref=p_space
      AND (source.source_ref=ANY(p_sources) OR source.created_operation_ref=p_operation OR source.recycle_operation_ref=p_operation
        OR EXISTS(SELECT 1 FROM kb_catalog.source_version version JOIN kb_catalog.import_package package USING(space_ref,import_package_ref)
            WHERE version.space_ref=p_space AND version.source_ref=source.source_ref
              AND (version.source_version_ref=ANY(p_versions) OR version.rights_confirmation_operation_ref=p_operation
                OR package.processing_operation_ref=p_operation OR package.terminal_operation_ref=p_operation)))
    UNION
    SELECT (item->>'source_ref')::uuid,item->>'source_label' FROM kb_catalog.import_package package
      CROSS JOIN LATERAL jsonb_array_elements(convert_from(package.manifest_canonical_bytes,'UTF8')::jsonb->'sources') item
     WHERE package.space_ref=p_space AND (package.processing_operation_ref=p_operation OR package.terminal_operation_ref=p_operation);
$$;
REVOKE ALL ON FUNCTION kb_catalog.processing_subjects_v1(uuid,uuid,uuid[],uuid[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.processing_subjects_v1(uuid,uuid,uuid[],uuid[]) TO kb_control_owner;
SET LOCAL ROLE kb_control_owner;

CREATE FUNCTION kb_control.read_processing_page_v1(p_space uuid,p_authority jsonb,p_bucket text,
    p_command text DEFAULT NULL,p_source uuid DEFAULT NULL,p_after uuid DEFAULT NULL)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE result jsonb;
BEGIN
    IF p_authority IS NULL OR p_bucket NOT IN ('active','attention','history')
    THEN RAISE EXCEPTION USING MESSAGE='management_access_denied'; END IF;
    PERFORM kb_control.require_management_access_context_v1(p_authority,p_space,'read',NULL);
    PERFORM set_config('kb_control.space_ref',p_space::text,true);
    WITH visible AS MATERIALIZED (
        SELECT operation.*,kb_control.operation_progress_v1(operation.operation_ref,p_authority) progress
          FROM kb_control.operation operation WHERE operation.space_ref=p_space
            AND kb_control.management_operation_visible_v1(operation.operation_ref,p_authority)
            AND NOT EXISTS(SELECT 1 FROM kb_control.publication_step step WHERE step.operation_ref=operation.operation_ref)
            AND (p_command IS NULL OR operation.command_type=p_command)
            AND (p_after IS NULL OR operation.operation_ref<p_after)
    ), subjects AS MATERIALIZED (
        SELECT operation.*,
          COALESCE(names.source_refs,'{}'::uuid[]) source_refs,
          COALESCE(names.label,operation.command_type) label
        FROM visible operation
        LEFT JOIN LATERAL (
          SELECT array_agg(DISTINCT source_ref ORDER BY source_ref) source_refs,
                 string_agg(DISTINCT source_label,'、' ORDER BY source_label) label
            FROM kb_catalog.processing_subjects_v1(p_space,operation.operation_ref,
              ARRAY(SELECT (value->>'source_version_ref')::uuid FROM jsonb_array_elements(
                  convert_from(operation.build_request_canonical_bytes,'UTF8')::jsonb#>'{payload,source_governance_review}')),
              ARRAY(SELECT (value->>'source_ref')::uuid FROM kb_control.space_publication run,
                  LATERAL jsonb_array_elements(run.snapshot->'sources') WHERE run.publication_ref=operation.operation_ref
                UNION SELECT change.object_ref::uuid FROM kb_control.access_change change
                  WHERE change.operation_ref=operation.operation_ref AND change.object_kind='source'))
        ) names ON true
    ), page AS MATERIALIZED (
        SELECT operation_ref,space_ref,command_type,state,label,source_refs,accepted_at,completed_at,failure_code,progress,
            GREATEST(accepted_at,completed_at,
                (SELECT max(COALESCE(completed_at,started_at)) FROM kb_control.processing_stage stage
                    WHERE stage.operation_ref=subjects.operation_ref OR stage.operation_ref IN
                        (SELECT operation_ref FROM kb_control.publication_step WHERE publication_ref=subjects.operation_ref)),
                (SELECT max(COALESCE(task.completed_at,(task.payload#>>'{reconciliation,claimed_at}')::timestamptz,task.created_at))
                    FROM kb_control.outbox task WHERE task.operation_ref=subjects.operation_ref OR task.operation_ref IN
                        (SELECT operation_ref FROM kb_control.publication_step WHERE publication_ref=subjects.operation_ref)),
                (SELECT max(COALESCE(child.completed_at,child.accepted_at)) FROM kb_control.publication_step step
                    JOIN kb_control.operation child USING(operation_ref) WHERE step.publication_ref=subjects.operation_ref)
            ) last_progress_at
          FROM subjects WHERE (p_source IS NULL OR p_source=ANY(source_refs)) AND CASE p_bucket
            -- 定时重试暂不需要立即轮询，但仍是未结束的后台工作。
            WHEN 'active' THEN ((progress->>'needs_refresh')::boolean AND progress->>'phase'<>'completed')
                OR progress->>'phase'='waiting_maintenance'
            WHEN 'attention' THEN progress->>'next_action' IN ('inspect','reconcile','review','retry')
            ELSE state IN ('succeeded','failed_retryable','failed_terminal') END
          ORDER BY operation_ref DESC LIMIT 51
    ) SELECT jsonb_build_object(
        'items',COALESCE((SELECT jsonb_agg(to_jsonb(item) ORDER BY operation_ref DESC)
                          FROM (SELECT * FROM page ORDER BY operation_ref DESC LIMIT 50) item),'[]'::jsonb),
        'next_after_ref',CASE WHEN (SELECT count(*) FROM page)>50 THEN
                          (SELECT operation_ref FROM page ORDER BY operation_ref DESC OFFSET 49 LIMIT 1) END,
        'observed_at',statement_timestamp()) INTO result;
    RETURN result;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.read_processing_page_v1(uuid,jsonb,text,text,uuid,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_processing_page_v1(uuid,jsonb,text,text,uuid,uuid) TO kb_control_service;
