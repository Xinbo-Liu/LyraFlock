-- 推进导入包的处理状态，并检查空间内尚未完成的应用删除。
SET LOCAL ROLE kb_control_owner;

-- 终态写入、重新受理和重新领取核验同一份回执，包括空诊断数组。
CREATE FUNCTION kb_control.import_failure_digest_v1(request bytea, terminal_state text, reason text, details jsonb) RETURNS bytea
LANGUAGE sql IMMUTABLE STRICT SET search_path TO '' AS $$
    SELECT pg_catalog.sha256(request || pg_catalog.convert_to(
        '|operation_failure_v1|' || terminal_state || '|' || reason || '|' || details::text,'UTF8'));
$$;
ALTER FUNCTION kb_control.import_failure_digest_v1(bytea,text,text,jsonb) OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.import_failure_digest_v1(bytea,text,text,jsonb) FROM PUBLIC;

CREATE FUNCTION kb_control.advance_import_package(p_space_ref uuid, p_import_package_ref uuid, p_expected_revision bigint, p_processing_claim_ref uuid, p_next_stage text, p_processing_claim_expires_at timestamp with time zone, p_terminal_state text, p_failure_codes text[], p_failure_details jsonb DEFAULT '[]'::jsonb) RETURNS SETOF kb_catalog.import_package
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
    package_row kb_catalog.import_package%ROWTYPE;
    terminal_failure_code text;
    detail jsonb;
    manifest jsonb;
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
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='import_advance_space_missing'; END IF;
    SELECT * INTO package_row
      FROM kb_catalog.advance_import_package_processing(
          p_space_ref, p_import_package_ref, p_expected_revision, p_processing_claim_ref,
          p_next_stage, p_processing_claim_expires_at, p_terminal_state, p_failure_codes
      );
    IF NOT FOUND THEN
        RAISE EXCEPTION USING MESSAGE = 'import_advance_result_missing';
    END IF;
    IF p_failure_details IS NULL OR pg_catalog.jsonb_typeof(p_failure_details)<>'array'
       OR pg_catalog.jsonb_array_length(p_failure_details)>16
       OR pg_catalog.octet_length(p_failure_details::text)>65536
       OR (p_terminal_state IS NULL AND p_failure_details<>'[]'::jsonb) THEN
        RAISE EXCEPTION USING MESSAGE='import_failure_details_invalid';
    END IF;
    manifest:=pg_catalog.convert_from(package_row.manifest_canonical_bytes,'UTF8')::jsonb;
    FOR detail IN SELECT value FROM pg_catalog.jsonb_array_elements(p_failure_details) LOOP
        IF pg_catalog.jsonb_typeof(detail)<>'object'
           OR (SELECT pg_catalog.array_agg(key ORDER BY key) FROM pg_catalog.jsonb_object_keys(detail) key)
              IS DISTINCT FROM ARRAY['file','object_type','part','reason_code','stage']::text[]
           OR detail->>'stage' NOT IN ('classifying','parsing')
           OR detail->>'object_type' NOT IN ('pdf','docx','xlsx','embedded_workbook','document')
           OR detail->>'reason_code' !~ '^[a-z][a-z0-9_]{0,127}$'
           OR NOT COALESCE(detail->>'reason_code'=ANY(p_failure_codes),false)
           OR NOT EXISTS(SELECT 1 FROM pg_catalog.jsonb_array_elements(manifest->'objects') source
                          WHERE source->'relative_path'=detail->'file')
           OR pg_catalog.jsonb_typeof(detail->'file')<>'string'
           OR pg_catalog.length(detail->>'file') NOT BETWEEN 1 AND 1024
           OR (detail->'part'<>'null'::jsonb AND (
               pg_catalog.jsonb_typeof(detail->'part')<>'string'
               OR pg_catalog.length(detail->>'part') NOT BETWEEN 1 AND 1024
               OR detail->>'part' ~ '[:\\]|[[:cntrl:]]|(^|[!/])([.]{1,2})?([!/]|$)'
           ))
           OR EXISTS(SELECT 1 FROM pg_catalog.jsonb_each(detail) field
                     WHERE field.key<>'part' AND pg_catalog.jsonb_typeof(field.value)<>'string') THEN
            RAISE EXCEPTION USING MESSAGE='import_failure_detail_binding_invalid';
        END IF;
    END LOOP;
    IF p_terminal_state IS NULL THEN
        PERFORM 1
          FROM kb_control.operation AS operation
         WHERE operation.operation_ref = package_row.processing_operation_ref
           AND operation.space_ref = p_space_ref
           AND operation.command_type = 'import_package.accept.v1'
           AND operation.state = 'running'
         FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'import_advance_operation_state_conflict';
        END IF;
    ELSE
        terminal_failure_code := COALESCE(
            p_failure_codes[1],
            CASE p_terminal_state
                WHEN 'rejected' THEN 'import_rejected'
                WHEN 'failed_retryable' THEN 'import_failed_retryable'
                WHEN 'failed_terminal' THEN 'import_failed_terminal'
                WHEN 'canceled' THEN 'import_processing_canceled'
            END
        );
        UPDATE kb_control.operation AS operation
           SET state = CASE WHEN p_terminal_state = 'failed_retryable'
                            THEN 'failed_retryable' ELSE 'failed_terminal' END,
               result_digest = kb_control.import_failure_digest_v1(operation.request_digest,
                   CASE WHEN p_terminal_state='failed_retryable' THEN 'failed_retryable' ELSE 'failed_terminal' END,
                   terminal_failure_code,p_failure_details),
               failure_code = terminal_failure_code,
               import_diagnostics = p_failure_details,
               completed_at = pg_catalog.clock_timestamp()
         WHERE operation.operation_ref = package_row.terminal_operation_ref
           AND operation.space_ref = p_space_ref
           AND operation.command_type = 'import_package.accept.v1'
           AND operation.state = 'running';
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'import_terminal_operation_state_conflict';
        END IF;
        DELETE FROM kb_control.import_cleanup_wait WHERE operation_ref=package_row.terminal_operation_ref;
    END IF;
    RETURN NEXT package_row;
    RETURN;
