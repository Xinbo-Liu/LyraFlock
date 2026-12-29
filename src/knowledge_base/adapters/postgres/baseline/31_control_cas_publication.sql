-- CAS 发布登记、原事务采用与有限回收；不是历史目录扫描或通用 GC。
SET LOCAL ROLE kb_control_owner;

CREATE FUNCTION kb_control.preserve_cas_publication_identity_v1() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
    AS $cas$
BEGIN
    IF TG_TABLE_NAME='cas_publication_object' OR TG_OP='DELETE' THEN
        RAISE EXCEPTION USING MESSAGE='cas_publication_identity_immutable';
    END IF;
    IF (pg_catalog.to_jsonb(NEW)-ARRAY['settled_at','settlement_basis','settlement_digest','reclaim_prepared_at','producer_absence_digest'])
       IS DISTINCT FROM (pg_catalog.to_jsonb(OLD)-ARRAY['settled_at','settlement_basis','settlement_digest','reclaim_prepared_at','producer_absence_digest'])
       OR (OLD.settled_at IS NOT NULL AND (NEW.settled_at,NEW.settlement_basis,NEW.settlement_digest)
            IS DISTINCT FROM (OLD.settled_at,OLD.settlement_basis,OLD.settlement_digest))
       OR (OLD.reclaim_prepared_at IS NOT NULL AND (NEW.reclaim_prepared_at,NEW.producer_absence_digest)
            IS DISTINCT FROM (OLD.reclaim_prepared_at,OLD.producer_absence_digest)) THEN
        RAISE EXCEPTION USING MESSAGE='cas_publication_identity_immutable';
    END IF;
    RETURN NEW;
END;
$cas$;
ALTER FUNCTION kb_control.preserve_cas_publication_identity_v1() OWNER TO kb_control_owner;

-- 输入来自原始清单或登记前的完整发布集合。返回本空间仍受保护的交集，空集返回 NULL。
CREATE FUNCTION kb_control.pending_cas_cleanup_v1(p_space uuid, digests text[]) RETURNS text[]
LANGUAGE sql STABLE STRICT SECURITY DEFINER SET search_path TO '' AS $$
    SELECT pg_catalog.array_agg(DISTINCT digest ORDER BY digest) FROM pg_catalog.unnest(digests) AS item(digest)
     WHERE EXISTS (SELECT 1 FROM kb_control.deletion_obligation obligation
                    WHERE obligation.space_ref=p_space AND obligation.target_ref=digest
                      AND obligation.target_kind IN ('source_cas','canonical_content')
                      AND obligation.state IN ('pending','running','failed'))
        OR EXISTS (SELECT 1 FROM kb_control.cas_object_lifecycle slot WHERE slot.space_ref=p_space
                    AND slot.object_digest=CASE WHEN digest ~ '^sha256:[0-9a-f]{64}$'
                        THEN pg_catalog.decode(pg_catalog.substr(digest,8),'hex') END
                    AND slot.reclaim_token IS NOT NULL);
$$;
ALTER FUNCTION kb_control.pending_cas_cleanup_v1(uuid,text[]) OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.pending_cas_cleanup_v1(uuid,text[]) FROM PUBLIC;

