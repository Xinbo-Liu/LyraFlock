-- 评测结构化记录与目录共用数据库事务；原文件和解析正文继续使用既有文件存储。
SET LOCAL ROLE kb_control_owner;
CREATE TABLE kb_control.evaluation_definition (
    space_ref uuid NOT NULL REFERENCES kb_control.space_registry(space_ref),
    dataset_ref uuid NOT NULL,
    definition_digest bytea NOT NULL CHECK (octet_length(definition_digest)=32),
    definition_canonical_bytes bytea NOT NULL CHECK (octet_length(definition_canonical_bytes) BETWEEN 1 AND 1048576),
    predecessor_digest bytea CHECK (predecessor_digest IS NULL OR octet_length(predecessor_digest)=32),
    created_by_identity_source text NOT NULL CHECK (created_by_identity_source IN ('workbench')),
    created_by text NOT NULL CHECK (created_by ~ '^[A-Za-z0-9_-]{1,128}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    published_at timestamptz,
    confirmed_by_identity_source text CHECK (confirmed_by_identity_source IN ('workbench')),
    confirmed_by text CHECK (confirmed_by ~ '^[A-Za-z0-9_-]{1,128}$'),
    base_published_digest bytea CHECK (base_published_digest IS NULL OR octet_length(base_published_digest)=32),
    CONSTRAINT evaluation_definition_confirmation_check CHECK ((published_at IS NULL)=(confirmed_by IS NULL)
        AND (published_at IS NULL)=(confirmed_by_identity_source IS NULL)),
    PRIMARY KEY (space_ref,dataset_ref,definition_digest),
    CHECK (sha256(definition_canonical_bytes)=definition_digest),
    CHECK (get_byte(uuid_send(dataset_ref),6)>>4=7 AND get_byte(uuid_send(dataset_ref),8)>>6=2)
);
CREATE TABLE kb_control.evaluation_dataset (
    space_ref uuid NOT NULL,
    dataset_ref uuid NOT NULL,
    current_definition_digest bytea,
    current_draft_digest bytea,
    CONSTRAINT evaluation_dataset_head_check CHECK (current_definition_digest IS NOT NULL OR current_draft_digest IS NOT NULL),
    PRIMARY KEY (space_ref,dataset_ref),
    FOREIGN KEY (space_ref,dataset_ref,current_definition_digest)
        REFERENCES kb_control.evaluation_definition(space_ref,dataset_ref,definition_digest),
    CONSTRAINT evaluation_dataset_draft_fkey FOREIGN KEY (space_ref,dataset_ref,current_draft_digest)
        REFERENCES kb_control.evaluation_definition(space_ref,dataset_ref,definition_digest)
);
CREATE TABLE kb_control.evaluation_definition_object (
    space_ref uuid NOT NULL,
    dataset_ref uuid NOT NULL,
    definition_digest bytea NOT NULL,
    object_kind text NOT NULL CHECK (object_kind IN ('sample','evidence_atom','qualification','counterpart_manifest')),
    object_ref uuid NOT NULL,
    content_digest bytea NOT NULL CHECK (octet_length(content_digest)=32),
    size_bytes integer NOT NULL CHECK (size_bytes BETWEEN 1 AND 1048576),
    source_version_refs uuid[] NOT NULL CHECK (cardinality(source_version_refs)>=1),
    source_refs uuid[] NOT NULL CHECK (cardinality(source_refs)>=1),
    material_refs uuid[] NOT NULL,
    retired_at timestamptz,
    PRIMARY KEY (space_ref,dataset_ref,definition_digest,object_kind,object_ref),
    FOREIGN KEY (space_ref,dataset_ref,definition_digest)
        REFERENCES kb_control.evaluation_definition(space_ref,dataset_ref,definition_digest),
    CHECK (get_byte(uuid_send(object_ref),6)>>4=7 AND get_byte(uuid_send(object_ref),8)>>6=2),
    CHECK (array_position(source_version_refs,NULL) IS NULL AND array_position(source_refs,NULL) IS NULL
        AND array_position(material_refs,NULL) IS NULL)
);
CREATE TABLE kb_control.evaluation_content (
    space_ref uuid NOT NULL REFERENCES kb_control.space_registry(space_ref),
    content_digest bytea NOT NULL CHECK (octet_length(content_digest)=32),
    -- 单轴多步观察最多 32 MiB；定义与样本的写入口继续独立核验 1 MiB。
    canonical_bytes bytea NOT NULL CHECK (octet_length(canonical_bytes) BETWEEN 1 AND 33554432),
    PRIMARY KEY (space_ref,content_digest),
    CHECK (sha256(canonical_bytes)=content_digest)
);
ALTER TABLE kb_control.evaluation_content ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.evaluation_content FORCE ROW LEVEL SECURITY;
CREATE POLICY evaluation_content_owner ON kb_control.evaluation_content TO kb_control_owner USING (true) WITH CHECK (true);
GRANT MAINTAIN ON TABLE kb_control.evaluation_content TO kb_control_service;
CREATE INDEX evaluation_object_sources ON kb_control.evaluation_definition_object USING gin(source_version_refs);
CREATE INDEX evaluation_object_origins ON kb_control.evaluation_definition_object USING gin(source_refs);
CREATE INDEX evaluation_object_content ON kb_control.evaluation_definition_object(space_ref,content_digest)
    WHERE retired_at IS NULL;
ALTER TABLE kb_control.evaluation_definition ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.evaluation_definition FORCE ROW LEVEL SECURITY;
CREATE POLICY evaluation_definition_owner ON kb_control.evaluation_definition TO kb_control_owner USING (true) WITH CHECK (true);
ALTER TABLE kb_control.evaluation_dataset ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.evaluation_dataset FORCE ROW LEVEL SECURITY;
CREATE POLICY evaluation_dataset_owner ON kb_control.evaluation_dataset TO kb_control_owner USING (true) WITH CHECK (true);
ALTER TABLE kb_control.evaluation_definition_object ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.evaluation_definition_object FORCE ROW LEVEL SECURITY;
CREATE POLICY evaluation_object_owner ON kb_control.evaluation_definition_object TO kb_control_owner USING (true) WITH CHECK (true);

CREATE TABLE kb_control.evaluation_run (
    space_ref uuid NOT NULL,
    run_ref uuid NOT NULL REFERENCES kb_control.outbox(outbox_ref),
    claim_attempt_count integer NOT NULL CHECK (claim_attempt_count>0),
    dataset_ref uuid NOT NULL,
    definition_digest bytea NOT NULL,
    target_canonical_bytes bytea NOT NULL CHECK (octet_length(target_canonical_bytes) BETWEEN 1 AND 16384),
    policy_canonical_bytes bytea NOT NULL CHECK (octet_length(policy_canonical_bytes) BETWEEN 1 AND 65536),
    authority_source text NOT NULL CHECK (authority_source IN ('application','workbench')),
    created_by_identity_source text NOT NULL CHECK (created_by_identity_source IN ('workbench')),
    CONSTRAINT evaluation_run_source_check CHECK (
        authority_source IN ('application','workbench') AND created_by_identity_source='workbench'
    ),
    created_by text NOT NULL CHECK (created_by ~ '^[A-Za-z0-9_-]{1,128}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    execution_finished_at timestamptz,
    failure_code text CHECK (failure_code ~ '^[a-z][a-z0-9_]{0,127}$'),
    resource_canonical_bytes bytea CHECK (
        resource_canonical_bytes IS NULL OR octet_length(resource_canonical_bytes) BETWEEN 1 AND 1024),
    execution_receipt_canonical_bytes bytea CHECK (
        execution_receipt_canonical_bytes IS NULL OR octet_length(execution_receipt_canonical_bytes) BETWEEN 1 AND 16384),
    result_canonical_bytes bytea CHECK (
        result_canonical_bytes IS NULL OR octet_length(result_canonical_bytes) BETWEEN 1 AND 1048576),
    result_recorded_at timestamptz,
    result_recorded_by_identity_source text CHECK (result_recorded_by_identity_source IN ('workbench')),
    result_recorded_by text,
    CHECK ((result_canonical_bytes IS NULL) = (result_recorded_at IS NULL)
       AND (result_canonical_bytes IS NULL) = (result_recorded_by IS NULL)
       AND (result_canonical_bytes IS NULL) = (result_recorded_by_identity_source IS NULL)),
    PRIMARY KEY (space_ref,run_ref),
    FOREIGN KEY (space_ref,dataset_ref,definition_digest)
        REFERENCES kb_control.evaluation_definition(space_ref,dataset_ref,definition_digest)
);
CREATE TABLE kb_control.evaluation_run_axis (
    space_ref uuid NOT NULL,
    run_ref uuid NOT NULL,
    sample_ref uuid NOT NULL,
    axis_code text NOT NULL CHECK (axis_code IN ('query_plan','retrieval_authorization_sufficiency',
        'generation_with_gold_evidence','end_to_end')),
    content_digest bytea NOT NULL CHECK (octet_length(content_digest)=32),
    review_target_digest bytea CHECK (review_target_digest IS NULL OR octet_length(review_target_digest)=32),
    source_version_refs uuid[] NOT NULL CHECK (cardinality(source_version_refs)>=1),
    source_refs uuid[] NOT NULL CHECK (cardinality(source_refs)>=1),
    material_refs uuid[] NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    retired_at timestamptz,
    adopted_review_revision bigint CHECK (adopted_review_revision IS NULL OR adopted_review_revision>0),
    PRIMARY KEY (space_ref,run_ref,sample_ref,axis_code),
    FOREIGN KEY (space_ref,run_ref) REFERENCES kb_control.evaluation_run(space_ref,run_ref),
    CHECK (array_position(source_version_refs,NULL) IS NULL AND array_position(source_refs,NULL) IS NULL
        AND array_position(material_refs,NULL) IS NULL)
);
CREATE TABLE kb_control.evaluation_human_review (
    space_ref uuid NOT NULL REFERENCES kb_control.space_registry(space_ref),
    request_ref uuid NOT NULL,
    target_digest bytea NOT NULL CHECK (octet_length(target_digest)=32),
    revision bigint NOT NULL CHECK (revision>0),
    review_canonical_bytes bytea NOT NULL CHECK (octet_length(review_canonical_bytes) BETWEEN 1 AND 16384),
    PRIMARY KEY (space_ref,target_digest,revision),
    UNIQUE (space_ref,request_ref),
    CHECK (get_byte(uuid_send(request_ref),6)>>4=7 AND get_byte(uuid_send(request_ref),8)>>6=2)
);
CREATE INDEX evaluation_axis_sources ON kb_control.evaluation_run_axis USING gin(source_version_refs);
CREATE INDEX evaluation_axis_origins ON kb_control.evaluation_run_axis USING gin(source_refs);
CREATE INDEX evaluation_axis_content ON kb_control.evaluation_run_axis(space_ref,content_digest) WHERE retired_at IS NULL;
CREATE INDEX evaluation_run_finished ON kb_control.evaluation_run(execution_finished_at,run_ref)
    WHERE execution_finished_at IS NOT NULL;
CREATE INDEX evaluation_axis_review ON kb_control.evaluation_run_axis(space_ref,review_target_digest) WHERE retired_at IS NULL;
ALTER TABLE kb_control.evaluation_run ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.evaluation_run FORCE ROW LEVEL SECURITY;
CREATE POLICY evaluation_run_owner ON kb_control.evaluation_run TO kb_control_owner USING (true) WITH CHECK (true);
ALTER TABLE kb_control.evaluation_run_axis ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.evaluation_run_axis FORCE ROW LEVEL SECURITY;
CREATE POLICY evaluation_axis_owner ON kb_control.evaluation_run_axis TO kb_control_owner USING (true) WITH CHECK (true);
ALTER TABLE kb_control.evaluation_human_review ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.evaluation_human_review FORCE ROW LEVEL SECURITY;
CREATE POLICY evaluation_review_owner ON kb_control.evaluation_human_review TO kb_control_owner USING (true) WITH CHECK (true);

CREATE FUNCTION kb_control.prepare_evaluation_definition_v1(p_space_ref uuid,p_organization_context_ref text,
    p_dataset_ref uuid,p_definition bytea,p_predecessor bytea,p_created_by_identity_source text,p_created_by text)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    registry kb_control.space_registry%ROWTYPE;
    definition jsonb;
    identity bytea;
    existing kb_control.evaluation_definition%ROWTYPE;
    head bytea;
    draft_head bytea;
    item jsonb;
    sources uuid[];
    origins uuid[];
    materials uuid[];
BEGIN
    IF SESSION_USER<>'kb_control_service' OR p_definition IS NULL
       OR pg_catalog.octet_length(p_definition) NOT BETWEEN 1 AND 1048576
       OR COALESCE(p_created_by_identity_source NOT IN ('workbench'),true)
       OR p_created_by IS NULL OR p_created_by !~ '^[A-Za-z0-9_-]{1,128}$'
       OR p_organization_context_ref IS NULL OR p_organization_context_ref='' THEN
        RAISE EXCEPTION USING MESSAGE='evaluation_definition_write_forbidden';
    END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock_shared(1230263115, 1112944691);
    -- 空间行同时串行化治理变化和资料目录提交，不能在回收/删除后登记新的可读引用。
    SELECT * INTO STRICT registry FROM kb_control.space_registry WHERE space_ref=p_space_ref FOR UPDATE;
    IF registry.state<>'active'
       OR (registry.audience_kind='organization_private' AND registry.organization_context_ref<>p_organization_context_ref)
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_definition_space_unavailable'; END IF;
    definition:=pg_catalog.convert_from(p_definition,'UTF8')::jsonb;
    identity:=pg_catalog.sha256(p_definition);
    IF definition->>'schema_version'<>'kb.evaluation-dataset-definition/2'
       OR definition#>>'{dataset_manifest,space_ref}' IS DISTINCT FROM p_space_ref::text
       OR definition#>>'{dataset_manifest,dataset_ref}' IS DISTINCT FROM p_dataset_ref::text
       OR definition#>>'{dataset_manifest,audience_kind}' IS DISTINCT FROM registry.audience_kind
       OR kb_catalog.canonical_json_v1(definition)<>p_definition
       OR pg_catalog.jsonb_typeof(definition->'objects') IS DISTINCT FROM 'array'
       OR pg_catalog.jsonb_array_length(definition->'objects')=0
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_definition_input_invalid'; END IF;
    SELECT * INTO existing FROM kb_control.evaluation_definition
     WHERE (space_ref,dataset_ref,definition_digest)=(p_space_ref,p_dataset_ref,identity);
    IF FOUND THEN
        IF existing.definition_canonical_bytes<>p_definition OR existing.predecessor_digest IS DISTINCT FROM p_predecessor
           OR existing.created_by_identity_source IS DISTINCT FROM p_created_by_identity_source
           OR existing.created_by IS DISTINCT FROM p_created_by
        THEN RAISE EXCEPTION USING MESSAGE='evaluation_definition_identity_conflict'; END IF;
        -- 已提交请求响应丢失后只返回原身份，不把后来已经修改的当前目录切回旧修订。
        RETURN existing.published_at IS NOT NULL OR NOT EXISTS(
            SELECT 1 FROM kb_control.evaluation_definition_object AS reference
            LEFT JOIN kb_control.evaluation_content AS content ON content.space_ref=reference.space_ref
                AND content.content_digest=reference.content_digest
            WHERE (reference.space_ref,reference.dataset_ref,reference.definition_digest)=(p_space_ref,p_dataset_ref,identity)
                AND (content.content_digest IS NULL OR reference.retired_at IS NOT NULL));
    END IF;
    SELECT current_definition_digest,current_draft_digest INTO head,draft_head FROM kb_control.evaluation_dataset
     WHERE (space_ref,dataset_ref)=(p_space_ref,p_dataset_ref);
    IF COALESCE(draft_head,head) IS DISTINCT FROM p_predecessor
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_definition_revision_conflict'; END IF;
    PERFORM pg_catalog.set_config('kb_control.space_ref',p_space_ref::text,true);
    INSERT INTO kb_control.evaluation_definition
        (space_ref,dataset_ref,definition_digest,definition_canonical_bytes,predecessor_digest,base_published_digest,
         created_by_identity_source,created_by)
        VALUES(p_space_ref,p_dataset_ref,identity,p_definition,p_predecessor,head,
               p_created_by_identity_source,p_created_by);
    FOR item IN SELECT value FROM pg_catalog.jsonb_array_elements(definition->'objects') LOOP
        SELECT array_agg(value::uuid ORDER BY value) INTO sources
          FROM pg_catalog.jsonb_array_elements_text(item->'source_version_refs') AS entry(value);
        SELECT COALESCE(array_agg(value::uuid ORDER BY value),ARRAY[]::uuid[]) INTO materials
          FROM pg_catalog.jsonb_array_elements_text(item->'material_refs') AS entry(value);
        IF sources IS NULL OR pg_catalog.cardinality(sources)<>(SELECT count(DISTINCT value) FROM unnest(sources) AS value)
           OR pg_catalog.cardinality(materials)<>(SELECT count(DISTINCT value) FROM unnest(materials) AS value)
           OR EXISTS (
            SELECT 1 FROM unnest(sources) AS selected(ref)
            LEFT JOIN kb_catalog.query_evidence_metadata_v1 AS version
              ON version.space_ref=p_space_ref AND version.record_kind='source_version' AND version.record_ref=selected.ref::text
            LEFT JOIN kb_catalog.query_evidence_metadata_v1 AS source
              ON source.space_ref=p_space_ref AND source.record_kind='source' AND source.record_ref=version.record->>'source_ref'
            WHERE version.record IS NULL OR source.record IS NULL
               OR version.record->>'access_state' IS DISTINCT FROM 'readable'
               OR source.record->>'access_state' IS DISTINCT FROM 'readable'
               OR version.record->>'rights_state' IS DISTINCT FROM 'confirmed'
               OR NOT COALESCE((version.record->>'rights_effective_at')::timestamptz<=pg_catalog.statement_timestamp()
                   AND (version.record->'rights_expires_at'='null'::jsonb
                        OR (version.record->>'rights_expires_at')::timestamptz>pg_catalog.statement_timestamp()),false)
           ) OR EXISTS (
            SELECT 1 FROM unnest(materials) AS selected(ref)
            LEFT JOIN kb_catalog.query_evidence_metadata_v1 AS material
              ON material.space_ref=p_space_ref AND material.record_kind='material' AND material.record_ref=selected.ref::text
            WHERE material.record IS NULL OR NOT (material.record->>'source_version_ref')::uuid=ANY(sources)
           )
        THEN RAISE EXCEPTION USING MESSAGE='evaluation_definition_sources_unavailable'; END IF;
        SELECT array_agg(DISTINCT (version.record->>'source_ref')::uuid ORDER BY (version.record->>'source_ref')::uuid)
          INTO origins FROM kb_catalog.query_evidence_metadata_v1 AS version
         WHERE version.space_ref=p_space_ref AND version.record_kind='source_version'
           AND version.record_ref::uuid=ANY(sources);
        INSERT INTO kb_control.evaluation_definition_object
            (space_ref,dataset_ref,definition_digest,object_kind,object_ref,content_digest,size_bytes,
             source_version_refs,source_refs,material_refs)
        VALUES (p_space_ref,p_dataset_ref,identity,item->>'kind',(item->>'object_ref')::uuid,
            pg_catalog.decode(pg_catalog.substr(item->>'content_digest',8),'hex'),(item->>'size_bytes')::integer,
            sources,origins,materials);
    END LOOP;
    INSERT INTO kb_control.evaluation_dataset(space_ref,dataset_ref,current_definition_digest,current_draft_digest)
      VALUES(p_space_ref,p_dataset_ref,head,identity)
      ON CONFLICT (space_ref,dataset_ref) DO UPDATE SET current_draft_digest=EXCLUDED.current_draft_digest;
    -- 只推进草稿引用。完整对象与人工确认到齐后，才能推进已确认定义。
    RETURN false;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.prepare_evaluation_definition_v1(uuid,text,uuid,bytea,bytea,text,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.prepare_evaluation_definition_v1(uuid,text,uuid,bytea,bytea,text,text) TO kb_control_service;

CREATE FUNCTION kb_control.require_evaluation_dataset_scope_v1(p_space_ref uuid,p_organization_context_ref text,
    p_effective_scope_refs text[] DEFAULT '{}'::text[])
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE organization text;
BEGIN
    IF SESSION_USER NOT IN ('kb_control_service','kb_query_reader')
       OR p_organization_context_ref IS NULL OR p_organization_context_ref=''
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_definition_read_forbidden'; END IF;
    SELECT COALESCE(registry.organization_context_ref,p_organization_context_ref) INTO organization
      FROM kb_control.space_registry registry WHERE registry.space_ref=p_space_ref
       AND (registry.audience_kind='platform_public' OR registry.organization_context_ref=p_organization_context_ref
            OR 'knowledge.platform.admin'=ANY(p_effective_scope_refs));
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='evaluation_definition_read_forbidden'; END IF;
    RETURN organization;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.require_evaluation_dataset_scope_v1(uuid,text,text[]) FROM PUBLIC;

CREATE FUNCTION kb_control.read_evaluation_definition_v1(p_space_ref uuid,p_organization_context_ref text,
    p_dataset_ref uuid,p_definition_digest bytea)
RETURNS TABLE(definition_canonical_bytes bytea,predecessor_digest bytea,created_by text,
    created_by_identity_source text,created_at timestamptz,confirmed_by_identity_source text,
    confirmed_by text,published_at timestamptz,current_definition_digest bytea,
    current_draft_digest bytea,content_ready boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    PERFORM kb_control.require_evaluation_dataset_scope_v1(p_space_ref,p_organization_context_ref);
    RETURN QUERY SELECT revision.definition_canonical_bytes,revision.predecessor_digest,revision.created_by,
      revision.created_by_identity_source,revision.created_at,revision.confirmed_by_identity_source,
      revision.confirmed_by,revision.published_at,dataset.current_definition_digest,dataset.current_draft_digest,
      NOT EXISTS(SELECT 1 FROM kb_control.evaluation_definition_object AS reference
          LEFT JOIN kb_control.evaluation_content AS content
            ON content.space_ref=reference.space_ref AND content.content_digest=reference.content_digest
          WHERE (reference.space_ref,reference.dataset_ref,reference.definition_digest)=
                (revision.space_ref,revision.dataset_ref,revision.definition_digest)
            AND (content.content_digest IS NULL OR reference.retired_at IS NOT NULL))
      FROM kb_control.evaluation_definition AS revision LEFT JOIN kb_control.evaluation_dataset AS dataset
        ON (dataset.space_ref,dataset.dataset_ref)=(revision.space_ref,revision.dataset_ref)
     WHERE (revision.space_ref,revision.dataset_ref,revision.definition_digest)=
        (p_space_ref,p_dataset_ref,coalesce(p_definition_digest,
            CASE WHEN SESSION_USER='kb_control_service' THEN dataset.current_draft_digest END,
            dataset.current_definition_digest));
    IF NOT FOUND AND p_definition_digest IS NOT NULL THEN
        RAISE EXCEPTION USING MESSAGE='evaluation_definition_missing';
    END IF;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.read_evaluation_definition_v1(uuid,text,uuid,bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_evaluation_definition_v1(uuid,text,uuid,bytea) TO kb_control_service,kb_query_reader;

CREATE FUNCTION kb_control.read_evaluation_object_v1(p_space_ref uuid,p_organization_context_ref text,
    p_dataset_ref uuid,p_definition_digest bytea,p_kind text,p_object_ref uuid)
RETURNS SETOF kb_control.evaluation_definition_object LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    PERFORM kb_control.require_evaluation_dataset_scope_v1(p_space_ref,p_organization_context_ref);
    RETURN QUERY SELECT item.* FROM kb_control.evaluation_definition_object AS item
      WHERE (item.space_ref,item.dataset_ref,item.definition_digest,item.object_kind,item.object_ref)=
          (p_space_ref,p_dataset_ref,p_definition_digest,p_kind,p_object_ref) AND item.retired_at IS NULL
        AND EXISTS(SELECT 1 FROM kb_control.evaluation_definition AS definition
            WHERE (definition.space_ref,definition.dataset_ref,definition.definition_digest)=
                  (p_space_ref,p_dataset_ref,p_definition_digest)
              AND (definition.published_at IS NOT NULL OR SESSION_USER='kb_control_service'));
END;
$$;
REVOKE ALL ON FUNCTION kb_control.read_evaluation_object_v1(uuid,text,uuid,bytea,text,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_evaluation_object_v1(uuid,text,uuid,bytea,text,uuid) TO kb_control_service,kb_query_reader;

CREATE FUNCTION kb_control.evaluation_sources_available_v1(p_space_ref uuid,p_sources uuid[],p_retention boolean)
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE previous_space text:=pg_catalog.current_setting('kb_control.space_ref',true); available boolean;
    scope_changed boolean:=previous_space IS DISTINCT FROM p_space_ref::text;
BEGIN
    -- 可读性和保留判断都按显式空间读取；缺少上层会话设置不能被误判为正文没有合法引用。
    IF p_space_ref IS NULL THEN RAISE EXCEPTION USING MESSAGE='evaluation_source_space_missing'; END IF;
    IF scope_changed THEN PERFORM pg_catalog.set_config('kb_control.space_ref',p_space_ref::text,true); END IF;
    SELECT COALESCE(cardinality(p_sources)>0,false) AND NOT EXISTS (
        SELECT 1 FROM unnest(p_sources) AS selected(ref)
        LEFT JOIN kb_catalog.query_evidence_metadata_v1 AS version
          ON version.space_ref=p_space_ref AND version.record_kind='source_version' AND version.record_ref=selected.ref::text
        LEFT JOIN kb_catalog.query_evidence_metadata_v1 AS source
          ON source.space_ref=p_space_ref AND source.record_kind='source' AND source.record_ref=version.record->>'source_ref'
        WHERE version.record IS NULL OR source.record IS NULL
           OR NOT COALESCE(source.record->>'access_state'='readable' OR (p_retention
                AND source.record->>'access_state'='recycled'
                AND (source.record->>'purge_after')::timestamptz>statement_timestamp()),false)
           OR version.record->>'access_state' IS DISTINCT FROM 'readable'
           OR version.record->>'rights_state' IS DISTINCT FROM 'confirmed'
           OR NOT COALESCE((version.record->>'rights_effective_at')::timestamptz<=statement_timestamp()
               AND (version.record->'rights_expires_at'='null'::jsonb
                    OR (version.record->>'rights_expires_at')::timestamptz>statement_timestamp()),false)
    ) INTO available;
    IF scope_changed THEN PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(previous_space,''),true); END IF;
    RETURN available;
EXCEPTION WHEN OTHERS THEN
    IF scope_changed THEN PERFORM pg_catalog.set_config('kb_control.space_ref',COALESCE(previous_space,''),true); END IF;
    RAISE;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.evaluation_sources_available_v1(uuid,uuid[],boolean) FROM PUBLIC;

CREATE FUNCTION kb_control.evaluation_content_retained_v1(p_space_ref uuid,p_digest bytea)
RETURNS boolean LANGUAGE sql SECURITY DEFINER SET search_path TO '' AS $$
    SELECT EXISTS(SELECT 1 FROM kb_control.evaluation_definition_object AS item
        WHERE item.space_ref=p_space_ref AND item.content_digest=p_digest AND item.retired_at IS NULL
          AND kb_control.evaluation_sources_available_v1(p_space_ref,item.source_version_refs,true))
      OR EXISTS(SELECT 1 FROM kb_control.evaluation_run_axis AS item
        WHERE item.space_ref=p_space_ref AND item.content_digest=p_digest AND item.retired_at IS NULL
          AND kb_control.evaluation_sources_available_v1(p_space_ref,item.source_version_refs,true));
$$;
REVOKE ALL ON FUNCTION kb_control.evaluation_content_retained_v1(uuid,bytea) FROM PUBLIC;

CREATE FUNCTION kb_control.lock_evaluation_definition_v1(p_space_ref uuid,p_organization_context_ref text,
    p_dataset_ref uuid,p_digest bytea)
RETURNS kb_control.evaluation_definition LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE registry kb_control.space_registry%ROWTYPE; definition kb_control.evaluation_definition%ROWTYPE;
BEGIN
    IF SESSION_USER<>'kb_control_service' OR p_organization_context_ref IS NULL OR p_organization_context_ref=''
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_definition_write_forbidden'; END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock_shared(1230263115, 1112944691);
    SELECT * INTO STRICT registry FROM kb_control.space_registry WHERE space_ref=p_space_ref FOR UPDATE;
    IF registry.state<>'active' OR (registry.audience_kind='organization_private'
        AND registry.organization_context_ref<>p_organization_context_ref)
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_definition_space_unavailable'; END IF;
    PERFORM pg_catalog.set_config('kb_control.space_ref',p_space_ref::text,true);
    SELECT * INTO STRICT definition FROM kb_control.evaluation_definition
     WHERE (space_ref,dataset_ref,definition_digest)=(p_space_ref,p_dataset_ref,p_digest);
    RETURN definition;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.lock_evaluation_definition_v1(uuid,text,uuid,bytea) FROM PUBLIC;

CREATE FUNCTION kb_control.save_evaluation_objects_v1(p_space_ref uuid,p_organization_context_ref text,
    p_dataset_ref uuid,p_digest bytea,p_objects bytea[])
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE definition kb_control.evaluation_definition%ROWTYPE; raw bytea; identity bytea; previous bytea;
BEGIN
    IF p_objects IS NULL OR cardinality(p_objects) NOT BETWEEN 1 AND 50 OR array_position(p_objects,NULL) IS NOT NULL
       OR (SELECT COALESCE(sum(octet_length(item)),0) FROM unnest(p_objects) AS item)>1048576
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_object_batch_invalid'; END IF;
    definition:=kb_control.lock_evaluation_definition_v1(p_space_ref,p_organization_context_ref,p_dataset_ref,p_digest);
    IF definition.published_at IS NOT NULL
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_definition_already_published'; END IF;
    IF NOT EXISTS(SELECT 1 FROM kb_control.evaluation_dataset
        WHERE (space_ref,dataset_ref,current_draft_digest)=(p_space_ref,p_dataset_ref,p_digest))
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_definition_revision_conflict'; END IF;
    FOREACH raw IN ARRAY p_objects LOOP
        identity:=pg_catalog.sha256(raw);
        IF octet_length(raw)<1 OR kb_catalog.canonical_json_v1(convert_from(raw,'UTF8')::jsonb)<>raw
           OR NOT EXISTS(SELECT 1 FROM kb_control.evaluation_definition_object AS item
              WHERE (item.space_ref,item.dataset_ref,item.definition_digest)=(p_space_ref,p_dataset_ref,p_digest)
                AND item.content_digest=identity AND item.size_bytes=octet_length(raw))
           OR EXISTS(SELECT 1 FROM kb_control.evaluation_definition_object AS item
              WHERE (item.space_ref,item.dataset_ref,item.definition_digest)=(p_space_ref,p_dataset_ref,p_digest)
                AND item.content_digest=identity AND (item.retired_at IS NOT NULL
                   OR NOT kb_control.evaluation_sources_available_v1(p_space_ref,item.source_version_refs,false)))
        THEN RAISE EXCEPTION USING MESSAGE='evaluation_object_unavailable'; END IF;
        INSERT INTO kb_control.evaluation_content VALUES(p_space_ref,identity,raw)
            ON CONFLICT (space_ref,content_digest) DO NOTHING;
        SELECT canonical_bytes INTO STRICT previous FROM kb_control.evaluation_content
         WHERE space_ref=p_space_ref AND content_digest=identity;
        IF previous<>raw THEN RAISE EXCEPTION USING MESSAGE='evaluation_object_identity_mismatch'; END IF;
    END LOOP;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.save_evaluation_objects_v1(uuid,text,uuid,bytea,bytea[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.save_evaluation_objects_v1(uuid,text,uuid,bytea,bytea[]) TO kb_control_service;

CREATE FUNCTION kb_control.confirm_evaluation_definition_v1(p_space_ref uuid,p_organization_context_ref text,
    p_dataset_ref uuid,p_digest bytea,p_identity_source text,p_user_account_ref text,p_departments text[],p_positions text[],p_scopes text[],
    p_access_expires_at timestamptz)
RETURNS bytea LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE definition kb_control.evaluation_definition%ROWTYPE; head bytea; draft_head bytea; sources uuid[]; materials uuid[];
    resolved_organization text;
BEGIN
    resolved_organization:=kb_control.require_evaluation_dataset_scope_v1(
        p_space_ref,p_organization_context_ref,p_scopes);
    definition:=kb_control.lock_evaluation_definition_v1(p_space_ref,resolved_organization,p_dataset_ref,p_digest);
    IF COALESCE(p_identity_source NOT IN ('workbench'),true)
       OR p_user_account_ref IS NULL OR p_user_account_ref !~ '^[A-Za-z0-9_-]{1,128}$'
       OR p_access_expires_at IS NULL OR NOT isfinite(p_access_expires_at)
       OR statement_timestamp()>=p_access_expires_at OR p_access_expires_at>statement_timestamp()+interval '60 seconds'
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_object_access_unavailable'; END IF;
    -- 已受理请求重传只返回原结果，不覆盖后来启用的定义，也不重新写入已经删除的正文。
    IF definition.published_at IS NOT NULL THEN RETURN p_digest; END IF;
    SELECT current_definition_digest,current_draft_digest INTO head,draft_head FROM kb_control.evaluation_dataset
     WHERE (space_ref,dataset_ref)=(p_space_ref,p_dataset_ref);
    IF head IS DISTINCT FROM definition.base_published_digest OR draft_head IS DISTINCT FROM p_digest
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_definition_revision_conflict'; END IF;
    IF EXISTS(SELECT 1 FROM kb_control.evaluation_definition_object AS item
         LEFT JOIN kb_control.evaluation_content AS content
           ON content.space_ref=item.space_ref AND content.content_digest=item.content_digest
         WHERE (item.space_ref,item.dataset_ref,item.definition_digest)=(p_space_ref,p_dataset_ref,p_digest)
           AND (content.content_digest IS NULL OR item.retired_at IS NOT NULL
             OR octet_length(content.canonical_bytes)<>item.size_bytes
             OR NOT kb_control.evaluation_sources_available_v1(p_space_ref,item.source_version_refs,false)))
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_definition_incomplete'; END IF;
    SELECT array_agg(DISTINCT ref ORDER BY ref) INTO sources
      FROM kb_control.evaluation_definition_object AS item CROSS JOIN LATERAL unnest(item.source_version_refs) AS ref
     WHERE (item.space_ref,item.dataset_ref,item.definition_digest)=(p_space_ref,p_dataset_ref,p_digest);
    SELECT COALESCE(array_agg(DISTINCT ref ORDER BY ref),ARRAY[]::uuid[]) INTO materials
      FROM kb_control.evaluation_definition_object AS item CROSS JOIN LATERAL unnest(item.material_refs) AS ref
     WHERE (item.space_ref,item.dataset_ref,item.definition_digest)=(p_space_ref,p_dataset_ref,p_digest);
    -- 确认的是这份清单及其实际资料，不能沿用拟稿时的账户、ACL 或权利快照。
    PERFORM kb_control.require_evaluation_content_access_v1(p_space_ref,p_organization_context_ref,sources,materials,p_identity_source,p_user_account_ref,
        p_departments,p_positions,p_scopes,p_access_expires_at);
    UPDATE kb_control.evaluation_definition SET published_at=clock_timestamp(),
        confirmed_by_identity_source=p_identity_source,confirmed_by=p_user_account_ref
     WHERE (space_ref,dataset_ref,definition_digest)=(p_space_ref,p_dataset_ref,p_digest);
    UPDATE kb_control.evaluation_dataset SET current_definition_digest=p_digest,current_draft_digest=NULL
      WHERE (space_ref,dataset_ref)=(p_space_ref,p_dataset_ref);
    RETURN p_digest;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.confirm_evaluation_definition_v1(uuid,text,uuid,bytea,text,text,text[],text[],text[],timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.confirm_evaluation_definition_v1(uuid,text,uuid,bytea,text,text,text[],text[],text[],timestamptz) TO kb_control_service;

CREATE FUNCTION kb_control.require_evaluation_content_access_v1(p_space_ref uuid,p_organization_context_ref text,p_source_versions uuid[],
    p_materials uuid[],p_identity_source text,p_user_account_ref text,p_departments text[],p_positions text[],p_scopes text[],
    p_access_expires_at timestamptz)
RETURNS timestamptz LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE audience text; denied boolean; acl_expires_at timestamptz; source_expires_at timestamptz; organization text; actor jsonb; managed boolean;
BEGIN
    IF COALESCE(p_identity_source NOT IN ('workbench'),true)
       OR p_user_account_ref IS NULL OR p_user_account_ref='' OR p_departments IS NULL OR p_positions IS NULL OR p_scopes IS NULL
       OR array_position(p_departments,NULL) IS NOT NULL OR array_position(p_positions,NULL) IS NOT NULL
       OR array_position(p_scopes,NULL) IS NOT NULL OR p_access_expires_at IS NULL
       OR NOT isfinite(p_access_expires_at) OR statement_timestamp()>=p_access_expires_at
       OR p_access_expires_at>statement_timestamp()+interval '60 seconds'
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_object_access_unavailable'; END IF;
    IF p_materials IS NULL OR array_position(p_materials,NULL) IS NOT NULL
       OR NOT EXISTS(SELECT 1 FROM kb_control.space_registry WHERE space_ref=p_space_ref AND state='active')
       OR NOT kb_control.evaluation_sources_available_v1(p_space_ref,p_source_versions,false)
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_object_unavailable'; END IF;
    SELECT audience_kind,organization_context_ref INTO STRICT audience,organization
      FROM kb_control.space_registry WHERE space_ref=p_space_ref;
    actor:=jsonb_build_object('identity_source',p_identity_source,'user_account_ref',p_user_account_ref,
        'organization_context_ref',p_organization_context_ref,'department_refs',p_departments,
        'position_refs',p_positions,'effective_scope_refs',p_scopes);
    managed:='knowledge.platform.admin'=ANY(p_scopes) OR ('knowledge.organization.admin'=ANY(p_scopes)
        AND audience='organization_private' AND organization=p_organization_context_ref);
    SELECT bool_or(policy.acl_policy_ref IS NULL OR NOT kb_control.actor_policy_allows_v1(
            p_space_ref,policy.acl_policy_ref,policy.policy_version,actor)),
        CASE WHEN managed THEN NULL ELSE min(policy.expires_at) END INTO denied,acl_expires_at
      FROM unnest(p_materials) AS selected(ref)
        LEFT JOIN kb_catalog.query_evidence_metadata_v1 AS binding
          ON binding.space_ref=p_space_ref AND binding.record_kind='material_acl_binding' AND binding.record_ref=selected.ref::text
        LEFT JOIN kb_control.acl_policy AS policy
          ON policy.space_ref=p_space_ref AND policy.acl_policy_ref=(binding.record->>'acl_policy_ref')::uuid
            AND policy.policy_version=(binding.record->>'acl_policy_version')::bigint;
    IF denied THEN RAISE EXCEPTION USING MESSAGE='evaluation_object_access_unavailable'; END IF;
    SELECT min((version.record->>'rights_expires_at')::timestamptz) INTO source_expires_at
      FROM unnest(p_source_versions) AS selected(ref)
      JOIN kb_catalog.query_evidence_metadata_v1 AS version ON version.space_ref=p_space_ref
        AND version.record_kind='source_version' AND version.record_ref=selected.ref::text;
    RETURN LEAST(p_access_expires_at,acl_expires_at,source_expires_at);
END;
$$;
REVOKE ALL ON FUNCTION kb_control.require_evaluation_content_access_v1(uuid,text,uuid[],uuid[],text,text,text[],text[],text[],timestamptz) FROM PUBLIC;

CREATE FUNCTION kb_control.authorize_evaluation_content_v1(p_space_ref uuid,p_organization_context_ref text,
    p_dataset_ref uuid,p_digest bytea,p_kind text,p_object_ref uuid,p_identity_source text,p_user_account_ref text,
    p_departments text[],p_positions text[],p_scopes text[],p_access_expires_at timestamptz)
RETURNS TABLE(content_digest bytea,access_revision bigint,access_expires_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE item kb_control.evaluation_definition_object%ROWTYPE; expires_at timestamptz;
    resolved_organization text;
BEGIN
    resolved_organization:=kb_control.require_evaluation_dataset_scope_v1(
        p_space_ref,p_organization_context_ref,p_scopes);
    PERFORM pg_catalog.set_config('kb_control.space_ref',p_space_ref::text,true);
    SELECT * INTO item FROM kb_control.read_evaluation_object_v1(
        p_space_ref,resolved_organization,p_dataset_ref,p_digest,p_kind,p_object_ref);
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='evaluation_object_unavailable'; END IF;
    expires_at:=kb_control.require_evaluation_content_access_v1(p_space_ref,p_organization_context_ref,item.source_version_refs,item.material_refs,
        p_identity_source,p_user_account_ref,p_departments,p_positions,p_scopes,p_access_expires_at);
    RETURN QUERY SELECT content.content_digest,space.access_revision,expires_at
      FROM kb_control.evaluation_content AS content JOIN kb_control.space_registry AS space
        ON space.space_ref=content.space_ref
     WHERE content.space_ref=p_space_ref AND content.content_digest=item.content_digest;
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='evaluation_object_unavailable'; END IF;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.authorize_evaluation_content_v1(uuid,text,uuid,bytea,text,uuid,text,text,text[],text[],text[],timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.authorize_evaluation_content_v1(uuid,text,uuid,bytea,text,uuid,text,text,text[],text[],text[],timestamptz) TO kb_control_service,kb_query_reader;

CREATE FUNCTION kb_control.read_evaluation_content_v1(p_space_ref uuid,p_organization_context_ref text,
    p_dataset_ref uuid,p_digest bytea,p_kind text,p_object_ref uuid,p_identity_source text,p_user_account_ref text,
    p_departments text[],p_positions text[],p_scopes text[],p_access_expires_at timestamptz)
RETURNS TABLE(canonical_bytes bytea,access_revision bigint,access_expires_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    RETURN QUERY SELECT content.canonical_bytes,checked.access_revision,checked.access_expires_at
      FROM kb_control.authorize_evaluation_content_v1(p_space_ref,p_organization_context_ref,p_dataset_ref,p_digest,
          p_kind,p_object_ref,p_identity_source,p_user_account_ref,p_departments,p_positions,p_scopes,p_access_expires_at) AS checked
      JOIN kb_control.evaluation_content AS content
        ON content.space_ref=p_space_ref AND content.content_digest=checked.content_digest;
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='evaluation_object_unavailable'; END IF;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.read_evaluation_content_v1(uuid,text,uuid,bytea,text,uuid,text,text,text[],text[],text[],timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_evaluation_content_v1(uuid,text,uuid,bytea,text,uuid,text,text,text[],text[],text[],timestamptz) TO kb_control_service,kb_query_reader;

CREATE FUNCTION kb_control.read_calibration_target_v1(
    p_space_ref uuid,p_version_ref uuid,p_dataset_ref uuid,p_definition_digest bytea)
RETURNS TABLE(built_access_revision bigint,build_input_digest bytea,retrieval_manifest_digest bytea,
    operation_ref uuid,organization_context_ref text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE previous_space text:=current_setting('kb_control.space_ref',true); original_organization text;
    original_scopes text[];
BEGIN
    IF SESSION_USER<>'kb_control_service' THEN
        RAISE EXCEPTION USING MESSAGE='calibration_target_unavailable'; END IF;
    PERFORM set_config('kb_control.space_ref',p_space_ref::text,true);
    -- 评测目录取空间组织；公共空间使用原构建主体组织，操作者身份仍由原操作核对。
    SELECT operation.accepted_authority#>>'{actor,organization_context_ref}',
        ARRAY(SELECT jsonb_array_elements_text(operation.accepted_authority#>'{actor,effective_scope_refs}'))
      INTO original_organization,original_scopes
      FROM kb_control.knowledge_version AS version
      JOIN kb_control.operation AS operation ON operation.operation_ref=version.created_operation_ref
        AND operation.space_ref=version.space_ref AND operation.command_type='knowledge_version.build.v1'
     WHERE version.space_ref=p_space_ref AND version.knowledge_version_ref=p_version_ref;
    IF original_organization IS NULL THEN
        RAISE EXCEPTION USING MESSAGE='calibration_target_unavailable'; END IF;
    original_organization:=kb_control.require_evaluation_dataset_scope_v1(
        p_space_ref,original_organization,original_scopes);
    -- 校准只读已完成构建的封存版本与已发布开发集，不领取原评测任务。
    RETURN QUERY SELECT version.built_access_revision,version.build_input_digest,
        decode(manifest.record->>'manifest_digest_hex','hex'),version.created_operation_ref,original_organization
      FROM kb_control.knowledge_version AS version
      JOIN kb_control.build_attempt AS attempt ON attempt.space_ref=version.space_ref
        AND attempt.attempt_ref=version.accepted_attempt_ref AND attempt.knowledge_version_ref=version.knowledge_version_ref
      JOIN kb_catalog.query_retrieval_metadata_v1 AS manifest ON manifest.space_ref=version.space_ref
        AND manifest.record_kind='retrieval_manifest' AND manifest.record_ref=attempt.retrieval_manifest_ref::text
      JOIN kb_control.evaluation_definition AS definition ON definition.space_ref=version.space_ref
        AND definition.dataset_ref=p_dataset_ref AND definition.definition_digest=p_definition_digest
     WHERE version.space_ref=p_space_ref AND version.knowledge_version_ref=p_version_ref
       AND version.state IN ('ready','active','inactive')
       AND attempt.created_operation_ref=version.created_operation_ref AND attempt.state='succeeded'
       AND manifest.record->>'knowledge_version_ref'=version.knowledge_version_ref::text
       AND manifest.record->>'attempt_ref'=attempt.attempt_ref::text
       AND manifest.record->>'collection_ref'=version.collection_ref
       AND definition.published_at IS NOT NULL
       AND convert_from(definition.definition_canonical_bytes,'UTF8')::jsonb
           #>> '{dataset_manifest,dataset_role}'='internal_development';
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='calibration_target_unavailable'; END IF;
    PERFORM set_config('kb_control.space_ref',COALESCE(previous_space,''),true);
EXCEPTION WHEN OTHERS THEN
    PERFORM set_config('kb_control.space_ref',COALESCE(previous_space,''),true);
    RAISE;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.read_calibration_target_v1(uuid,uuid,uuid,bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_calibration_target_v1(uuid,uuid,uuid,bytea) TO kb_control_service;

CREATE FUNCTION kb_control.read_evaluation_execution_input_v1(p_outbox_ref uuid,p_operation_ref uuid,
    p_attempt_count integer,p_claimed_at timestamptz,p_payload bytea,p_organization_context_ref text)
RETURNS TABLE(space_ref uuid,knowledge_version_ref uuid,built_access_revision bigint,build_input_digest bytea,
    retrieval_manifest_digest bytea,dataset_ref uuid,definition_digest bytea)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE task kb_control.outbox%ROWTYPE; previous_space text:=current_setting('kb_control.space_ref',true);
BEGIN
    IF SESSION_USER<>'kb_control_service' OR p_attempt_count IS NULL OR p_attempt_count<1
       OR p_claimed_at IS NULL OR p_payload IS NULL OR octet_length(p_payload) NOT BETWEEN 1 AND 65536
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_run_task_conflict'; END IF;
    SELECT * INTO task FROM kb_control.outbox WHERE outbox_ref=p_outbox_ref;
    IF NOT FOUND OR task.operation_ref IS DISTINCT FROM p_operation_ref
       OR task.task_type<>'kb-release-evaluation-once' OR task.state<>'running'
       OR task.attempt_count<>p_attempt_count
       OR (task.payload#>>'{reconciliation,claimed_at}')::timestamptz IS DISTINCT FROM p_claimed_at
       OR kb_catalog.canonical_json_v1(task.payload-'reconciliation') IS DISTINCT FROM p_payload
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_run_task_conflict'; END IF;
    PERFORM kb_control.require_evaluation_dataset_scope_v1(task.space_ref,p_organization_context_ref);
    PERFORM set_config('kb_control.space_ref',task.space_ref::text,true);
    -- 开发评测只读取独立评测操作绑定的已封存构建。
    RETURN QUERY SELECT version.space_ref,version.knowledge_version_ref,version.built_access_revision,
        version.build_input_digest,decode(manifest.record->>'manifest_digest_hex','hex'),
        definition.dataset_ref,definition.definition_digest
      FROM kb_control.knowledge_version AS version
      JOIN kb_control.build_attempt AS attempt ON attempt.space_ref=version.space_ref
        AND attempt.attempt_ref=version.accepted_attempt_ref AND attempt.knowledge_version_ref=version.knowledge_version_ref
      JOIN kb_catalog.query_retrieval_metadata_v1 AS manifest ON manifest.space_ref=version.space_ref
        AND manifest.record_kind='retrieval_manifest' AND manifest.record_ref=attempt.retrieval_manifest_ref::text
      JOIN kb_control.evaluation_definition AS definition ON definition.space_ref=version.space_ref
        AND definition.dataset_ref::text=task.payload->>'evaluation_dataset_ref'
        AND 'sha256:'||encode(definition.definition_digest,'hex')=task.payload->>'evaluation_definition_digest'
      JOIN kb_control.operation AS evaluation_operation ON evaluation_operation.operation_ref=task.operation_ref
     WHERE version.space_ref=task.space_ref AND version.knowledge_version_ref::text=task.payload->>'knowledge_version_ref'
       AND evaluation_operation.command_type='knowledge_version.evaluate.v1'
       AND version.state IN ('ready','active','inactive')
       AND version.built_access_revision::text=task.payload->>'built_access_revision'
       AND attempt.attempt_ref::text=task.payload->>'attempt_ref'
       AND attempt.retrieval_manifest_ref::text=task.payload->>'retrieval_manifest_ref'
       AND attempt.created_operation_ref=version.created_operation_ref AND attempt.state='succeeded'
       AND manifest.record->>'knowledge_version_ref'=version.knowledge_version_ref::text
       AND manifest.record->>'attempt_ref'=attempt.attempt_ref::text
       AND manifest.record->>'collection_ref'=version.collection_ref AND definition.published_at IS NOT NULL;
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='evaluation_run_task_conflict'; END IF;
    PERFORM set_config('kb_control.space_ref',COALESCE(previous_space,''),true);
EXCEPTION WHEN OTHERS THEN
    PERFORM set_config('kb_control.space_ref',COALESCE(previous_space,''),true);
    RAISE;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.read_evaluation_execution_input_v1(uuid,uuid,integer,timestamptz,bytea,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_evaluation_execution_input_v1(uuid,uuid,integer,timestamptz,bytea,text) TO kb_control_service;

CREATE FUNCTION kb_control.begin_evaluation_run_v1(p_space_ref uuid,p_organization_context_ref text,p_run_ref uuid,
    p_dataset_ref uuid,p_definition_digest bytea,p_target bytea,p_policy bytea,p_authority_source text,
    p_created_by_identity_source text,p_created_by text,p_scopes text[])
RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE definition kb_control.evaluation_definition%ROWTYPE; task kb_control.outbox%ROWTYPE;
    previous kb_control.evaluation_run%ROWTYPE; target jsonb; policy jsonb;
BEGIN
    definition:=kb_control.lock_evaluation_definition_v1(p_space_ref,
        kb_control.require_evaluation_dataset_scope_v1(p_space_ref,p_organization_context_ref,p_scopes),p_dataset_ref,p_definition_digest);
    IF convert_from(definition.definition_canonical_bytes,'UTF8')::jsonb
       #>> '{dataset_manifest,dataset_role}' IS DISTINCT FROM 'version_evaluation'
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_dataset_role_invalid'; END IF;
    IF definition.published_at IS NULL OR p_target IS NULL OR octet_length(p_target) NOT BETWEEN 1 AND 16384
       OR p_policy IS NULL OR octet_length(p_policy) NOT BETWEEN 1 AND 65536
       OR p_authority_source IS NULL OR p_authority_source NOT IN ('application','workbench')
       OR COALESCE(p_created_by_identity_source NOT IN ('workbench'),true)
        OR p_created_by_identity_source<>'workbench'
       OR p_created_by IS NULL OR p_created_by !~ '^[A-Za-z0-9_-]{1,128}$'
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_run_input_invalid'; END IF;
    target:=convert_from(p_target,'UTF8')::jsonb;
    policy:=convert_from(p_policy,'UTF8')::jsonb;
    IF kb_catalog.canonical_json_v1(target)<>p_target OR target->>'space_ref' IS DISTINCT FROM p_space_ref::text
       OR kb_catalog.canonical_json_v1(policy)<>p_policy
       OR policy->>'schema_version' IS DISTINCT FROM 'kb.evaluation-policy/1'
       OR policy->>'evaluator_artifact_digest' IS DISTINCT FROM target->>'implementation_artifact_digest'
       OR policy->>'evaluation_policy_digest' IS DISTINCT FROM
          'sha256:'||encode(sha256(kb_catalog.canonical_json_v1(policy-'evaluation_policy_digest')),'hex')
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_run_input_invalid'; END IF;
    SELECT * INTO previous FROM kb_control.evaluation_run WHERE (space_ref,run_ref)=(p_space_ref,p_run_ref);
    IF FOUND THEN
        IF (previous.dataset_ref,previous.definition_digest,previous.target_canonical_bytes,previous.policy_canonical_bytes,
            previous.authority_source,previous.created_by_identity_source,previous.created_by) IS DISTINCT FROM
           (p_dataset_ref,p_definition_digest,p_target,p_policy,p_authority_source,
            p_created_by_identity_source,p_created_by)
        THEN RAISE EXCEPTION USING MESSAGE='evaluation_run_identity_conflict'; END IF;
        RETURN false;
    END IF;
    PERFORM kb_control.require_evaluation_target_v1(target);
    -- 评测操作有自己的任务；构建成功不能暗中产生或领取评测任务。
    SELECT pending.* INTO task FROM kb_control.outbox AS pending
      JOIN kb_control.knowledge_version AS version ON version.space_ref=pending.space_ref
        AND version.knowledge_version_ref::text=target->>'knowledge_version_ref'
      JOIN kb_control.operation AS evaluation_operation ON evaluation_operation.operation_ref=pending.operation_ref
     WHERE evaluation_operation.command_type='knowledge_version.evaluate.v1'
       AND version.state IN ('ready','active','inactive')
       AND pending.outbox_ref=p_run_ref FOR UPDATE OF pending;
    IF NOT FOUND OR task.space_ref IS DISTINCT FROM p_space_ref OR task.task_type<>'kb-release-evaluation-once'
       OR task.state<>'running' OR task.payload->>'knowledge_version_ref' IS DISTINCT FROM target->>'knowledge_version_ref'
       OR task.payload->>'built_access_revision' IS DISTINCT FROM target->>'built_access_revision'
       OR task.payload->>'evaluation_dataset_ref' IS DISTINCT FROM p_dataset_ref::text
       OR task.payload->>'evaluation_definition_digest' IS DISTINCT FROM 'sha256:'||encode(p_definition_digest,'hex')
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_run_task_conflict'; END IF;
    INSERT INTO kb_control.evaluation_run(space_ref,run_ref,claim_attempt_count,dataset_ref,definition_digest,target_canonical_bytes,
        policy_canonical_bytes,authority_source,created_by_identity_source,created_by)
    VALUES(p_space_ref,p_run_ref,task.attempt_count,p_dataset_ref,p_definition_digest,p_target,p_policy,
           p_authority_source,p_created_by_identity_source,p_created_by);
    RETURN true;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.begin_evaluation_run_v1(uuid,text,uuid,uuid,bytea,bytea,bytea,text,text,text,text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.begin_evaluation_run_v1(uuid,text,uuid,uuid,bytea,bytea,bytea,text,text,text,text[]) TO kb_control_service;

CREATE FUNCTION kb_control.lock_evaluation_run_v1(p_space_ref uuid,p_organization_context_ref text,p_run_ref uuid)
RETURNS kb_control.evaluation_run LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE run kb_control.evaluation_run%ROWTYPE;
BEGIN
    -- 关闭空间仍须完成失败与清理；新定义登记、正文读取和成功采纳另行检查可用状态。
    IF SESSION_USER<>'kb_control_service' THEN RAISE EXCEPTION USING MESSAGE='evaluation_run_write_forbidden'; END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock_shared(1230263115,1112944691);
    PERFORM 1 FROM kb_control.space_registry WHERE space_ref=p_space_ref FOR UPDATE;
    PERFORM kb_control.require_evaluation_dataset_scope_v1(p_space_ref,p_organization_context_ref);
    PERFORM pg_catalog.set_config('kb_control.space_ref',p_space_ref::text,true);
    SELECT * INTO STRICT run FROM kb_control.evaluation_run WHERE (space_ref,run_ref)=(p_space_ref,p_run_ref) FOR UPDATE;
    RETURN run;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.lock_evaluation_run_v1(uuid,text,uuid) FROM PUBLIC;

CREATE FUNCTION kb_control.save_evaluation_axis_v1(p_space_ref uuid,p_organization_context_ref text,p_run_ref uuid,
    p_record bytea,p_identity_source text,p_user_account_ref text,p_departments text[],p_positions text[],p_scopes text[],p_access_expires_at timestamptz)
RETURNS bytea LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE run kb_control.evaluation_run%ROWTYPE; sample kb_control.evaluation_definition_object%ROWTYPE;
    value jsonb; selected_sample_ref uuid; selected_axis text; identity bytea; prior bytea; review_target bytea;
    sources uuid[]; origins uuid[]; materials uuid[]; actual jsonb;
    resolved_organization text;
BEGIN
    resolved_organization:=kb_control.require_evaluation_dataset_scope_v1(
        p_space_ref,p_organization_context_ref,p_scopes);
    run:=kb_control.lock_evaluation_run_v1(p_space_ref,resolved_organization,p_run_ref);
    IF p_record IS NULL OR octet_length(p_record) NOT BETWEEN 1 AND 33554432
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_record_size_invalid'; END IF;
    value:=convert_from(p_record,'UTF8')::jsonb;
    IF kb_catalog.canonical_json_v1(value)<>p_record OR jsonb_typeof(value->'result') IS DISTINCT FROM 'object'
       OR NOT (value ? 'review_material')
       OR ARRAY(SELECT key FROM jsonb_object_keys(value) AS item(key) ORDER BY key)<>ARRAY['result','review_material','task_trace']
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_record_fields_invalid'; END IF;
    selected_sample_ref:=(value#>>'{result,sample_ref}')::uuid; selected_axis:=value#>>'{result,axis_code}'; identity:=sha256(p_record);
    SELECT content_digest INTO prior FROM kb_control.evaluation_run_axis AS item
     WHERE (item.space_ref,item.run_ref,item.sample_ref,item.axis_code)=(p_space_ref,p_run_ref,selected_sample_ref,selected_axis);
    IF FOUND THEN
        IF prior<>identity THEN RAISE EXCEPTION USING MESSAGE='evaluation_axis_identity_conflict'; END IF;
        RETURN prior;
    END IF;
    IF p_identity_source IS DISTINCT FROM run.created_by_identity_source
       OR p_user_account_ref IS DISTINCT FROM run.created_by OR run.execution_finished_at IS NOT NULL
       OR NOT EXISTS(SELECT 1 FROM kb_control.outbox
        WHERE outbox_ref=p_run_ref AND state='running' AND attempt_count=run.claim_attempt_count)
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_run_already_finished'; END IF;
    SELECT * INTO sample FROM kb_control.evaluation_definition_object AS item
     WHERE (item.space_ref,item.dataset_ref,item.definition_digest,item.object_kind,item.object_ref)=
        (p_space_ref,run.dataset_ref,run.definition_digest,'sample',selected_sample_ref) AND item.retired_at IS NULL;
    IF NOT FOUND OR NOT EXISTS(SELECT 1 FROM kb_control.evaluation_content AS content
        WHERE content.space_ref=p_space_ref AND content.content_digest=sample.content_digest
          AND convert_from(content.canonical_bytes,'UTF8')::jsonb->'axis_codes' ? selected_axis)
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_sample_unavailable'; END IF;
    sources:=sample.source_version_refs; materials:=sample.material_refs;
    IF value->'review_material'<>'null'::jsonb THEN
        actual:=value#>'{review_material,evidence,evidence}';
        IF jsonb_typeof(actual) IS DISTINCT FROM 'array' OR jsonb_array_length(actual) NOT BETWEEN 0 AND 960
           OR value#>>'{review_material,target,sample_ref}' IS DISTINCT FROM selected_sample_ref::text
           OR value#>>'{review_material,target,axis_code}' IS DISTINCT FROM selected_axis
           OR value#>>'{review_material,target,sample_digest}' IS DISTINCT FROM 'sha256:'||encode(sample.content_digest,'hex')
           OR value#>>'{review_material,target,output_digest}' IS DISTINCT FROM
                'sha256:'||encode(sha256(kb_catalog.canonical_json_v1(value#>'{review_material,output}')),'hex')
           OR value#>>'{review_material,target,evidence_digest}' IS DISTINCT FROM
                'sha256:'||encode(sha256(kb_catalog.canonical_json_v1(value#>'{review_material,evidence}')),'hex')
           OR EXISTS(SELECT 1 FROM jsonb_array_elements(actual) AS evidence(item)
               LEFT JOIN kb_catalog.query_evidence_metadata_v1 AS material ON material.space_ref=p_space_ref
                 AND material.record_kind='material' AND material.record_ref=item->>'material_ref'
               WHERE item->>'space_ref' IS DISTINCT FROM p_space_ref::text OR material.record IS NULL
                 OR material.record->>'source_version_ref' IS DISTINCT FROM item->>'source_version_ref')
        THEN RAISE EXCEPTION USING MESSAGE='evaluation_record_review_identity_invalid'; END IF;
        SELECT array_agg(DISTINCT ref ORDER BY ref) INTO sources FROM (
            SELECT unnest(sources) AS ref UNION ALL SELECT (item->>'source_version_ref')::uuid FROM jsonb_array_elements(actual) AS evidence(item)
        ) AS selected;
        SELECT array_agg(DISTINCT ref ORDER BY ref) INTO materials FROM (
            SELECT unnest(materials) AS ref UNION ALL SELECT (item->>'material_ref')::uuid FROM jsonb_array_elements(actual) AS evidence(item)
        ) AS selected;
        review_target:=sha256(kb_catalog.canonical_json_v1(value#>'{review_material,target}'));
    END IF;
    PERFORM kb_control.require_evaluation_content_access_v1(p_space_ref,p_organization_context_ref,sources,materials,
        p_identity_source,p_user_account_ref,p_departments,p_positions,p_scopes,p_access_expires_at);
    SELECT array_agg(DISTINCT (version.record->>'source_ref')::uuid ORDER BY (version.record->>'source_ref')::uuid)
      INTO origins FROM unnest(sources) AS selected(ref) JOIN kb_catalog.query_evidence_metadata_v1 AS version
        ON version.space_ref=p_space_ref AND version.record_kind='source_version' AND version.record_ref=ref::text;
    INSERT INTO kb_control.evaluation_content VALUES(p_space_ref,identity,p_record) ON CONFLICT DO NOTHING;
    IF NOT EXISTS(SELECT 1 FROM kb_control.evaluation_content WHERE space_ref=p_space_ref AND content_digest=identity AND canonical_bytes=p_record)
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_object_identity_mismatch'; END IF;
    INSERT INTO kb_control.evaluation_run_axis(space_ref,run_ref,sample_ref,axis_code,content_digest,review_target_digest,
        source_version_refs,source_refs,material_refs) VALUES(p_space_ref,p_run_ref,selected_sample_ref,selected_axis,identity,review_target,sources,origins,materials);
    RETURN identity;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.save_evaluation_axis_v1(uuid,text,uuid,bytea,text,text,text[],text[],text[],timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.save_evaluation_axis_v1(uuid,text,uuid,bytea,text,text,text[],text[],text[],timestamptz) TO kb_control_service;

CREATE FUNCTION kb_control.finish_evaluation_observations_v1(p_space_ref uuid,p_organization_context_ref text,
    p_run_ref uuid,p_failure_code text,p_resources bytea)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE run kb_control.evaluation_run%ROWTYPE; measured jsonb;
BEGIN
    run:=kb_control.lock_evaluation_run_v1(p_space_ref,p_organization_context_ref,p_run_ref);
    IF p_resources IS NOT NULL THEN
        IF octet_length(p_resources) NOT BETWEEN 1 AND 1024
        THEN RAISE EXCEPTION USING MESSAGE='evaluation_resource_measurement_invalid'; END IF;
        measured:=convert_from(p_resources,'UTF8')::jsonb;
        IF jsonb_typeof(measured) IS DISTINCT FROM 'object'
           OR kb_catalog.canonical_json_v1(measured)<>p_resources
           OR ARRAY(SELECT key FROM jsonb_object_keys(measured) AS field(key) ORDER BY key) IS DISTINCT FROM
              ARRAY['finished_boottime_ns','peak_rss_bytes','retrieval_observed_concurrency',
                    'started_boottime_ns','system_cpu_nanoseconds','user_cpu_nanoseconds']::text[]
           OR EXISTS(SELECT 1 FROM jsonb_each(measured) AS field(key,value) WHERE value<>'null'::jsonb
                AND (jsonb_typeof(value)<>'string' OR value#>>'{}' !~ '^(0|[1-9][0-9]{0,19})$'))
        THEN RAISE EXCEPTION USING MESSAGE='evaluation_resource_measurement_invalid'; END IF;
        IF EXISTS(SELECT 1 FROM jsonb_each_text(measured) AS field(key,value)
                  WHERE value::numeric>18446744073709551615)
           OR NOT COALESCE((measured->>'started_boottime_ns')::numeric>0
              AND (measured->>'finished_boottime_ns')::numeric>=(measured->>'started_boottime_ns')::numeric,false)
           OR measured->>'peak_rss_bytes'='0' OR measured->>'retrieval_observed_concurrency'='0'
        THEN RAISE EXCEPTION USING MESSAGE='evaluation_resource_measurement_invalid'; END IF;
    END IF;
    IF run.execution_finished_at IS NOT NULL THEN
        IF (run.failure_code,run.resource_canonical_bytes) IS DISTINCT FROM (p_failure_code,p_resources)
        THEN RAISE EXCEPTION USING MESSAGE='evaluation_run_identity_conflict'; END IF;
        RETURN;
    END IF;
    IF NOT EXISTS(SELECT 1 FROM kb_control.outbox WHERE outbox_ref=p_run_ref AND state='running'
        AND attempt_count=run.claim_attempt_count)
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_run_task_conflict'; END IF;
    IF p_failure_code IS NULL AND EXISTS(
        SELECT 1 FROM kb_control.evaluation_definition_object AS sample
        LEFT JOIN kb_control.evaluation_content AS content ON content.space_ref=sample.space_ref AND content.content_digest=sample.content_digest
        LEFT JOIN LATERAL jsonb_array_elements_text(convert_from(content.canonical_bytes,'UTF8')::jsonb->'axis_codes') AS planned(axis) ON true
        LEFT JOIN kb_control.evaluation_run_axis AS recorded ON recorded.space_ref=p_space_ref AND recorded.run_ref=p_run_ref
           AND recorded.sample_ref=sample.object_ref AND recorded.axis_code=planned.axis
        WHERE (sample.space_ref,sample.dataset_ref,sample.definition_digest,sample.object_kind)=
              (p_space_ref,run.dataset_ref,run.definition_digest,'sample')
          AND (sample.retired_at IS NOT NULL OR content.content_digest IS NULL OR recorded.content_digest IS NULL OR recorded.retired_at IS NOT NULL)
    ) THEN RAISE EXCEPTION USING MESSAGE='evaluation_observations_incomplete'; END IF;
    UPDATE kb_control.evaluation_run SET execution_finished_at=clock_timestamp(),failure_code=p_failure_code,
        resource_canonical_bytes=p_resources
     WHERE (space_ref,run_ref)=(p_space_ref,p_run_ref);
END;
$$;
REVOKE ALL ON FUNCTION kb_control.finish_evaluation_observations_v1(uuid,text,uuid,text,bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.finish_evaluation_observations_v1(uuid,text,uuid,text,bytea) TO kb_control_service;

CREATE FUNCTION kb_control.read_evaluation_run_v1(p_space_ref uuid,p_organization_context_ref text,p_run_ref uuid)
RETURNS kb_control.evaluation_run LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE run kb_control.evaluation_run%ROWTYPE;
BEGIN
    PERFORM kb_control.require_evaluation_dataset_scope_v1(p_space_ref,p_organization_context_ref);
    SELECT * INTO run FROM kb_control.evaluation_run WHERE (space_ref,run_ref)=(p_space_ref,p_run_ref);
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='evaluation_run_unavailable'; END IF;
    RETURN run;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.read_evaluation_run_v1(uuid,text,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_evaluation_run_v1(uuid,text,uuid) TO kb_control_service,kb_query_reader;

-- 身份只覆盖本运行实际观察和所用评阅，不包含空间修订或其他资料。
-- 固定函数也供最终采纳事务复核；读适配器自行保持只读事务，范围判断不绑定事务模式。
CREATE FUNCTION kb_control.read_evaluation_review_input_v1(p_space_ref uuid,p_organization_context_ref text,p_run_ref uuid)
RETURNS bytea LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE run kb_control.evaluation_run%ROWTYPE; records jsonb;
BEGIN
    run:=kb_control.read_evaluation_run_v1(p_space_ref,p_organization_context_ref,p_run_ref);
    SELECT COALESCE(jsonb_agg(jsonb_build_object(
        'sample_ref',axis.sample_ref,'axis_code',axis.axis_code,
        'record_digest','sha256:'||encode(axis.content_digest,'hex'),
        'retired',axis.retired_at IS NOT NULL,'content_available',content.content_digest IS NOT NULL,
        'review_revision',COALESCE(review.revision,0),
        'review_digest',CASE WHEN review.review_canonical_bytes IS NULL THEN NULL
            ELSE 'sha256:'||encode(sha256(review.review_canonical_bytes),'hex') END
        ) ORDER BY axis.sample_ref,axis.axis_code COLLATE "C"),'[]'::jsonb) INTO records
      FROM kb_control.evaluation_run_axis AS axis
      LEFT JOIN kb_control.evaluation_content AS content
        ON content.space_ref=p_space_ref AND content.content_digest=axis.content_digest
      LEFT JOIN LATERAL (SELECT revision,review_canonical_bytes FROM kb_control.evaluation_human_review
          WHERE space_ref=p_space_ref AND target_digest=axis.review_target_digest
            AND run.failure_code IS NULL
            AND (axis.adopted_review_revision IS NULL OR revision=axis.adopted_review_revision)
          ORDER BY revision DESC LIMIT 1) AS review ON true
     WHERE axis.space_ref=p_space_ref AND axis.run_ref=p_run_ref;
    RETURN sha256(kb_catalog.canonical_json_v1(jsonb_build_object(
        'schema_version','kb.evaluation-review-input/1','space_ref',p_space_ref,'run_ref',p_run_ref,
        'dataset_ref',run.dataset_ref,'definition_digest','sha256:'||encode(run.definition_digest,'hex'),
        'target_digest','sha256:'||encode(sha256(run.target_canonical_bytes),'hex'),
        'policy_digest','sha256:'||encode(sha256(run.policy_canonical_bytes),'hex'),'axis_records',records)));
END;
$$;
REVOKE ALL ON FUNCTION kb_control.read_evaluation_review_input_v1(uuid,text,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_evaluation_review_input_v1(uuid,text,uuid) TO kb_control_service,kb_query_reader;

CREATE FUNCTION kb_control.read_evaluation_axis_page_v1(p_space_ref uuid,p_organization_context_ref text,p_run_ref uuid,
    p_after_sample_ref uuid,p_after_axis_code text)
RETURNS TABLE(sample_ref uuid,axis_code text,review_required boolean,review_revision bigint,retired boolean)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    PERFORM kb_control.read_evaluation_run_v1(p_space_ref,p_organization_context_ref,p_run_ref);
    IF (p_after_sample_ref IS NULL)<>(p_after_axis_code IS NULL)
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_axis_cursor_invalid'; END IF;
    RETURN QUERY SELECT item.sample_ref,item.axis_code,item.review_target_digest IS NOT NULL,
        COALESCE(review.revision,0),item.retired_at IS NOT NULL
     FROM kb_control.evaluation_run_axis AS item
     LEFT JOIN LATERAL (SELECT recorded.revision FROM kb_control.evaluation_human_review AS recorded
         WHERE recorded.space_ref=p_space_ref AND recorded.target_digest=item.review_target_digest
           AND (item.adopted_review_revision IS NULL OR recorded.revision=item.adopted_review_revision)
         ORDER BY recorded.revision DESC LIMIT 1) AS review ON true
     WHERE item.space_ref=p_space_ref AND item.run_ref=p_run_ref
       AND (p_after_sample_ref IS NULL OR (item.sample_ref,item.axis_code)>(p_after_sample_ref,p_after_axis_code))
     ORDER BY item.sample_ref,item.axis_code LIMIT 51;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.read_evaluation_axis_page_v1(uuid,text,uuid,uuid,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_evaluation_axis_page_v1(uuid,text,uuid,uuid,text) TO kb_control_service,kb_query_reader;

CREATE FUNCTION kb_control.authorize_evaluation_axis_v1(p_space_ref uuid,p_organization_context_ref text,p_run_ref uuid,
    p_sample_ref uuid,p_axis_code text,p_identity_source text,p_user_account_ref text,p_departments text[],p_positions text[],p_scopes text[],
    p_access_expires_at timestamptz)
RETURNS TABLE(content_digest bytea,sample_digest bytea,review_target_digest bytea,review_revision bigint,
    access_revision bigint,access_expires_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE item kb_control.evaluation_run_axis%ROWTYPE; checked_expires_at timestamptz; checked_revision bigint;
    run kb_control.evaluation_run%ROWTYPE; standard record;
    resolved_organization text;
BEGIN
    resolved_organization:=kb_control.require_evaluation_dataset_scope_v1(
        p_space_ref,p_organization_context_ref,p_scopes);
    run:=kb_control.read_evaluation_run_v1(p_space_ref,resolved_organization,p_run_ref);
    PERFORM pg_catalog.set_config('kb_control.space_ref',p_space_ref::text,true);
    SELECT * INTO item FROM kb_control.evaluation_run_axis
     WHERE (space_ref,run_ref,sample_ref,axis_code)=(p_space_ref,p_run_ref,p_sample_ref,p_axis_code) AND retired_at IS NULL;
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='evaluation_axis_unavailable'; END IF;
    checked_expires_at:=kb_control.require_evaluation_content_access_v1(p_space_ref,p_organization_context_ref,item.source_version_refs,item.material_refs,
        p_identity_source,p_user_account_ref,p_departments,p_positions,p_scopes,p_access_expires_at);
    SELECT * INTO STRICT standard FROM kb_control.authorize_evaluation_content_v1(
        p_space_ref,p_organization_context_ref,run.dataset_ref,run.definition_digest,'sample',p_sample_ref,
        p_identity_source,p_user_account_ref,p_departments,p_positions,p_scopes,p_access_expires_at);
    checked_expires_at:=LEAST(checked_expires_at,standard.access_expires_at);
    SELECT space.access_revision INTO STRICT checked_revision FROM kb_control.space_registry AS space WHERE space.space_ref=p_space_ref;
    RETURN QUERY SELECT content.content_digest,standard.content_digest,item.review_target_digest,COALESCE(review.revision,0),
        checked_revision,checked_expires_at
      FROM kb_control.evaluation_content AS content
      LEFT JOIN LATERAL (SELECT * FROM kb_control.evaluation_human_review AS recorded
          WHERE recorded.space_ref=p_space_ref AND recorded.target_digest=item.review_target_digest
            AND (item.adopted_review_revision IS NULL OR recorded.revision=item.adopted_review_revision)
          ORDER BY recorded.revision DESC LIMIT 1) AS review ON true
      WHERE content.space_ref=p_space_ref AND content.content_digest=item.content_digest;
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='evaluation_axis_unavailable'; END IF;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.authorize_evaluation_axis_v1(uuid,text,uuid,uuid,text,text,text,text[],text[],text[],timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.authorize_evaluation_axis_v1(uuid,text,uuid,uuid,text,text,text,text[],text[],text[],timestamptz) TO kb_control_service,kb_query_reader;

CREATE FUNCTION kb_control.read_evaluation_axis_v1(p_space_ref uuid,p_organization_context_ref text,p_run_ref uuid,
    p_sample_ref uuid,p_axis_code text,p_identity_source text,p_user_account_ref text,p_departments text[],p_positions text[],p_scopes text[],
    p_access_expires_at timestamptz)
RETURNS TABLE(record_canonical_bytes bytea,review_canonical_bytes bytea,review_revision bigint,
    access_revision bigint,access_expires_at timestamptz)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    RETURN QUERY SELECT content.canonical_bytes,review.review_canonical_bytes,checked.review_revision,
        checked.access_revision,checked.access_expires_at
      FROM kb_control.authorize_evaluation_axis_v1(p_space_ref,p_organization_context_ref,p_run_ref,p_sample_ref,p_axis_code,
          p_identity_source,p_user_account_ref,p_departments,p_positions,p_scopes,p_access_expires_at) AS checked
      JOIN kb_control.evaluation_content AS content
        ON content.space_ref=p_space_ref AND content.content_digest=checked.content_digest
      LEFT JOIN kb_control.evaluation_human_review AS review
        ON review.space_ref=p_space_ref AND review.target_digest=checked.review_target_digest
          AND review.revision=checked.review_revision;
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='evaluation_axis_unavailable'; END IF;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.read_evaluation_axis_v1(uuid,text,uuid,uuid,text,text,text,text[],text[],text[],timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_evaluation_axis_v1(uuid,text,uuid,uuid,text,text,text,text[],text[],text[],timestamptz) TO kb_control_service,kb_query_reader;

CREATE FUNCTION kb_control.save_evaluation_review_v1(p_space_ref uuid,p_organization_context_ref text,p_run_ref uuid,
    p_request_ref uuid,p_review bytea,p_expected_revision bigint,p_identity_source text,p_user_account_ref text,p_departments text[],
    p_positions text[],p_scopes text[],p_access_expires_at timestamptz)
RETURNS TABLE(review_canonical_bytes bytea,revision bigint)
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE run kb_control.evaluation_run%ROWTYPE; item kb_control.evaluation_run_axis%ROWTYPE;
    value jsonb; selected_target_digest bytea; previous kb_control.evaluation_human_review%ROWTYPE;
    head bigint; original jsonb; reviewed_at timestamptz;
    resolved_organization text;
BEGIN
    resolved_organization:=kb_control.require_evaluation_dataset_scope_v1(
        p_space_ref,p_organization_context_ref,p_scopes);
    run:=kb_control.lock_evaluation_run_v1(p_space_ref,resolved_organization,p_run_ref);
    IF p_review IS NULL OR octet_length(p_review) NOT BETWEEN 1 AND 16384
       OR p_expected_revision IS NULL OR p_expected_revision<0
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_review_record_invalid'; END IF;
    value:=convert_from(p_review,'UTF8')::jsonb;
    IF kb_catalog.canonical_json_v1(value)<>p_review
       OR ARRAY(SELECT key FROM jsonb_object_keys(value) AS field(key) ORDER BY key)
          IS DISTINCT FROM ARRAY['claims','numerics','review_agent','review_method','reviewed_at',
                                 'reviewer_identity_source','reviewer_ref','target']
       OR value->>'reviewer_identity_source' IS DISTINCT FROM p_identity_source
       OR value->>'reviewer_ref' IS DISTINCT FROM p_user_account_ref
       OR COALESCE(value->>'review_method','') NOT IN ('human','agent')
       OR (value->>'review_method'='human' AND value->'review_agent' IS DISTINCT FROM 'null'::jsonb)
       OR (value->>'review_method'='agent' AND (jsonb_typeof(value->'review_agent') IS DISTINCT FROM 'string'
           OR COALESCE(value->>'review_agent','') !~ '^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$'))
       OR jsonb_typeof(value->'target') IS DISTINCT FROM 'object'
       OR jsonb_typeof(value->'claims') IS DISTINCT FROM 'object' OR jsonb_typeof(value->'numerics') IS DISTINCT FROM 'object'
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_review_record_invalid'; END IF;
    selected_target_digest:=sha256(kb_catalog.canonical_json_v1(value->'target'));
    SELECT * INTO item FROM kb_control.evaluation_run_axis AS axis
     WHERE (axis.space_ref,axis.run_ref,axis.sample_ref,axis.axis_code)=
        (p_space_ref,p_run_ref,(value#>>'{target,sample_ref}')::uuid,value#>>'{target,axis_code}')
       AND axis.retired_at IS NULL AND axis.review_target_digest=selected_target_digest;
    IF NOT FOUND OR run.execution_finished_at IS NULL OR run.failure_code IS NOT NULL
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_review_target_unavailable'; END IF;
    PERFORM kb_control.require_evaluation_content_access_v1(p_space_ref,p_organization_context_ref,item.source_version_refs,item.material_refs,
        p_identity_source,p_user_account_ref,p_departments,p_positions,p_scopes,p_access_expires_at);
    SELECT convert_from(content.canonical_bytes,'UTF8')::jsonb INTO original FROM kb_control.evaluation_content AS content
     WHERE content.space_ref=p_space_ref AND content.content_digest=item.content_digest;
    IF original IS NULL OR original#>'{review_material,target}' IS DISTINCT FROM value->'target'
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_review_target_unavailable'; END IF;
    SELECT * INTO previous FROM kb_control.evaluation_human_review AS review WHERE (review.space_ref,review.request_ref)=(p_space_ref,p_request_ref);
    IF FOUND THEN
        IF (convert_from(previous.review_canonical_bytes,'UTF8')::jsonb-'reviewed_at') IS DISTINCT FROM (value-'reviewed_at')
        THEN RAISE EXCEPTION USING MESSAGE='evaluation_review_request_conflict'; END IF;
        RETURN QUERY SELECT previous.review_canonical_bytes,previous.revision;
        RETURN;
    END IF;
    IF run.result_canonical_bytes IS NOT NULL THEN
        RAISE EXCEPTION USING MESSAGE='evaluation_run_already_adopted';
    END IF;
    reviewed_at:=(value->>'reviewed_at')::timestamptz;
    IF reviewed_at IS NULL OR NOT isfinite(reviewed_at) OR reviewed_at>statement_timestamp()
       OR reviewed_at<statement_timestamp()-interval '60 seconds'
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_review_time_invalid'; END IF;
    SELECT COALESCE(max(review.revision),0) INTO head FROM kb_control.evaluation_human_review AS review
     WHERE review.space_ref=p_space_ref AND review.target_digest=selected_target_digest;
    IF head<>p_expected_revision THEN RAISE EXCEPTION USING MESSAGE='evaluation_review_revision_conflict'; END IF;
    INSERT INTO kb_control.evaluation_human_review VALUES(p_space_ref,p_request_ref,selected_target_digest,head+1,p_review);
    RETURN QUERY SELECT p_review,head+1;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.save_evaluation_review_v1(uuid,text,uuid,uuid,bytea,bigint,text,text,text[],text[],text[],timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.save_evaluation_review_v1(uuid,text,uuid,uuid,bytea,bigint,text,text,text[],text[],text[],timestamptz) TO kb_control_service;

-- 运行完成不等于评测通过。候选仍在等评阅，以及已采用版本的观察，均不按运行时长清理。
CREATE FUNCTION kb_control.record_evaluation_execution_v1(p_task kb_control.outbox,p_result jsonb,p_receipt bytea)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE run kb_control.evaluation_run%ROWTYPE; receipt jsonb; target jsonb; policy jsonb; definition jsonb;
BEGIN
    IF SESSION_USER<>'kb_control_service' OR p_task.task_type<>'kb-release-evaluation-once'
       OR p_task.state<>'succeeded' OR p_receipt IS NULL OR octet_length(p_receipt) NOT BETWEEN 1 AND 16384
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_execution_receipt_invalid'; END IF;
    SELECT * INTO run FROM kb_control.evaluation_run WHERE space_ref=p_task.space_ref AND run_ref=p_task.outbox_ref FOR UPDATE;
    IF NOT FOUND OR run.execution_receipt_canonical_bytes IS NOT NULL
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_execution_receipt_conflict'; END IF;
    receipt:=convert_from(p_receipt,'UTF8')::jsonb;
    target:=convert_from(run.target_canonical_bytes,'UTF8')::jsonb;
    policy:=convert_from(run.policy_canonical_bytes,'UTF8')::jsonb;
    SELECT convert_from(definition_canonical_bytes,'UTF8')::jsonb INTO STRICT definition
      FROM kb_control.evaluation_definition
     WHERE (space_ref,dataset_ref,definition_digest)=(run.space_ref,run.dataset_ref,run.definition_digest);
    IF kb_catalog.canonical_json_v1(receipt) IS DISTINCT FROM p_receipt
       OR receipt->>'schema_version' IS DISTINCT FROM 'kb.evaluation-execution-receipt/1'
       OR receipt->>'run_ref' IS DISTINCT FROM run.run_ref::text
       OR receipt->>'definition_digest' IS DISTINCT FROM 'sha256:'||encode(run.definition_digest,'hex')
       OR receipt->>'target_identity_digest' IS DISTINCT FROM target->>'evaluation_target_identity_digest'
       OR receipt->>'dataset_identity_digest' IS DISTINCT FROM definition#>>'{dataset_manifest,dataset_identity_digest}'
       OR receipt->>'policy_digest' IS DISTINCT FROM policy->>'evaluation_policy_digest'
       OR p_result IS DISTINCT FROM jsonb_build_object(
           'run_ref',run.run_ref,'execution_receipt_digest','sha256:'||encode(sha256(p_receipt),'hex'),
           'evaluation_definition_digest',receipt->>'definition_digest',
           'evaluation_target_identity_digest',receipt->>'target_identity_digest')
       OR receipt->>'result_kind' IS NULL OR receipt->>'result_kind' NOT IN ('completed','failed_infrastructure','canceled')
       OR receipt->>'cleanup_status' IS DISTINCT FROM 'clean'
       OR receipt->>'environment_profile' IS NULL OR receipt->>'environment_profile' NOT IN ('production','isolated_test')
       OR (run.authority_source='workbench' AND receipt->>'environment_profile'<>'isolated_test')
       OR receipt->>'finished_at' IS NULL OR NOT isfinite((receipt->>'finished_at')::timestamptz)
       OR (receipt->>'finished_at')::timestamptz>clock_timestamp()
       OR (run.resource_canonical_bytes IS NOT NULL AND receipt->'resources' IS DISTINCT FROM
           convert_from(run.resource_canonical_bytes,'UTF8')::jsonb)
       OR (receipt->>'result_kind'='completed' AND (run.execution_finished_at IS NULL OR run.failure_code IS NOT NULL
           OR receipt->>'producer_exit_code'<>'0' OR receipt->>'failure_code' IS NOT NULL OR receipt->>'failure_stage' IS NOT NULL))
       OR (receipt->>'result_kind'<>'completed' AND (receipt->>'failure_code' IS NULL OR receipt->>'failure_stage' IS NULL))
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_execution_receipt_invalid'; END IF;
    IF receipt->'started_at'='null'::jsonb THEN
        -- 从未启动的准备失败没有进程退出码或资源数值，必须对应原空运行的真实结束时间。
        IF receipt->'producer_exit_code' IS DISTINCT FROM 'null'::jsonb
           OR receipt->'resources' IS DISTINCT FROM 'null'::jsonb
           OR receipt->>'result_kind' IS DISTINCT FROM 'failed_infrastructure'
           OR receipt->>'failure_stage' IS DISTINCT FROM 'input_load'
           OR receipt->>'failure_code' IS DISTINCT FROM 'environment_mismatch'
           OR run.failure_code IS DISTINCT FROM 'evaluation_preparation_failed'
           OR run.execution_finished_at IS DISTINCT FROM (receipt->>'finished_at')::timestamptz
           OR run.resource_canonical_bytes IS NOT NULL
           OR EXISTS(SELECT 1 FROM kb_control.evaluation_run_axis
                     WHERE space_ref=run.space_ref AND run_ref=run.run_ref)
        THEN RAISE EXCEPTION USING MESSAGE='evaluation_execution_receipt_invalid'; END IF;
    ELSIF receipt->>'started_at' IS NULL
       OR NOT isfinite((receipt->>'started_at')::timestamptz)
       OR (receipt->>'started_at')::timestamptz>(receipt->>'finished_at')::timestamptz
       OR jsonb_typeof(receipt->'producer_exit_code') IS DISTINCT FROM 'number'
       OR receipt->>'producer_exit_code' !~ '^(0|[1-9][0-9]{0,2})$'
       OR (receipt->>'producer_exit_code')::integer>255
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_execution_receipt_invalid'; END IF;
    UPDATE kb_control.evaluation_run SET execution_receipt_canonical_bytes=p_receipt,
        execution_finished_at=COALESCE(execution_finished_at,(receipt->>'finished_at')::timestamptz),
        failure_code=CASE WHEN receipt->>'result_kind'='completed' THEN failure_code
            ELSE COALESCE(failure_code,receipt->>'failure_code') END
     WHERE space_ref=run.space_ref AND run_ref=run.run_ref;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.record_evaluation_execution_v1(kb_control.outbox,jsonb,bytea) FROM PUBLIC;

CREATE FUNCTION kb_control.adopt_evaluation_result_v1(p_space_ref uuid,p_organization_context_ref text,p_run_ref uuid,
    p_result bytea,p_identity_source text,p_user_account_ref text,p_departments text[],p_positions text[],p_scopes text[],p_access_expires_at timestamptz)
RETURNS bytea LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE run kb_control.evaluation_run%ROWTYPE; task kb_control.outbox%ROWTYPE; result jsonb; receipt jsonb;
    target jsonb; sources uuid[]; materials uuid[]; identity bytea;
    resolved_organization text;
BEGIN
    resolved_organization:=kb_control.require_evaluation_dataset_scope_v1(
        p_space_ref,p_organization_context_ref,p_scopes);
    run:=kb_control.lock_evaluation_run_v1(p_space_ref,resolved_organization,p_run_ref);
    IF NOT EXISTS(SELECT 1 FROM kb_control.evaluation_definition AS definition
        WHERE (definition.space_ref,definition.dataset_ref,definition.definition_digest)=
              (run.space_ref,run.dataset_ref,run.definition_digest)
          AND convert_from(definition.definition_canonical_bytes,'UTF8')::jsonb
              #>> '{dataset_manifest,dataset_role}'='version_evaluation')
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_dataset_role_invalid'; END IF;
    IF p_access_expires_at IS NULL OR statement_timestamp()>=p_access_expires_at
       OR p_result IS NULL OR octet_length(p_result) NOT BETWEEN 1 AND 1048576
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_decision_invalid'; END IF;
    IF run.result_canonical_bytes IS NOT NULL THEN
        IF run.result_canonical_bytes<>p_result THEN RAISE EXCEPTION USING MESSAGE='evaluation_decision_conflict'; END IF;
        RETURN run.result_canonical_bytes;
    END IF;
    SELECT * INTO STRICT task FROM kb_control.outbox WHERE outbox_ref=p_run_ref FOR UPDATE;
    IF task.state<>'succeeded' OR run.execution_receipt_canonical_bytes IS NULL
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_execution_not_verified'; END IF;
    IF NOT EXISTS(SELECT 1 FROM kb_control.operation AS operation
        WHERE operation.operation_ref=task.operation_ref
          AND operation.command_type='knowledge_version.evaluate.v1')
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_run_input_invalid'; END IF;
    result:=convert_from(p_result,'UTF8')::jsonb;
    receipt:=convert_from(run.execution_receipt_canonical_bytes,'UTF8')::jsonb;
    target:=convert_from(run.target_canonical_bytes,'UTF8')::jsonb;
    identity:=sha256(kb_catalog.canonical_json_v1(result-'result_digest'));
    IF kb_catalog.canonical_json_v1(result) IS DISTINCT FROM p_result
       OR result->>'schema_version' IS DISTINCT FROM 'kb.knowledge-version-evaluation-result/1'
       OR result->>'result_digest' IS DISTINCT FROM 'sha256:'||encode(identity,'hex')
       OR result ? 'axis_results'
       OR result->>'run_ref' IS DISTINCT FROM p_run_ref::text
       OR result->>'space_ref' IS DISTINCT FROM p_space_ref::text
       OR result->>'knowledge_version_ref' IS DISTINCT FROM target->>'knowledge_version_ref'
       OR result->>'evaluation_target_identity_digest' IS DISTINCT FROM receipt->>'target_identity_digest'
       OR result->>'dataset_identity_digest' IS DISTINCT FROM receipt->>'dataset_identity_digest'
       OR result->>'evaluation_policy_digest' IS DISTINCT FROM receipt->>'policy_digest'
       OR result->>'authority_source' IS DISTINCT FROM run.authority_source
       OR result->>'environment_profile' IS DISTINCT FROM receipt->>'environment_profile'
       OR result->>'execution_receipt_digest' IS DISTINCT FROM 'sha256:'||encode(sha256(run.execution_receipt_canonical_bytes),'hex')
       OR result->>'review_input_digest' IS DISTINCT FROM 'sha256:'||encode(
           kb_control.read_evaluation_review_input_v1(p_space_ref,resolved_organization,p_run_ref),'hex')
       OR result->>'result_kind' IS DISTINCT FROM receipt->>'result_kind'
       OR result->>'started_at' IS DISTINCT FROM receipt->>'started_at'
       OR result->>'finished_at' IS DISTINCT FROM receipt->>'finished_at'
       OR result->>'cleanup_status' IS DISTINCT FROM receipt->>'cleanup_status'
       OR result->>'failure_stage' IS DISTINCT FROM receipt->>'failure_stage'
       OR result->>'failure_code' IS DISTINCT FROM receipt->>'failure_code'
       OR result->'resource_measurements' IS DISTINCT FROM (CASE WHEN receipt->'resources'='null'::jsonb
           THEN '[]'::jsonb ELSE jsonb_build_array(receipt->'resources') END)
       OR result->>'decision' IS NULL OR result->>'decision' NOT IN ('accept','reject')
       OR (result->>'result_kind'<>'completed' AND (result->>'decision' IS DISTINCT FROM 'reject'
           OR result->>'release_decision' IS DISTINCT FROM 'reject'
           OR result->'axis_completion' IS DISTINCT FROM 'null'::jsonb))
    THEN RAISE EXCEPTION USING MESSAGE='evaluation_decision_input_conflict'; END IF;
    IF result->>'result_kind'='completed' THEN
        -- 仅采用完整、可读的原观察；待评阅不能伪装为质量拒绝或通过。
        IF run.execution_finished_at IS NULL OR run.failure_code IS NOT NULL
           OR EXISTS (SELECT 1 FROM kb_control.evaluation_run_axis AS axis
             WHERE axis.space_ref=p_space_ref AND axis.run_ref=p_run_ref AND (axis.retired_at IS NOT NULL
               OR NOT EXISTS(SELECT 1 FROM kb_control.evaluation_content AS content
                   WHERE content.space_ref=axis.space_ref AND content.content_digest=axis.content_digest)
               OR (axis.review_target_digest IS NOT NULL AND NOT EXISTS(
                   SELECT 1 FROM kb_control.evaluation_human_review AS review
                    WHERE review.space_ref=axis.space_ref AND review.target_digest=axis.review_target_digest
                      AND convert_from(review.review_canonical_bytes,'UTF8')::jsonb->>'review_method' IN ('human','agent')
                      AND review.revision=(SELECT max(latest.revision) FROM kb_control.evaluation_human_review AS latest
                          WHERE latest.space_ref=axis.space_ref AND latest.target_digest=axis.review_target_digest)))))
        THEN RAISE EXCEPTION USING MESSAGE='evaluation_review_incomplete'; END IF;
        IF EXISTS(SELECT 1 FROM kb_control.evaluation_run_axis AS axis
            JOIN kb_control.evaluation_human_review AS review ON review.space_ref=axis.space_ref
                AND review.target_digest=axis.review_target_digest
            WHERE axis.space_ref=p_space_ref AND axis.run_ref=p_run_ref
              AND review.revision=(SELECT max(latest.revision) FROM kb_control.evaluation_human_review AS latest
                  WHERE latest.space_ref=axis.space_ref AND latest.target_digest=axis.review_target_digest)
              AND convert_from(review.review_canonical_bytes,'UTF8')::jsonb->>'review_method'='agent')
           AND (result->>'release_decision' IS DISTINCT FROM 'reject'
                OR NOT COALESCE(result->'limitation_codes' ? 'agent_review_internal_only',false))
        THEN RAISE EXCEPTION USING MESSAGE='evaluation_agent_review_release_invalid'; END IF;
    END IF;
    SELECT array_agg(DISTINCT ref ORDER BY ref) INTO sources FROM kb_control.evaluation_run_axis AS axis,
        LATERAL unnest(axis.source_version_refs) AS source(ref) WHERE axis.space_ref=p_space_ref AND axis.run_ref=p_run_ref;
    SELECT COALESCE(array_agg(DISTINCT ref ORDER BY ref),ARRAY[]::uuid[]) INTO materials
      FROM kb_control.evaluation_run_axis AS axis,LATERAL unnest(axis.material_refs) AS material(ref)
     WHERE axis.space_ref=p_space_ref AND axis.run_ref=p_run_ref;
    IF result->>'result_kind'='completed' THEN
        PERFORM kb_control.require_evaluation_content_access_v1(p_space_ref,p_organization_context_ref,sources,materials,
            p_identity_source,p_user_account_ref,p_departments,p_positions,p_scopes,p_access_expires_at);
    END IF;
    -- 同一次采纳冻结实际评阅修订，后续运行的内容评阅不能改写此版本的历史依据。
    UPDATE kb_control.evaluation_run_axis AS axis SET adopted_review_revision=(
        SELECT max(review.revision) FROM kb_control.evaluation_human_review AS review
         WHERE review.space_ref=axis.space_ref AND review.target_digest=axis.review_target_digest)
     WHERE axis.space_ref=p_space_ref AND axis.run_ref=p_run_ref AND axis.review_target_digest IS NOT NULL
       AND result->>'result_kind'='completed';
    UPDATE kb_control.evaluation_run SET result_canonical_bytes=p_result,result_recorded_at=clock_timestamp(),
        result_recorded_by_identity_source=p_identity_source,result_recorded_by=p_user_account_ref
      WHERE space_ref=p_space_ref AND run_ref=p_run_ref;
    -- 开发评测只完成自己的操作记录，拒绝结果同样是一份有效观察。
    UPDATE kb_control.operation AS operation
       SET state='succeeded', result_digest=identity, completed_at=clock_timestamp()
     WHERE operation.operation_ref=task.operation_ref
       AND operation.state IN ('accepted','running','result_unknown');
    IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='evaluation_adoption_operation_conflict'; END IF;
    RETURN p_result;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.adopt_evaluation_result_v1(uuid,text,uuid,bytea,text,text,text[],text[],text[],timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.adopt_evaluation_result_v1(uuid,text,uuid,bytea,text,text,text[],text[],text[],timestamptz) TO kb_control_service;

CREATE FUNCTION kb_control.evaluation_run_retention_due_v1(p_space_ref uuid,p_run_ref uuid)
RETURNS timestamptz LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT run.execution_finished_at+interval '720 hours'
      FROM kb_control.evaluation_run AS run
      JOIN kb_control.outbox AS task ON task.outbox_ref=run.run_ref
      JOIN kb_control.knowledge_version AS version ON version.space_ref=run.space_ref
       AND version.knowledge_version_ref=(task.payload->>'knowledge_version_ref')::uuid
     WHERE (run.space_ref,run.run_ref)=(p_space_ref,p_run_ref) AND run.execution_finished_at IS NOT NULL
       AND task.task_type='kb-release-evaluation-once' AND task.state IN ('succeeded','failed')
       AND version.state IN ('failed','deleted');
$$;
REVOKE ALL ON FUNCTION kb_control.evaluation_run_retention_due_v1(uuid,uuid) FROM PUBLIC;
RESET ROLE;


-- 受理重放先读取原快照；实际主体授权仍由同事务的管理命令函数核验。
SET LOCAL ROLE kb_control_owner;
CREATE FUNCTION kb_control.read_evaluation_model_binding_v1(p_operation_ref uuid,p_request_digest bytea)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE original kb_control.operation%ROWTYPE; binding jsonb;
BEGIN
    SELECT * INTO original FROM kb_control.operation WHERE operation_ref=p_operation_ref;
    IF NOT FOUND THEN RETURN NULL; END IF;
    IF original.request_digest IS DISTINCT FROM p_request_digest
       OR original.command_type<>'knowledge_version.evaluate.v1' THEN
        RAISE EXCEPTION USING MESSAGE='request_digest_conflict';
    END IF;
    SELECT task.payload->'model_binding' INTO binding FROM kb_control.outbox AS task
      WHERE task.operation_ref=p_operation_ref AND task.task_type='kb-release-evaluation-once';
    IF pg_catalog.jsonb_typeof(binding) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION USING MESSAGE='evaluation_model_binding_required';
    END IF;
    RETURN binding;
END;
$$;
ALTER FUNCTION kb_control.read_evaluation_model_binding_v1(uuid,bytea) OWNER TO kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.read_evaluation_model_binding_v1(uuid,bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_evaluation_model_binding_v1(uuid,bytea) TO kb_control_service;
RESET ROLE;