END;
$$;


ALTER FUNCTION kb_control.advance_import_package(p_space_ref uuid, p_import_package_ref uuid, p_expected_revision bigint, p_processing_claim_ref uuid, p_next_stage text, p_processing_claim_expires_at timestamp with time zone, p_terminal_state text, p_failure_codes text[], p_failure_details jsonb) OWNER TO kb_control_owner;

--
-- Name: application_deletion_pending_v1(uuid); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.application_deletion_pending_v1(p_space_ref uuid) RETURNS boolean
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
    IF SESSION_USER NOT IN ('kb_query_reader','kb_control_service')
       OR (SESSION_USER='kb_query_reader' AND (
           pg_catalog.current_setting('transaction_read_only')<>'on'
           OR pg_catalog.current_setting('transaction_isolation')<>'repeatable read'
           OR pg_catalog.current_setting('kb_control.space_ref',true) IS DISTINCT FROM p_space_ref::text)) THEN
        RAISE EXCEPTION USING MESSAGE='application_deletion_pending_reader_forbidden';
    END IF;
    IF p_space_ref IS NULL OR NOT EXISTS(SELECT 1 FROM kb_control.space_registry WHERE space_ref=p_space_ref) THEN
        RAISE EXCEPTION USING MESSAGE='application_deletion_space_missing';
    END IF;
    RETURN EXISTS(SELECT 1 FROM kb_control.deletion_obligation AS own
                   WHERE own.space_ref=p_space_ref AND own.target_kind IN ('cache','grounded_answer')
                     -- 构建缓存由本地尝试清理，不是应用派生内容；不阻断已发布版本读取。
                     AND own.trigger_object_kind<>'build_attempt'
                     AND own.state<>'succeeded');
END;
$$;


ALTER FUNCTION kb_control.application_deletion_pending_v1(p_space_ref uuid) OWNER TO kb_control_owner;

--