CREATE FUNCTION kb_control.register_cas_publication_v1(document jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
    AS $cas$
DECLARE
    p_space uuid:=(document->>'space_ref')::uuid;
    p_operation uuid:=(document->>'operation_ref')::uuid;
    p_publication uuid:=(document->>'publication_ref')::uuid;
    p_producer uuid:=(document->>'producer_ref')::uuid;
    p_claim uuid:=(document->>'producer_claim_ref')::uuid;
    p_kind text:=document->>'producer_kind';
    keys text[];
    item jsonb;
    existing kb_control.cas_publication%ROWTYPE;
    package jsonb;
    objects jsonb;
    digest bytea;
    blockers text[];
    previous_wait text[];
    cleanup_claimed boolean;
    wait_state text;
BEGIN
    IF SESSION_USER NOT IN ('kb_import_build_service','kb_migrator') THEN
        RAISE EXCEPTION USING MESSAGE='cas_publication_writer_forbidden';
    END IF;
    SELECT pg_catalog.array_agg(key ORDER BY key COLLATE "C") INTO keys FROM pg_catalog.jsonb_object_keys(document) AS key;
    IF keys IS DISTINCT FROM ARRAY['collection_digest','objects','operation_ref','producer_claim_ref',
        'producer_kind','producer_ref','publication_ref','space_ref']::text[]
       OR p_kind NOT IN ('import','build') OR pg_catalog.jsonb_typeof(document->'objects') IS DISTINCT FROM 'array'
       OR pg_catalog.jsonb_array_length(document->'objects')=0 THEN
        RAISE EXCEPTION USING MESSAGE='cas_publication_fields_invalid';
    END IF;
    PERFORM 1 FROM kb_control.space_registry WHERE space_ref=p_space FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='governed_deletion_space_missing'; END IF;
    PERFORM 1 FROM kb_control.operation WHERE space_ref=p_space AND operation_ref=p_operation
        AND state='running' AND command_type=CASE p_kind WHEN 'import' THEN 'import_package.accept.v1' ELSE 'knowledge_version.build.v1' END
        FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='cas_publication_operation_conflict'; END IF;
    SELECT object_digests INTO previous_wait FROM kb_control.import_cleanup_wait WHERE operation_ref=p_operation;
    cleanup_claimed:=kb_control.space_cleanup_claimed_v1(p_space);
    IF cleanup_claimed AND previous_wait IS NULL THEN
        RAISE EXCEPTION USING MESSAGE='governed_deletion_writer_excluded';
    END IF;
    IF p_kind='import' THEN
        package:=kb_catalog.read_cas_import_producer_v1(p_space,p_producer);
        IF package->>'state' IS DISTINCT FROM 'processing'
           OR package->>'processing_stage' IS DISTINCT FROM 'catalog_commit'
           OR package->>'processing_claim_ref' IS DISTINCT FROM p_claim::text
           OR package->>'processing_operation_ref' IS DISTINCT FROM p_operation::text
           OR (package->>'processing_claim_expires_at')::timestamptz<=pg_catalog.clock_timestamp()
           OR p_publication<>p_claim THEN
            RAISE EXCEPTION USING MESSAGE='cas_publication_import_claim_conflict';
        END IF;
    ELSE
        PERFORM 1 FROM kb_control.build_attempt WHERE space_ref=p_space AND attempt_ref=p_producer
            AND worker_start_ref=p_claim AND created_operation_ref=p_operation AND state='running'
            AND pg_catalog.clock_timestamp()<credential_expires_at AND pg_catalog.clock_timestamp()<started_at+interval '20 hours'
            FOR UPDATE;
        IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='cas_publication_build_claim_conflict'; END IF;
    END IF;
    FOR item IN SELECT value FROM pg_catalog.jsonb_array_elements(document->'objects') LOOP
        IF item IS DISTINCT FROM pg_catalog.jsonb_build_object('digest',item->'digest','size_bytes',item->'size_bytes')
           OR item->>'digest' !~ '^sha256:[0-9a-f]{64}$'
           OR pg_catalog.jsonb_typeof(item->'size_bytes') IS DISTINCT FROM 'number'
           OR item->>'size_bytes' !~ '^(0|[1-9][0-9]*)$' THEN
            RAISE EXCEPTION USING MESSAGE='cas_publication_object_invalid';
        END IF;
    END LOOP;
    SELECT pg_catalog.jsonb_agg(value ORDER BY value->>'digest' COLLATE "C") INTO objects
        FROM (SELECT DISTINCT value FROM pg_catalog.jsonb_array_elements(document->'objects')) AS normalized;
    IF objects IS DISTINCT FROM document->'objects'
       OR (SELECT pg_catalog.count(DISTINCT value->>'digest') FROM pg_catalog.jsonb_array_elements(objects))
           <>pg_catalog.jsonb_array_length(objects) THEN
        RAISE EXCEPTION USING MESSAGE='cas_publication_object_set_invalid';
    END IF;
    digest:=pg_catalog.sha256(kb_catalog.canonical_json_v1(objects));
    IF document->>'collection_digest' IS DISTINCT FROM 'sha256:'||pg_catalog.encode(digest,'hex') THEN
        RAISE EXCEPTION USING MESSAGE='cas_publication_collection_digest_mismatch';
    END IF;
    SELECT row.* INTO existing FROM kb_control.cas_publication AS row WHERE publication_ref=p_publication FOR UPDATE;
    IF FOUND THEN
        IF (existing.space_ref,existing.operation_ref,existing.producer_kind,existing.producer_ref,existing.producer_claim_ref,existing.collection_digest)
           IS DISTINCT FROM (p_space,p_operation,p_kind,p_producer,p_claim,digest)
           OR existing.settled_at IS NOT NULL THEN
            RAISE EXCEPTION USING MESSAGE='cas_publication_identity_conflict';
        END IF;
    END IF;
    -- 已排队的同对象清退也保留排他，避免新引用使原义务无法领取；排队阶段不扩大到其他对象。
    IF EXISTS(SELECT 1 FROM pg_catalog.jsonb_array_elements(objects) AS item(value)
        JOIN kb_control.cas_object_lifecycle AS slot ON slot.space_ref=p_space
         AND slot.object_digest=pg_catalog.decode(pg_catalog.substr(item.value->>'digest',8),'hex')
        WHERE slot.size_bytes<>(item.value->>'size_bytes')::bigint) THEN
        RAISE EXCEPTION USING MESSAGE='cas_publication_object_size_mismatch';
    END IF;
    blockers:=kb_control.pending_cas_cleanup_v1(p_space,ARRAY(
        SELECT value->>'digest' FROM pg_catalog.jsonb_array_elements(objects)));
    IF blockers IS NOT NULL OR cleanup_claimed THEN
        IF p_kind='import' AND existing.publication_ref IS NULL THEN
            -- 尚未发放物理写入许可。保留已解析内容，让原清理领取；丢回执仍重核原发布组。
            IF blockers IS NOT NULL AND blockers IS DISTINCT FROM previous_wait THEN
                INSERT INTO kb_control.import_cleanup_wait VALUES(p_operation,blockers)
                  ON CONFLICT (operation_ref) DO UPDATE SET object_digests=EXCLUDED.object_digests;
            END IF;
            SELECT CASE WHEN EXISTS (
                SELECT 1 FROM kb_control.deletion_obligation obligation JOIN kb_control.outbox task USING (outbox_ref)
                 WHERE obligation.space_ref=p_space AND obligation.target_ref=ANY(blockers)
                   AND obligation.target_kind IN ('source_cas','canonical_content','publication_cas')
                   AND (task.state='result_unknown' OR (task.state='failed' AND task.next_attempt_at IS NULL))
            ) THEN 'cleanup_requires_attention' ELSE 'waiting_cleanup' END INTO wait_state;
            RETURN pg_catalog.jsonb_build_object('publication_ref',p_publication,
                'collection_digest',document->>'collection_digest','state',wait_state);
        END IF;
        RAISE EXCEPTION USING MESSAGE='cas_publication_object_exclusive';
    END IF;
    IF previous_wait IS NOT NULL THEN
        DELETE FROM kb_control.import_cleanup_wait WHERE operation_ref=p_operation;
    END IF;
    IF existing.publication_ref IS NULL THEN
        -- 等待事务只登记冲突。发放写入许可时才批量建槽，与发布组在同一事务提交。
        INSERT INTO kb_control.cas_object_lifecycle(space_ref,object_digest,size_bytes)
          SELECT p_space,pg_catalog.decode(pg_catalog.substr(value->>'digest',8),'hex'),(value->>'size_bytes')::bigint
          FROM pg_catalog.jsonb_array_elements(objects) ON CONFLICT (space_ref,object_digest) DO NOTHING;
        INSERT INTO kb_control.cas_publication(publication_ref,space_ref,operation_ref,producer_kind,producer_ref,producer_claim_ref,collection_digest)
        VALUES(p_publication,p_space,p_operation,p_kind,p_producer,p_claim,digest);
        INSERT INTO kb_control.cas_publication_object(publication_ref,space_ref,object_digest,size_bytes)
          SELECT p_publication,p_space,pg_catalog.decode(pg_catalog.substr(value->>'digest',8),'hex'),(value->>'size_bytes')::bigint
          FROM pg_catalog.jsonb_array_elements(objects);
    ELSIF EXISTS(
        (SELECT object_digest,size_bytes FROM kb_control.cas_publication_object WHERE publication_ref=p_publication)
        EXCEPT (SELECT pg_catalog.decode(pg_catalog.substr(value->>'digest',8),'hex'),(value->>'size_bytes')::bigint
            FROM pg_catalog.jsonb_array_elements(objects))
    ) THEN
        RAISE EXCEPTION USING MESSAGE='cas_publication_details_mismatch';
    END IF;
    RETURN pg_catalog.jsonb_build_object('publication_ref',p_publication,'collection_digest',document->>'collection_digest',
        'object_count',pg_catalog.jsonb_array_length(objects));
END;
$cas$;
ALTER FUNCTION kb_control.register_cas_publication_v1(document jsonb) OWNER TO kb_control_owner;

CREATE FUNCTION kb_control.adopt_cas_publication_v1(commit jsonb, p_basis_digest bytea) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
    AS $cas$
DECLARE
    publication kb_control.cas_publication%ROWTYPE;
    p_space uuid:=(commit->>'space_ref')::uuid;
    expected jsonb;
    actual jsonb;
BEGIN
    SELECT row.* INTO STRICT publication FROM kb_control.cas_publication AS row
     WHERE publication_ref=(commit->>'cas_publication_ref')::uuid AND space_ref=p_space FOR UPDATE;
    IF publication.settled_at IS NOT NULL OR publication.operation_ref IS DISTINCT FROM
        (CASE publication.producer_kind WHEN 'import' THEN (commit->>'operation_ref')::uuid
        ELSE (SELECT created_operation_ref FROM kb_control.build_attempt
            WHERE space_ref=p_space AND attempt_ref=(commit->>'attempt_ref')::uuid) END)
       OR publication.producer_ref IS DISTINCT FROM
        (CASE publication.producer_kind WHEN 'import' THEN (commit->>'import_package_ref')::uuid ELSE (commit->>'attempt_ref')::uuid END)
       OR publication.producer_claim_ref IS DISTINCT FROM
        (CASE publication.producer_kind WHEN 'import' THEN (commit->>'processing_claim_ref')::uuid ELSE (commit->>'worker_start_ref')::uuid END) THEN
        RAISE EXCEPTION USING MESSAGE='cas_publication_adoption_identity_conflict';
    END IF;
    IF publication.producer_kind='import' THEN
        IF EXISTS(SELECT 1 FROM pg_catalog.jsonb_array_elements(commit->'object_results') AS result(value)
            CROSS JOIN LATERAL pg_catalog.jsonb_array_elements(result.value->'material_results') AS material(value)
            CROSS JOIN LATERAL (SELECT pg_catalog.convert_from(pg_catalog.decode(material.value->>'full_canonical_bytes_hex','hex'),'UTF8')::jsonb AS value) AS decoded
            WHERE decoded.value#>>'{parent_locator,locator_kind}' IS DISTINCT FROM 'canonical_node'
               OR decoded.value#>>'{parent_locator,byte_range,start_byte}' IS NULL
               OR decoded.value#>>'{parent_locator,byte_range,end_byte_exclusive}' IS NULL) THEN
            RAISE EXCEPTION USING MESSAGE='cas_publication_material_size_unproven';
        END IF;
        SELECT pg_catalog.jsonb_agg(object ORDER BY object->>'digest' COLLATE "C", (object->>'size_bytes')::bigint) INTO expected
          FROM (SELECT DISTINCT pg_catalog.jsonb_build_object('digest',digest,'size_bytes',size_bytes) AS object FROM (
            SELECT value->>'sha256' AS digest,(value->>'size_bytes')::bigint AS size_bytes FROM pg_catalog.jsonb_array_elements(
                pg_catalog.convert_from(pg_catalog.decode(commit->>'manifest_digest_input_canonical_bytes_hex','hex'),'UTF8')::jsonb->'objects')
            UNION ALL SELECT decoded.value->>'canonical_text_digest',(decoded.value->>'canonical_text_bytes')::bigint
              FROM pg_catalog.jsonb_array_elements(commit->'object_results') AS result(value)
              CROSS JOIN LATERAL (SELECT pg_catalog.convert_from(pg_catalog.decode(result.value#>>'{canonical_document_result,full_canonical_bytes_hex}','hex'),'UTF8')::jsonb AS value) AS decoded
            UNION ALL SELECT decoded.value->>'content_digest',
                (decoded.value#>>'{parent_locator,byte_range,end_byte_exclusive}')::bigint
                 -(decoded.value#>>'{parent_locator,byte_range,start_byte}')::bigint
              FROM pg_catalog.jsonb_array_elements(commit->'object_results') AS result(value)
              CROSS JOIN LATERAL pg_catalog.jsonb_array_elements(result.value->'material_results') AS material(value)
              CROSS JOIN LATERAL (SELECT pg_catalog.convert_from(pg_catalog.decode(material.value->>'full_canonical_bytes_hex','hex'),'UTF8')::jsonb AS value) AS decoded
          ) AS candidates) AS normalized;
    ELSE
        SELECT pg_catalog.jsonb_agg(object ORDER BY object->>'digest' COLLATE "C", (object->>'size_bytes')::bigint) INTO expected
          FROM (SELECT DISTINCT pg_catalog.jsonb_build_object('digest',value->>'content_object_ref',
            'size_bytes',(value#>>'{content_byte_range,end_byte_exclusive}')::bigint-(value#>>'{content_byte_range,start_byte}')::bigint) AS object
            FROM pg_catalog.jsonb_array_elements(commit->'evidence_units')) AS candidates;
    END IF;
    SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object('digest','sha256:'||pg_catalog.encode(object_digest,'hex'),'size_bytes',size_bytes) ORDER BY object_digest)
        INTO actual FROM kb_control.cas_publication_object WHERE publication_ref=publication.publication_ref;
    IF expected IS DISTINCT FROM actual OR pg_catalog.octet_length(p_basis_digest) IS DISTINCT FROM 32
       OR EXISTS(SELECT 1 FROM kb_control.cas_publication_object AS item
            JOIN kb_control.cas_object_lifecycle AS slot USING(space_ref,object_digest)
            WHERE item.publication_ref=publication.publication_ref AND slot.reclaim_token IS NOT NULL) THEN
        RAISE EXCEPTION USING MESSAGE='cas_publication_adoption_set_conflict';
    END IF;
    -- 调用者已经在本事务完成目录验证和引用写入；解除保护与采用不可分离。
    UPDATE kb_control.cas_publication SET settled_at=pg_catalog.clock_timestamp(),settlement_basis='adopted',
        settlement_digest=p_basis_digest WHERE publication_ref=publication.publication_ref;
END;
$cas$;
ALTER FUNCTION kb_control.adopt_cas_publication_v1(commit jsonb, p_basis_digest bytea) OWNER TO kb_control_owner;

CREATE FUNCTION kb_control.cas_publication_protected_v1(p_space_ref uuid, p_digest bytea) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO ''
    AS $cas$
SELECT EXISTS(SELECT 1 FROM kb_control.cas_publication_object AS item
    JOIN kb_control.cas_publication AS publication USING(publication_ref,space_ref)
    WHERE item.space_ref=p_space_ref AND item.object_digest=p_digest AND publication.settled_at IS NULL);
$cas$;
ALTER FUNCTION kb_control.cas_publication_protected_v1(p_space_ref uuid, p_digest bytea) OWNER TO kb_control_owner;

CREATE FUNCTION kb_control.cas_publication_abandoned_v1(p_publication kb_control.cas_publication) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO ''
    AS $cas$
SELECT CASE WHEN (p_publication).settled_at IS NULL THEN
    EXISTS(SELECT 1 FROM kb_control.operation AS operation WHERE operation.operation_ref=(p_publication).operation_ref
        AND operation.space_ref=(p_publication).space_ref AND operation.state IN ('failed_retryable','failed_terminal'))
    -- 原操作未终结仍可能已永久失去采用资格；关闭状态不依赖已清除的包目录。
    OR EXISTS(SELECT 1 FROM kb_control.space_registry AS space WHERE space.space_ref=(p_publication).space_ref
        AND space.state IN ('closing','closed'))
    OR ((p_publication).producer_kind='import' AND EXISTS(
        SELECT 1 FROM (SELECT kb_catalog.read_cas_import_producer_v1(
            (p_publication).space_ref,(p_publication).producer_ref) AS value) AS package
        WHERE package.value->>'state'='processing'
          AND package.value->>'processing_claim_ref'=(p_publication).producer_claim_ref::text
          AND package.value->>'processing_operation_ref'=(p_publication).operation_ref::text
          AND (package.value->>'processing_claim_expires_at')::timestamptz<=pg_catalog.clock_timestamp()))
    OR ((p_publication).producer_kind='build' AND EXISTS(SELECT 1 FROM kb_control.build_attempt AS attempt
        WHERE attempt.space_ref=(p_publication).space_ref AND attempt.attempt_ref=(p_publication).producer_ref
          AND attempt.worker_start_ref=(p_publication).producer_claim_ref
          AND attempt.created_operation_ref=(p_publication).operation_ref
          AND attempt.state IN ('revoking','succeeded','failed','canceled','orphaned')))
ELSE
    (p_publication).settlement_basis='adopted' AND (p_publication).producer_kind='build'
    AND EXISTS(SELECT 1 FROM kb_control.build_attempt AS attempt
        WHERE attempt.space_ref=(p_publication).space_ref AND attempt.attempt_ref=(p_publication).producer_ref
          AND attempt.worker_start_ref=(p_publication).producer_claim_ref
          AND attempt.created_operation_ref=(p_publication).operation_ref
          AND attempt.state IN ('failed','canceled','orphaned'))
    AND NOT kb_catalog.cas_build_attempt_has_references_v1((p_publication).space_ref,
        (SELECT knowledge_version_ref FROM kb_control.build_attempt WHERE space_ref=(p_publication).space_ref
          AND attempt_ref=(p_publication).producer_ref),(p_publication).producer_ref)
END;
$cas$;
ALTER FUNCTION kb_control.cas_publication_abandoned_v1(p_publication kb_control.cas_publication) OWNER TO kb_control_owner;

CREATE FUNCTION kb_control.cas_publication_producer_v1(p_publication kb_control.cas_publication) RETURNS jsonb
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO ''
    AS $cas$
SELECT pg_catalog.jsonb_build_object('schema_version',1,'publication_ref',(p_publication).publication_ref,
    'space_ref',(p_publication).space_ref,'operation_ref',(p_publication).operation_ref,
    'producer_kind',(p_publication).producer_kind,'producer_ref',(p_publication).producer_ref,
    'producer_claim_ref',(p_publication).producer_claim_ref,
    'collection_digest','sha256:'||pg_catalog.encode((p_publication).collection_digest,'hex'));
$cas$;
ALTER FUNCTION kb_control.cas_publication_producer_v1(p_publication kb_control.cas_publication) OWNER TO kb_control_owner;

CREATE FUNCTION kb_control.cas_publication_waits_for_catalog_retirement_v1(p_publication kb_control.cas_publication) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO ''
    AS $cas$
SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM kb_control.deletion_obligation
    WHERE space_ref=(p_publication).space_ref AND target_kind='postgres_relation'
      AND state IN ('pending','running','failed')) THEN false ELSE EXISTS(
    SELECT 1 FROM kb_catalog.read_deletion_content_references_v1((p_publication).space_ref,
        ARRAY(SELECT object_digest FROM kb_control.cas_publication_object
              WHERE publication_ref=(p_publication).publication_ref)) AS reference
    JOIN kb_control.deletion_obligation AS obligation ON obligation.space_ref=(p_publication).space_ref
      AND obligation.target_kind='postgres_relation' AND obligation.state IN ('pending','running','failed')
      AND CASE obligation.trigger_object_kind
        WHEN 'space' THEN obligation.trigger_object_ref=(p_publication).space_ref::text
        WHEN 'source_version' THEN obligation.trigger_object_ref=reference.source_version_ref::text
        WHEN 'source_lineage' THEN obligation.trigger_object_ref=reference.source_ref::text
        WHEN 'knowledge_version' THEN obligation.trigger_object_ref=reference.knowledge_version_ref::text
        WHEN 'build_attempt' THEN obligation.trigger_object_ref=reference.attempt_ref::text
        ELSE false
      END
    WHERE reference.reference_kind<>'evidence_copy') END;
$cas$;
ALTER FUNCTION kb_control.cas_publication_waits_for_catalog_retirement_v1(p_publication kb_control.cas_publication) OWNER TO kb_control_owner;

CREATE FUNCTION kb_control.read_abandoned_cas_publications_v1(p_after_ref uuid DEFAULT NULL) RETURNS SETOF jsonb
    LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
    AS $cas$
BEGIN
    RETURN QUERY SELECT kb_control.cas_publication_producer_v1(row) FROM kb_control.cas_publication AS row
     WHERE row.reclaim_prepared_at IS NULL AND kb_control.cas_publication_abandoned_v1(row)
       AND NOT kb_control.cas_publication_waits_for_catalog_retirement_v1(row)
       AND (p_after_ref IS NULL OR row.publication_ref>p_after_ref)
     ORDER BY row.publication_ref LIMIT 100;
END;
$cas$;
ALTER FUNCTION kb_control.read_abandoned_cas_publications_v1(uuid) OWNER TO kb_control_owner;

CREATE FUNCTION kb_control.prepare_cas_publication_reclaim_v1(p_publication_ref uuid, p_producer_identity jsonb, p_absence_digest bytea) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
    AS $cas$
DECLARE
    publication kb_control.cas_publication%ROWTYPE;
    item kb_control.cas_publication_object%ROWTYPE;
    generated_outbox uuid;
    generated_obligation uuid;
    p_space uuid;
    due_time timestamptz:=pg_catalog.clock_timestamp();
BEGIN
    SELECT space_ref INTO STRICT p_space FROM kb_control.cas_publication WHERE publication_ref=p_publication_ref;
    PERFORM 1 FROM kb_control.space_registry WHERE space_ref=p_space FOR UPDATE;
    SELECT row.* INTO STRICT publication FROM kb_control.cas_publication AS row WHERE publication_ref=p_publication_ref FOR UPDATE;
    IF kb_control.cas_publication_producer_v1(publication) IS DISTINCT FROM p_producer_identity
       OR p_absence_digest IS DISTINCT FROM pg_catalog.sha256(kb_catalog.canonical_json_v1(p_producer_identity)) THEN
        RAISE EXCEPTION USING MESSAGE='cas_publication_producer_identity_conflict';
    END IF;
    IF publication.reclaim_prepared_at IS NOT NULL THEN
        IF publication.producer_absence_digest=p_absence_digest THEN RETURN; END IF;
        RAISE EXCEPTION USING MESSAGE='cas_publication_settlement_conflict';
    END IF;
    IF NOT kb_control.cas_publication_abandoned_v1(publication) THEN
        RAISE EXCEPTION USING MESSAGE='cas_publication_producer_not_retired';
    END IF;
    -- 被本发布保护而未生成物理义务的对象，须等相关目录引用退出后再结清回收准备。
    IF kb_control.cas_publication_waits_for_catalog_retirement_v1(publication) THEN RETURN; END IF;
    -- 采用事实保持不变；单次准备事实只说明此原生产者已停止且其候选已按共享保护处理。
    UPDATE kb_control.cas_publication SET
        settled_at=COALESCE(settled_at,due_time),
        settlement_basis=COALESCE(settlement_basis,'producer_absent'),
        settlement_digest=COALESCE(settlement_digest,p_absence_digest),
        reclaim_prepared_at=due_time,producer_absence_digest=p_absence_digest
        WHERE publication_ref=p_publication_ref;
    FOR item IN
        WITH objects AS MATERIALIZED (
            SELECT row.* FROM kb_control.cas_publication_object AS row WHERE publication_ref=p_publication_ref
        ), referenced AS MATERIALIZED (
            SELECT reference.object_digest FROM kb_catalog.read_cas_referenced_objects_v1(
                p_space,ARRAY(SELECT object_digest FROM objects)) AS reference
        )
        SELECT object.* FROM objects AS object LEFT JOIN referenced USING(object_digest)
         WHERE referenced.object_digest IS NULL
           AND NOT kb_control.cas_publication_protected_v1(p_space,object.object_digest)
         ORDER BY object.object_digest
    LOOP
        PERFORM 1 FROM kb_control.cas_object_lifecycle WHERE space_ref=p_space AND object_digest=item.object_digest
            AND reclaim_token IS NULL FOR UPDATE;
        IF NOT FOUND THEN CONTINUE; END IF;
        IF EXISTS(SELECT 1 FROM kb_control.deletion_obligation WHERE space_ref=p_space
            AND target_kind='publication_cas' AND target_ref='sha256:'||pg_catalog.encode(item.object_digest,'hex')
            AND state<>'succeeded') THEN CONTINUE; END IF;
        generated_outbox:=pg_catalog.uuidv7();generated_obligation:=pg_catalog.uuidv7();
        INSERT INTO kb_control.outbox(outbox_ref,space_ref,operation_ref,task_type,payload,state)
        VALUES(generated_outbox,p_space,publication.operation_ref,'kb-deletion-once',pg_catalog.jsonb_build_object(
            'space_ref',p_space,'obligation_ref',generated_obligation,'target_kind','publication_cas',
            'target_ref','sha256:'||pg_catalog.encode(item.object_digest,'hex'),'due_at',due_time),'pending');
        INSERT INTO kb_control.deletion_obligation(obligation_ref,space_ref,trigger_object_kind,trigger_object_ref,
            target_kind,target_ref,due_at,outbox_ref,state,created_operation_ref)
        VALUES(generated_obligation,p_space,'cas_publication',p_publication_ref::text,'publication_cas',
            'sha256:'||pg_catalog.encode(item.object_digest,'hex'),due_time,generated_outbox,'pending',publication.operation_ref);
        PERFORM kb_control.claim_cas_deletion_slot_v1(p_space,item.object_digest,generated_outbox);
    END LOOP;
END;
$cas$;
ALTER FUNCTION kb_control.prepare_cas_publication_reclaim_v1(p_publication_ref uuid, p_producer_identity jsonb, p_absence_digest bytea) OWNER TO kb_control_owner;

CREATE FUNCTION kb_control.claim_cas_deletion_slot_v1(p_space_ref uuid, p_digest bytea, p_outbox_ref uuid) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
    AS $cas$
DECLARE slot kb_control.cas_object_lifecycle%ROWTYPE;
BEGIN
    SELECT row.* INTO STRICT slot FROM kb_control.cas_object_lifecycle AS row
        WHERE space_ref=p_space_ref AND object_digest=p_digest FOR UPDATE;
    IF kb_control.cas_publication_protected_v1(p_space_ref,p_digest) THEN
        RAISE EXCEPTION USING MESSAGE='cas_deletion_publication_protected';
    END IF;
    IF slot.reclaim_token IS NULL THEN
        UPDATE kb_control.cas_object_lifecycle SET generation=generation+1,reclaim_outbox_ref=p_outbox_ref,reclaim_token=pg_catalog.uuidv7()
            WHERE space_ref=p_space_ref AND object_digest=p_digest RETURNING * INTO slot;
    ELSIF slot.reclaim_outbox_ref<>p_outbox_ref THEN
        RAISE EXCEPTION USING MESSAGE='cas_deletion_slot_exclusive';
    END IF;
    RETURN pg_catalog.jsonb_build_object('outbox_ref',slot.reclaim_outbox_ref,'token',slot.reclaim_token,
        'generation',slot.generation,'size_bytes',slot.size_bytes);
END;
$cas$;
ALTER FUNCTION kb_control.claim_cas_deletion_slot_v1(p_space_ref uuid, p_digest bytea, p_outbox_ref uuid) OWNER TO kb_control_owner;

CREATE FUNCTION kb_control.cas_publication_deletion_context_v1(p_task kb_control.outbox) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
    AS $cas$
DECLARE publication kb_control.cas_publication%ROWTYPE; obligation kb_control.deletion_obligation%ROWTYPE; slot jsonb;
BEGIN
    SELECT row.* INTO STRICT obligation FROM kb_control.deletion_obligation AS row
      WHERE outbox_ref=p_task.outbox_ref AND space_ref=p_task.space_ref AND created_operation_ref=p_task.operation_ref
        AND trigger_object_kind='cas_publication' AND target_kind='publication_cas'
        AND target_ref=p_task.payload->>'target_ref';
    SELECT row.* INTO STRICT publication FROM kb_control.cas_publication AS row
      WHERE publication_ref=obligation.trigger_object_ref::uuid AND space_ref=p_task.space_ref AND operation_ref=p_task.operation_ref
        AND reclaim_prepared_at IS NOT NULL AND producer_absence_digest IS NOT NULL;
    IF EXISTS(SELECT 1 FROM kb_catalog.read_cas_referenced_objects_v1(p_task.space_ref,
        ARRAY[pg_catalog.decode(pg_catalog.substr(obligation.target_ref,8),'hex')])) THEN
        RAISE EXCEPTION USING MESSAGE='cas_deletion_catalog_reference_protected';
    END IF;
    slot:=kb_control.claim_cas_deletion_slot_v1(p_task.space_ref,pg_catalog.decode(pg_catalog.substr(obligation.target_ref,8),'hex'),p_task.outbox_ref);
    RETURN kb_control.cas_publication_producer_v1(publication)||pg_catalog.jsonb_build_object(
        'obligation_ref',obligation.obligation_ref,'target_kind',obligation.target_kind,'target_ref',obligation.target_ref,
        'outbox_ref',p_task.outbox_ref,'slot',slot);
END;
$cas$;
ALTER FUNCTION kb_control.cas_publication_deletion_context_v1(p_task kb_control.outbox) OWNER TO kb_control_owner;

CREATE FUNCTION kb_control.read_terminal_cas_deletions_v1(p_after_ref uuid DEFAULT NULL) RETURNS SETOF kb_control.outbox
    LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
    AS $cas$
BEGIN
    RETURN QUERY SELECT task.* FROM kb_control.cas_object_lifecycle AS slot JOIN kb_control.outbox AS task
      ON task.outbox_ref=slot.reclaim_outbox_ref AND task.space_ref=slot.space_ref
     WHERE task.state='succeeded' AND task.payload#>'{server_verified_result,target_absent}'='true'::jsonb
      AND task.external_result_digest IS NOT NULL AND task.completed_at IS NOT NULL
      AND (p_after_ref IS NULL OR task.outbox_ref>p_after_ref)
     ORDER BY task.outbox_ref LIMIT 100;
END;
$cas$;
ALTER FUNCTION kb_control.read_terminal_cas_deletions_v1(uuid) OWNER TO kb_control_owner;

CREATE FUNCTION kb_control.close_cas_deletion_slot_v1(p_outbox_ref uuid, p_token uuid, p_generation bigint, p_attempt_count integer, p_payload_digest bytea, p_result_digest bytea) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER SET search_path TO ''
    AS $cas$
DECLARE p_space uuid; task kb_control.outbox%ROWTYPE; slot kb_control.cas_object_lifecycle%ROWTYPE; binding jsonb;
BEGIN
    SELECT space_ref INTO STRICT p_space FROM kb_control.outbox WHERE outbox_ref=p_outbox_ref;
    PERFORM 1 FROM kb_control.space_registry WHERE space_ref=p_space FOR UPDATE;
    SELECT row.* INTO STRICT task FROM kb_control.outbox AS row WHERE outbox_ref=p_outbox_ref FOR UPDATE;
    IF task.state<>'succeeded' OR task.attempt_count<>p_attempt_count OR pg_catalog.sha256(kb_catalog.canonical_json_v1(task.payload)) IS DISTINCT FROM p_payload_digest
       OR task.external_result_digest IS DISTINCT FROM p_result_digest OR task.payload#>'{server_verified_result,target_absent}' IS DISTINCT FROM 'true'::jsonb THEN
        RAISE EXCEPTION USING MESSAGE='cas_deletion_terminal_identity_conflict';
    END IF;
    binding:=COALESCE(task.payload#>'{server_cas_context,slot}',task.payload#>'{server_governance_context,cas_slot}');
    IF binding->>'outbox_ref' IS DISTINCT FROM p_outbox_ref::text OR binding->>'token' IS DISTINCT FROM p_token::text
       OR (binding->>'generation')::bigint IS DISTINCT FROM p_generation THEN
        RAISE EXCEPTION USING MESSAGE='cas_deletion_slot_identity_conflict';
    END IF;
    SELECT row.* INTO STRICT slot FROM kb_control.cas_object_lifecycle AS row
      WHERE space_ref=p_space AND object_digest=pg_catalog.decode(pg_catalog.substr(task.payload->>'target_ref',8),'hex') FOR UPDATE;
    IF slot.generation<>p_generation OR (slot.reclaim_token IS NOT NULL AND
        (slot.reclaim_outbox_ref<>p_outbox_ref OR slot.reclaim_token<>p_token)) THEN
        RAISE EXCEPTION USING MESSAGE='cas_deletion_slot_identity_conflict';
    END IF;
    UPDATE kb_control.cas_object_lifecycle SET reclaim_outbox_ref=NULL,reclaim_token=NULL
       WHERE space_ref=p_space AND object_digest=slot.object_digest;
END;
$cas$;
ALTER FUNCTION kb_control.close_cas_deletion_slot_v1(p_outbox_ref uuid, p_token uuid, p_generation bigint, p_attempt_count integer, p_payload_digest bytea, p_result_digest bytea) OWNER TO kb_control_owner;

RESET ROLE;

SET LOCAL ROLE kb_catalog_owner;
