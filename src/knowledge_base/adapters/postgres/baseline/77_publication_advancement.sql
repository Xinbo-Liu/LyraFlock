-- 接续只消费已确认父发布；领取、停止与子操作受理在数据库内串行化。
SET LOCAL ROLE kb_control_owner;
CREATE FUNCTION kb_control.reusable_publication_candidate_v1(p_snapshot jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE candidate record; selected jsonb; previous jsonb;
BEGIN
    IF p_snapshot->'blockers'<>'[]'::jsonb OR EXISTS(SELECT 1 FROM jsonb_array_elements(p_snapshot->'sources') source
        WHERE (source->>'pending_use')::boolean) THEN RETURN NULL; END IF;
    SELECT jsonb_agg(jsonb_build_array(source->'source_ref',source->'source_version_ref',source->'scope_digest',
        source->'conflict_group_ref') ORDER BY source->>'source_version_ref') INTO selected
      FROM jsonb_array_elements(p_snapshot->'sources') source;
    FOR candidate IN SELECT run.publication_ref,run.snapshot,version.knowledge_version_ref,version.state_revision,
          version.created_operation_ref FROM kb_control.space_publication run
        JOIN kb_control.knowledge_version version ON version.space_ref=run.space_ref
          AND version.knowledge_version_ref=run.candidate_version_ref
        JOIN kb_control.operation operation ON operation.operation_ref=version.created_operation_ref AND operation.state='succeeded'
        WHERE run.space_ref=(p_snapshot->>'space_ref')::uuid AND version.state='ready'
          AND run.snapshot->'rule_revision'=p_snapshot->'rule_revision'
          AND run.snapshot->'active_knowledge_version_ref'=p_snapshot->'active_knowledge_version_ref'
        ORDER BY version.created_at DESC,version.knowledge_version_ref DESC
    LOOP
        SELECT jsonb_agg(jsonb_build_array(source->'source_ref',source->'source_version_ref',source->'scope_digest',
            source->'conflict_group_ref') ORDER BY source->>'source_version_ref') INTO previous
          FROM jsonb_array_elements(candidate.snapshot->'sources') source;
        IF selected IS DISTINCT FROM previous THEN CONTINUE; END IF;
        BEGIN
            -- 原流程的权利确认仍须有效；不能只凭成员数量相等复用其他权限下的候选。
            PERFORM kb_control.require_publication_snapshot_v1(candidate.publication_ref);
            PERFORM kb_control.read_build_governance_v1(candidate.created_operation_ref,statement_timestamp());
        EXCEPTION WHEN SQLSTATE 'P0001' THEN
            IF SQLERRM IN ('publication_snapshot_changed','build_selected_source_changed','build_governance_snapshot_missing')
            THEN CONTINUE; END IF;
            RAISE;
        END;
        RETURN jsonb_build_object('knowledge_version_ref',candidate.knowledge_version_ref,
            'build_operation_ref',candidate.created_operation_ref,'state_revision',candidate.state_revision::text);
    END LOOP;
    RETURN NULL;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.reusable_publication_candidate_v1(jsonb) FROM PUBLIC;

-- 子操作的真实提交只使原发布到期。正在推进的租约不被夺取，遗漏通知由周期领取恢复。
CREATE FUNCTION kb_control.signal_publication_step_v1(p_child uuid) RETURNS void
LANGUAGE plpgsql SET search_path TO '' AS $$
BEGIN
    WITH ready AS (
        SELECT run.publication_ref FROM kb_control.publication_step step
        JOIN kb_control.space_publication run USING(publication_ref)
        WHERE step.operation_ref=p_child AND step.confirmation_revision=run.confirmation_revision
          AND run.completed_at IS NULL AND run.phase NOT IN ('blocked','awaiting_confirmation')
        FOR NO KEY UPDATE OF run SKIP LOCKED
    )
    UPDATE kb_control.space_publication run SET next_attempt_at=clock_timestamp()
      FROM ready WHERE run.publication_ref=ready.publication_ref;
    IF FOUND THEN PERFORM pg_catalog.pg_notify('kb_file_work',''); END IF;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.signal_publication_step_v1(uuid) FROM PUBLIC;

CREATE FUNCTION kb_control.claim_publications_v1(p_lease uuid) RETURNS SETOF jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE item kb_control.space_publication%ROWTYPE;
BEGIN
    FOR item IN SELECT * FROM kb_control.space_publication WHERE completed_at IS NULL
        AND phase NOT IN ('blocked','awaiting_confirmation') AND next_attempt_at<=clock_timestamp()
        AND (lease_until IS NULL OR lease_until<=clock_timestamp())
        ORDER BY next_attempt_at,publication_ref LIMIT 1 FOR UPDATE SKIP LOCKED
    LOOP
        UPDATE kb_control.space_publication SET lease_ref=p_lease,lease_until=clock_timestamp()+interval '30 seconds'
          WHERE publication_ref=item.publication_ref;
        RETURN NEXT jsonb_build_object('publication',kb_control.publication_view_v1(item.publication_ref),
            'lease_ref',p_lease,'retry_requested',item.retry_requested) || (SELECT jsonb_build_object(
                'request_digest','sha256:'||encode(op.request_digest,'hex'),
                'rule_origin',CASE WHEN op.accepted_authority ? 'rule_operation_ref' THEN op.accepted_authority END,
                'access_revision',r.access_revision::text,'sync_pending',r.pending_access_revision IS NOT NULL)
                FROM kb_control.operation op JOIN kb_control.space_registry r USING(space_ref)
                WHERE op.operation_ref=item.publication_ref);
    END LOOP;
END;
$$;

CREATE FUNCTION kb_control.require_publication_lease_v1(p_ref uuid,p_lease uuid,p_revision bigint)
RETURNS kb_control.space_publication LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE run kb_control.space_publication%ROWTYPE;
BEGIN
    SELECT * INTO run FROM kb_control.space_publication WHERE publication_ref=p_ref FOR UPDATE;
    IF NOT FOUND OR p_lease IS NULL OR run.revision IS DISTINCT FROM p_revision
       OR run.lease_ref IS DISTINCT FROM p_lease
       OR run.lease_until<=clock_timestamp() OR run.completed_at IS NOT NULL
    THEN RAISE EXCEPTION USING MESSAGE='publication_lease_lost'; END IF;
    RETURN run;
END;
$$;

CREATE FUNCTION kb_control.checkpoint_publication_v1(p_ref uuid,p_lease uuid,p_revision bigint,p_phase text,
    p_blocker text,p_candidate uuid) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE run kb_control.space_publication%ROWTYPE; terminal boolean;
BEGIN
    run:=kb_control.require_publication_lease_v1(p_ref,p_lease,p_revision);
    -- 自动发布的确定性阻断释放空间，未收敛的子操作仍须完成撤权和清理。
    IF p_phase='blocked' AND EXISTS(SELECT 1 FROM kb_control.operation WHERE operation_ref=p_ref
                                     AND accepted_authority ? 'rule_operation_ref') THEN
        run.stop_requested:=true;
        p_phase:=CASE WHEN EXISTS(SELECT 1 FROM kb_control.publication_step s JOIN kb_control.operation o USING(operation_ref)
            WHERE s.publication_ref=p_ref AND (o.state IN ('accepted','running','result_unknown')
            OR (kb_control.operation_progress_v1(o.operation_ref)->>'needs_refresh')::boolean))
            THEN 'stopping' ELSE 'stopped' END;
    END IF;
    terminal:=p_phase IN ('published','stopped');
    IF p_phase='published' AND NOT kb_control.verify_publication_result_v1(p_ref,COALESCE(p_candidate,run.candidate_version_ref))
    THEN RAISE EXCEPTION USING MESSAGE='publication_result_mismatch'; END IF;
    IF p_phase='stopped' AND (NOT run.stop_requested OR EXISTS(
        SELECT 1 FROM kb_control.publication_step step JOIN kb_control.operation operation USING(operation_ref)
         WHERE step.publication_ref=p_ref AND (operation.state IN ('accepted','running','result_unknown')
             OR (kb_control.operation_progress_v1(operation.operation_ref)->>'needs_refresh')::boolean)))
    THEN RAISE EXCEPTION USING MESSAGE='publication_step_still_running'; END IF;
    UPDATE kb_control.space_publication SET phase=p_phase,blocker=p_blocker,stop_requested=run.stop_requested,
        candidate_version_ref=COALESCE(p_candidate,candidate_version_ref),
        revision=revision+CASE WHEN (phase,blocker,candidate_version_ref) IS DISTINCT FROM
                    (p_phase,p_blocker,COALESCE(p_candidate,candidate_version_ref)) THEN 1 ELSE 0 END,
        completed_at=CASE WHEN terminal THEN clock_timestamp() END,
        lease_ref=NULL,lease_until=NULL,next_attempt_at=clock_timestamp()+CASE
            -- 已封存且可启用的候选、已收敛的最新使用确认，可由同一轮领取下一步。
            WHEN p_blocker IS NULL AND NOT run.stop_requested AND (
                (p_phase='activating' AND p_candidate IS NOT NULL AND run.candidate_version_ref IS NULL)
                OR (p_phase='confirming_usage' AND (
                    SELECT latest.kind='usage' AND op.state='succeeded'
                        AND (kb_control.operation_progress_v1(op.operation_ref)->>'needs_refresh')::boolean IS FALSE
                    FROM (SELECT step.kind,step.operation_ref FROM kb_control.publication_step step
                        WHERE step.publication_ref=p_ref AND step.confirmation_revision=run.confirmation_revision
                        ORDER BY step.ordinal DESC,step.attempt DESC LIMIT 1) latest
                    JOIN kb_control.operation op USING(operation_ref))))
                THEN interval '0 seconds' ELSE interval '2 seconds' END
      WHERE publication_ref=p_ref;
    UPDATE kb_control.operation SET state=CASE WHEN terminal THEN 'succeeded' ELSE 'running' END,
        result_digest=CASE WHEN terminal THEN sha256(convert_to(p_phase,'UTF8')) END,
        completed_at=CASE WHEN terminal THEN clock_timestamp() END WHERE operation_ref=p_ref;
END;
$$;

CREATE FUNCTION kb_control.require_publication_snapshot_v1(p_ref uuid) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE run kb_control.space_publication%ROWTYPE; registry kb_control.space_registry%ROWTYPE; origin jsonb;
BEGIN
    SELECT * INTO STRICT run FROM kb_control.space_publication WHERE publication_ref=p_ref;
    SELECT * INTO STRICT registry FROM kb_control.space_registry WHERE space_ref=run.space_ref;
    PERFORM set_config('kb_control.space_ref',run.space_ref::text,true);
    SELECT o.accepted_authority INTO origin FROM kb_control.operation o WHERE operation_ref=p_ref;
    IF origin ? 'rule_operation_ref' AND (SELECT count(*) FROM kb_control.rule_publication_versions_v1(run.space_ref,
        (origin->>'rule_operation_ref')::uuid,ARRAY(SELECT jsonb_array_elements_text(origin->'upload_operation_refs')::uuid),
        p_ref))<>jsonb_array_length(origin->'upload_operation_refs') THEN RAISE EXCEPTION USING MESSAGE='publication_rule_no_longer_applies'; END IF;
    IF registry.state<>'active' OR registry.usage_rule_revision::text IS DISTINCT FROM run.snapshot->>'rule_revision'
       OR to_jsonb(registry.active_knowledge_version_ref) IS DISTINCT FROM NULLIF(run.snapshot->'active_knowledge_version_ref','null'::jsonb)
    THEN RAISE EXCEPTION USING MESSAGE='publication_snapshot_changed'; END IF;
    IF EXISTS(
        WITH versions AS MATERIALIZED (
            SELECT * FROM kb_catalog.publication_sources_v1(run.space_ref,ARRAY(
                SELECT (item->>'source_version_ref')::uuid FROM jsonb_array_elements(run.snapshot->'sources') item))
        ) SELECT 1 FROM jsonb_array_elements(run.snapshot->'sources') source
          LEFT JOIN versions version ON version.source_version_ref=(source->>'source_version_ref')::uuid
         WHERE version.metadata IS NULL OR version.metadata->>'scope_digest'
              IS DISTINCT FROM source->>'scope_digest'
           OR ((version.metadata->>'rights_expires_at')::timestamptz<=statement_timestamp())
           OR (NOT (source->>'pending_use')::boolean AND version.metadata->>'rights_digest' IS DISTINCT FROM source->>'rights_digest')
           OR ((source->>'pending_use')::boolean AND version.metadata->>'confirmation_ref' IS NOT NULL
               AND NOT EXISTS(SELECT 1 FROM kb_control.publication_step WHERE publication_ref=p_ref AND kind='usage'
                               AND operation_ref=(version.metadata->>'confirmation_ref')::uuid))
    ) THEN RAISE EXCEPTION USING MESSAGE='publication_snapshot_changed'; END IF;
END;
$$;

CREATE FUNCTION kb_control.publication_remaining_usage_v1(p_ref uuid,p_lease uuid,p_revision bigint) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE run kb_control.space_publication%ROWTYPE; result jsonb;
BEGIN
    run:=kb_control.require_publication_lease_v1(p_ref,p_lease,p_revision);
    PERFORM kb_control.require_publication_snapshot_v1(p_ref);
    WITH versions AS MATERIALIZED (
        SELECT * FROM kb_catalog.publication_sources_v1(run.space_ref,ARRAY(
            SELECT (item->>'source_version_ref')::uuid FROM jsonb_array_elements(run.snapshot->'sources') item))
    ) SELECT COALESCE(jsonb_agg(source->'source_version_ref' ORDER BY source->>'source_version_ref'),'[]'::jsonb) INTO result
      FROM jsonb_array_elements(run.snapshot->'sources') source
      JOIN versions version ON version.source_version_ref=(source->>'source_version_ref')::uuid
      WHERE (source->>'pending_use')::boolean AND version.metadata->>'confirmation_ref' IS NULL;
    RETURN result;
END;
$$;

CREATE FUNCTION kb_control.publication_frozen_exceptions_v1(p_ref uuid,p_lease uuid,p_revision bigint,p_versions uuid[])
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE run kb_control.space_publication%ROWTYPE; result jsonb;
BEGIN
    run:=kb_control.require_publication_lease_v1(p_ref,p_lease,p_revision);
    IF p_versions IS NULL OR cardinality(p_versions)>50 THEN RAISE EXCEPTION USING MESSAGE='publication_step_invalid'; END IF;
    IF EXISTS(SELECT 1 FROM jsonb_array_elements(run.snapshot#>'{selection,exceptions}') expected
       WHERE (expected->>'source_version_ref')::uuid=ANY(p_versions) AND NOT EXISTS(
        SELECT 1 FROM kb_control.publication_confirmation_exception frozen
         WHERE frozen.publication_ref=p_ref AND frozen.confirmation_revision=run.confirmation_revision
           AND frozen.source_version_ref::text=expected->>'source_version_ref'
           AND 'sha256:'||encode(frozen.terms_digest,'hex')=expected->>'terms_digest'))
    THEN RAISE EXCEPTION USING MESSAGE='publication_snapshot_changed'; END IF;
    SELECT jsonb_build_object('items',COALESCE(jsonb_agg(jsonb_build_object(
        'source_version_ref',frozen.source_version_ref,'exception_terms',frozen.terms)
        ORDER BY frozen.source_version_ref),'[]'::jsonb)) INTO result
      FROM kb_control.publication_confirmation_exception frozen
      JOIN jsonb_array_elements(run.snapshot#>'{selection,exceptions}') expected
        ON frozen.source_version_ref::text=expected->>'source_version_ref'
     WHERE frozen.publication_ref=p_ref AND frozen.confirmation_revision=run.confirmation_revision
       AND frozen.source_version_ref=ANY(p_versions);
    RETURN result;
END;
$$;

CREATE FUNCTION kb_control.prepare_publication_step_v1(p_ref uuid,p_lease uuid,p_revision bigint,p_kind text,p_request bytea)
RETURNS bytea LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE run kb_control.space_publication%ROWTYPE; last_step kb_control.publication_step%ROWTYPE; request jsonb;
    state text; ordinal integer; attempt integer; confirmed jsonb;
BEGIN
    run:=kb_control.require_publication_lease_v1(p_ref,p_lease,p_revision);
    IF run.stop_requested THEN RETURN NULL; END IF;
    PERFORM kb_control.require_publication_snapshot_v1(p_ref);
    SELECT * INTO last_step FROM kb_control.publication_step WHERE publication_ref=p_ref
      AND confirmation_revision=run.confirmation_revision
      ORDER BY ordinal DESC,attempt DESC LIMIT 1;
    SELECT operation.state INTO state FROM kb_control.operation operation WHERE operation.operation_ref=last_step.operation_ref;
    IF last_step.step_ref IS NOT NULL AND state IS NULL THEN RETURN last_step.request_canonical_bytes; END IF;
    IF state IN ('accepted','running','result_unknown') THEN RETURN NULL; END IF;
    SELECT COALESCE(max(step.ordinal)+1,0) INTO ordinal FROM kb_control.publication_step step WHERE publication_ref=p_ref;
    attempt:=1;
    IF state IN ('failed_retryable','failed_terminal') THEN
        ordinal:=last_step.ordinal; attempt:=last_step.attempt+1;
        IF NOT run.retry_requested OR p_kind<>last_step.kind
           OR (kb_control.operation_progress_v1(last_step.operation_ref)->>'needs_refresh')::boolean
        THEN RAISE EXCEPTION USING MESSAGE='publication_retry_unavailable'; END IF;
    END IF;
    request:=convert_from(p_request,'UTF8')::jsonb;
    IF kb_catalog.canonical_json_v1(request)<>p_request OR request->>'space_ref'<>run.space_ref::text
       OR request->>'command_type' IS DISTINCT FROM (CASE p_kind WHEN 'usage' THEN 'source.rights.confirm.v1'
            WHEN 'build' THEN 'knowledge_version.build.v1' WHEN 'activate' THEN 'knowledge_version.activate.v1' END)
       OR (request->>'operation_ref')::uuid=p_ref
    THEN RAISE EXCEPTION USING MESSAGE='publication_step_invalid'; END IF;
    IF p_kind='usage' THEN
        confirmed:=request#>'{payload,confirmations}';
        IF request#>>'{payload,expected_rule_revision}' IS DISTINCT FROM run.snapshot->>'rule_revision'
           OR jsonb_array_length(confirmed) NOT BETWEEN 1 AND 50
           OR EXISTS(SELECT 1 FROM jsonb_array_elements(confirmed) item WHERE NOT EXISTS(
                SELECT 1 FROM jsonb_array_elements(run.snapshot->'sources') source
                 WHERE source->>'source_version_ref'=item->>'source_version_ref' AND (source->>'pending_use')::boolean))
           OR EXISTS(SELECT 1 FROM jsonb_array_elements(confirmed) item
                JOIN jsonb_array_elements(run.snapshot#>'{selection,exceptions}') expected
                  ON expected->>'source_version_ref'=item->>'source_version_ref'
                WHERE NOT EXISTS(SELECT 1 FROM kb_control.publication_confirmation_exception frozen
                    WHERE frozen.publication_ref=p_ref AND frozen.confirmation_revision=run.confirmation_revision
                      AND frozen.source_version_ref::text=item->>'source_version_ref'
                      AND 'sha256:'||encode(frozen.terms_digest,'hex')=expected->>'terms_digest'
                      AND frozen.terms=item->'exception_terms'))
           OR EXISTS(SELECT 1 FROM jsonb_array_elements(confirmed) item
                WHERE NOT EXISTS(SELECT 1 FROM jsonb_array_elements(run.snapshot#>'{selection,exceptions}') expected
                                 WHERE expected->>'source_version_ref'=item->>'source_version_ref')
                  AND item->'exception_terms'<>'null'::jsonb)
        THEN RAISE EXCEPTION USING MESSAGE='publication_step_invalid'; END IF;
    ELSIF p_kind='build' THEN
        IF request#>>'{payload,build_scope}'<>'space' OR request#>'{payload,source_governance_review}' IS DISTINCT FROM
            (SELECT jsonb_agg(jsonb_build_object('source_version_ref',source->'source_version_ref',
                 'conflict_group_ref',source->'conflict_group_ref') ORDER BY source->>'source_version_ref')
              FROM jsonb_array_elements(run.snapshot->'sources') source)
        THEN RAISE EXCEPTION USING MESSAGE='publication_step_invalid'; END IF;
    ELSIF p_kind='activate' THEN
        IF run.candidate_version_ref IS NULL OR request#>>'{payload,knowledge_version_ref}'<>run.candidate_version_ref::text
           OR request#>'{payload,expected_active_knowledge_version_ref}' IS DISTINCT FROM run.snapshot->'active_knowledge_version_ref'
           OR (EXISTS(SELECT 1 FROM kb_control.operation WHERE operation_ref=p_ref AND accepted_authority ? 'rule_operation_ref')
               AND NOT EXISTS(SELECT 1 FROM kb_control.knowledge_version v JOIN kb_control.publication_step s
                   ON s.operation_ref=v.created_operation_ref JOIN kb_control.operation op USING(operation_ref)
                   WHERE v.space_ref=run.space_ref AND v.knowledge_version_ref=run.candidate_version_ref
                     AND s.publication_ref=p_ref AND s.confirmation_revision=run.confirmation_revision
                     AND s.kind='build' AND op.state='succeeded'))
           OR ((run.snapshot#>>'{policy,require_second_confirmation}')::boolean AND NOT run.activation_confirmed)
        THEN RAISE EXCEPTION USING MESSAGE='publication_step_invalid'; END IF;
    END IF;
    INSERT INTO kb_control.publication_step(publication_ref,kind,ordinal,attempt,confirmation_revision,operation_ref,request_canonical_bytes,request_digest)
      VALUES(p_ref,p_kind,ordinal,attempt,run.confirmation_revision,(request->>'operation_ref')::uuid,p_request,sha256(p_request));
    UPDATE kb_control.space_publication SET retry_requested=false WHERE publication_ref=p_ref;
    RETURN p_request;
END;
$$;

CREATE FUNCTION kb_control.lock_publication_child_v1(p_operation uuid,p_digest bytea,p_authority jsonb) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE step kb_control.publication_step%ROWTYPE; run kb_control.space_publication%ROWTYPE;
BEGIN
    SELECT * INTO step FROM kb_control.publication_step WHERE operation_ref=p_operation;
    IF NOT FOUND THEN
        IF p_authority ? 'rule_operation_ref' THEN RAISE EXCEPTION USING MESSAGE='management_access_denied'; END IF;
        RETURN;
    END IF;
    SELECT * INTO STRICT run FROM kb_control.space_publication WHERE publication_ref=step.publication_ref FOR UPDATE;
    IF p_authority ? 'rule_operation_ref' AND NOT EXISTS(SELECT 1 FROM kb_control.operation parent
        WHERE parent.operation_ref=run.publication_ref AND parent.accepted_authority=p_authority
        AND NOT parent.accepted_authority ? 'actor') THEN RAISE EXCEPTION USING MESSAGE='management_access_denied'; END IF;
    IF step.request_digest<>p_digest OR p_authority IS NULL OR NOT kb_control.current_operation_authority_allows_v1(
        run.publication_ref,(SELECT request_digest FROM kb_control.operation WHERE operation_ref=run.publication_ref),p_authority)
    THEN RAISE EXCEPTION USING MESSAGE='management_access_denied'; END IF;
    -- 原受理已存在时仅做幂等回读，停止不能推翻已经提交的业务事实。
    IF EXISTS(SELECT 1 FROM kb_control.operation WHERE operation_ref=p_operation) THEN RETURN; END IF;
    IF step.confirmation_revision<>run.confirmation_revision THEN RAISE EXCEPTION USING MESSAGE='publication_snapshot_changed'; END IF;
    IF run.stop_requested OR run.completed_at IS NOT NULL THEN RAISE EXCEPTION USING MESSAGE='publication_stopped'; END IF;
    PERFORM kb_control.require_publication_snapshot_v1(run.publication_ref);
END;
$$;

CREATE FUNCTION kb_control.publication_build_scope_matches_v1(p_operation uuid) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT EXISTS(SELECT 1 FROM kb_control.publication_step step JOIN kb_control.operation operation USING(operation_ref)
      JOIN kb_control.space_publication run ON run.publication_ref=step.publication_ref
      WHERE step.operation_ref=p_operation AND step.kind='build' AND step.request_digest=operation.request_digest
        AND operation.space_ref=run.space_ref AND operation.command_type='knowledge_version.build.v1');
$$;

CREATE FUNCTION kb_control.publication_members_match_v1(p_space uuid,p_candidate uuid,p_sources jsonb) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE members jsonb; expected jsonb;
BEGIN
    PERFORM set_config('kb_control.space_ref',p_space::text,true);
    SELECT jsonb_agg(jsonb_build_object('source_ref',member->'source_ref','source_version_ref',member->'source_version_ref')
                    ORDER BY member->>'source_version_ref') INTO members
      FROM kb_catalog.query_retrieval_metadata_v1 snapshot
        CROSS JOIN LATERAL jsonb_array_elements(snapshot.record->'source_items') member
     WHERE snapshot.space_ref=p_space AND snapshot.record_kind='freshness_snapshot'
       AND snapshot.record->>'knowledge_version_ref'=p_candidate::text;
    SELECT jsonb_agg(jsonb_build_object('source_ref',member->'source_ref','source_version_ref',member->'source_version_ref')
                    ORDER BY member->>'source_version_ref') INTO expected FROM jsonb_array_elements(p_sources) member;
    RETURN members IS NOT NULL AND members=expected;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.publication_members_match_v1(uuid,uuid,jsonb) FROM PUBLIC;

CREATE FUNCTION kb_control.verify_publication_result_v1(p_ref uuid,p_candidate uuid) RETURNS boolean
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE run kb_control.space_publication%ROWTYPE;
BEGIN
    SELECT * INTO run FROM kb_control.space_publication WHERE publication_ref=p_ref;
    IF NOT FOUND OR p_candidate IS NULL OR NOT EXISTS(SELECT 1 FROM kb_control.space_registry
        WHERE space_ref=run.space_ref AND active_knowledge_version_ref=p_candidate)
       OR NOT EXISTS(SELECT 1 FROM kb_control.publication_step step JOIN kb_control.operation operation USING(operation_ref)
           WHERE step.publication_ref=p_ref AND step.kind='activate' AND operation.state='succeeded') THEN RETURN false; END IF;
    RETURN kb_control.publication_members_match_v1(run.space_ref,p_candidate,run.snapshot->'sources');
END;
$$;

CREATE FUNCTION kb_control.read_publication_parent_v1(p_child uuid,p_digest bytea) RETURNS TABLE(operation_ref uuid,request_digest bytea)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT parent.operation_ref,parent.request_digest FROM kb_control.publication_step step
      JOIN kb_control.operation child ON child.operation_ref=step.operation_ref AND child.request_digest=step.request_digest
      JOIN kb_control.operation parent ON parent.operation_ref=step.publication_ref
      WHERE step.operation_ref=p_child AND step.request_digest=p_digest AND parent.command_type='space.publication.v1'
        AND child.space_ref=parent.space_ref
        AND (child.accepted_authority#>>'{actor,identity_source}',child.accepted_authority#>>'{actor,user_account_ref}',
             child.accepted_authority#>>'{actor,organization_context_ref}')=
            (parent.accepted_authority#>>'{actor,identity_source}',parent.accepted_authority#>>'{actor,user_account_ref}',
             parent.accepted_authority#>>'{actor,organization_context_ref}');
$$;

REVOKE ALL ON FUNCTION kb_control.claim_publications_v1(uuid),kb_control.require_publication_lease_v1(uuid,uuid,bigint),
    kb_control.checkpoint_publication_v1(uuid,uuid,bigint,text,text,uuid),kb_control.require_publication_snapshot_v1(uuid),
    kb_control.publication_remaining_usage_v1(uuid,uuid,bigint),kb_control.prepare_publication_step_v1(uuid,uuid,bigint,text,bytea),
    kb_control.publication_frozen_exceptions_v1(uuid,uuid,bigint,uuid[]),
    kb_control.lock_publication_child_v1(uuid,bytea,jsonb),kb_control.publication_build_scope_matches_v1(uuid),
    kb_control.verify_publication_result_v1(uuid,uuid),kb_control.read_publication_parent_v1(uuid,bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.claim_publications_v1(uuid),kb_control.require_publication_lease_v1(uuid,uuid,bigint),
    kb_control.checkpoint_publication_v1(uuid,uuid,bigint,text,text,uuid),kb_control.require_publication_snapshot_v1(uuid),
    kb_control.publication_remaining_usage_v1(uuid,uuid,bigint),kb_control.prepare_publication_step_v1(uuid,uuid,bigint,text,bytea),
    kb_control.publication_frozen_exceptions_v1(uuid,uuid,bigint,uuid[]),
    kb_control.verify_publication_result_v1(uuid,uuid),kb_control.read_publication_parent_v1(uuid,bytea) TO kb_control_service;
RESET ROLE;
