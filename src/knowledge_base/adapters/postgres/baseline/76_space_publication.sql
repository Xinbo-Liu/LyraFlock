-- 空间发布策略、操作者草稿和固定确认快照。
SET LOCAL ROLE kb_control_owner;
CREATE TABLE kb_control.publication_policy (
    space_ref uuid NOT NULL REFERENCES kb_control.space_registry(space_ref),
    revision bigint NOT NULL CHECK (revision>0),
    require_second_confirmation boolean NOT NULL,
    actor jsonb NOT NULL,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(space_ref,revision)
);
CREATE TABLE kb_control.publication_draft (
    space_ref uuid NOT NULL REFERENCES kb_control.space_registry(space_ref),
    identity_source text NOT NULL,
    actor_ref text NOT NULL,
    organization_ref text NOT NULL,
    revision bigint NOT NULL CHECK (revision>0),
    selection jsonb NOT NULL CHECK (jsonb_typeof(selection)='object' AND octet_length(selection::text)<=262144),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(space_ref,identity_source,actor_ref,organization_ref)
);
CREATE TABLE kb_control.publication_draft_exception (
    space_ref uuid NOT NULL,
    identity_source text NOT NULL,
    actor_ref text NOT NULL,
    organization_ref text NOT NULL,
    source_version_ref uuid NOT NULL,
    terms jsonb NOT NULL CHECK (jsonb_typeof(terms)='object' AND octet_length(terms::text)<=16384),
    terms_digest bytea GENERATED ALWAYS AS (sha256(kb_catalog.canonical_json_v1(terms))) STORED,
    PRIMARY KEY(space_ref,identity_source,actor_ref,organization_ref,source_version_ref),
    FOREIGN KEY(space_ref,identity_source,actor_ref,organization_ref)
        REFERENCES kb_control.publication_draft(space_ref,identity_source,actor_ref,organization_ref) ON DELETE CASCADE
);
CREATE TABLE kb_control.space_publication (
    publication_ref uuid PRIMARY KEY REFERENCES kb_control.operation(operation_ref),
    space_ref uuid NOT NULL REFERENCES kb_control.space_registry(space_ref),
    revision bigint NOT NULL DEFAULT 1 CHECK (revision>0),
    confirmation_revision integer NOT NULL DEFAULT 1 CHECK (confirmation_revision>0),
    snapshot jsonb NOT NULL CHECK (jsonb_typeof(snapshot)='object'),
    phase text NOT NULL CHECK (phase IN ('confirming_usage','waiting_for_sync','building','awaiting_confirmation',
        'activating','verifying','blocked','stopping','stopped','published')),
    stop_requested boolean NOT NULL DEFAULT false,
    activation_confirmed boolean NOT NULL DEFAULT false,
    retry_requested boolean NOT NULL DEFAULT false,
    candidate_version_ref uuid,
    blocker text,
    lease_ref uuid,
    lease_until timestamptz,
    next_attempt_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    accepted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    completed_at timestamptz,
    CHECK ((phase IN ('stopped','published'))=(completed_at IS NOT NULL)),
    CHECK ((lease_ref IS NULL)=(lease_until IS NULL)),
    FOREIGN KEY(space_ref,candidate_version_ref) REFERENCES kb_control.knowledge_version(space_ref,knowledge_version_ref)
);
CREATE UNIQUE INDEX space_publication_active ON kb_control.space_publication(space_ref) WHERE completed_at IS NULL;
CREATE INDEX space_publication_due ON kb_control.space_publication(next_attempt_at) WHERE completed_at IS NULL;
CREATE TABLE kb_control.publication_confirmation (
    publication_ref uuid NOT NULL REFERENCES kb_control.space_publication(publication_ref),
    revision integer NOT NULL CHECK (revision>0),
    snapshot jsonb NOT NULL,
    actor jsonb NOT NULL,
    confirmed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(publication_ref,revision)
);
CREATE TABLE kb_control.publication_confirmation_exception (
    publication_ref uuid NOT NULL,
    confirmation_revision integer NOT NULL,
    source_version_ref uuid NOT NULL,
    terms jsonb NOT NULL CHECK (jsonb_typeof(terms)='object' AND octet_length(terms::text)<=16384),
    terms_digest bytea GENERATED ALWAYS AS (sha256(kb_catalog.canonical_json_v1(terms))) STORED,
    PRIMARY KEY(publication_ref,confirmation_revision,source_version_ref),
    FOREIGN KEY(publication_ref,confirmation_revision)
        REFERENCES kb_control.publication_confirmation(publication_ref,revision) ON DELETE CASCADE
);
CREATE TABLE kb_control.publication_step (
    step_ref uuid PRIMARY KEY DEFAULT pg_catalog.uuidv7(),
    publication_ref uuid NOT NULL REFERENCES kb_control.space_publication(publication_ref),
    kind text NOT NULL CHECK (kind IN ('usage','build','activate')),
    ordinal integer NOT NULL CHECK (ordinal>=0),
    attempt integer NOT NULL CHECK (attempt>=1),
    confirmation_revision integer NOT NULL CHECK (confirmation_revision>0),
    operation_ref uuid NOT NULL UNIQUE,
    request_canonical_bytes bytea NOT NULL CHECK (octet_length(request_canonical_bytes) BETWEEN 1 AND 65536),
    request_digest bytea NOT NULL CHECK (request_digest=sha256(request_canonical_bytes)),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE(publication_ref,ordinal,attempt)
);
CREATE TABLE kb_control.publication_action (
    command_ref uuid PRIMARY KEY,
    publication_ref uuid NOT NULL REFERENCES kb_control.space_publication(publication_ref),
    action text NOT NULL CHECK (action IN ('confirm','reconfirm','retry','stop')),
    expected_revision bigint NOT NULL,
    snapshot_digest text,
    draft_revision bigint,
    actor jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
ALTER TABLE kb_control.publication_policy ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.publication_policy FORCE ROW LEVEL SECURITY;
CREATE POLICY publication_policy_owner ON kb_control.publication_policy TO kb_control_owner USING (true) WITH CHECK (true);
ALTER TABLE kb_control.publication_draft ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.publication_draft FORCE ROW LEVEL SECURITY;
CREATE POLICY publication_draft_owner ON kb_control.publication_draft TO kb_control_owner USING (true) WITH CHECK (true);
ALTER TABLE kb_control.publication_draft_exception ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.publication_draft_exception FORCE ROW LEVEL SECURITY;
CREATE POLICY publication_draft_exception_owner ON kb_control.publication_draft_exception TO kb_control_owner
    USING (true) WITH CHECK (true);
ALTER TABLE kb_control.space_publication ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.space_publication FORCE ROW LEVEL SECURITY;
CREATE POLICY space_publication_owner ON kb_control.space_publication TO kb_control_owner USING (true) WITH CHECK (true);
ALTER TABLE kb_control.publication_step ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.publication_step FORCE ROW LEVEL SECURITY;
CREATE POLICY publication_step_owner ON kb_control.publication_step TO kb_control_owner USING (true) WITH CHECK (true);
ALTER TABLE kb_control.publication_action ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.publication_action FORCE ROW LEVEL SECURITY;
CREATE POLICY publication_action_owner ON kb_control.publication_action TO kb_control_owner USING (true) WITH CHECK (true);
ALTER TABLE kb_control.publication_confirmation ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.publication_confirmation FORCE ROW LEVEL SECURITY;
CREATE POLICY publication_confirmation_owner ON kb_control.publication_confirmation TO kb_control_owner USING (true) WITH CHECK (true);
ALTER TABLE kb_control.publication_confirmation_exception ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.publication_confirmation_exception FORCE ROW LEVEL SECURITY;
CREATE POLICY publication_confirmation_exception_owner ON kb_control.publication_confirmation_exception TO kb_control_owner
    USING (true) WITH CHECK (true);

CREATE FUNCTION kb_control.publication_policy_v1(p_space uuid,p_authority jsonb,p_expected bigint DEFAULT NULL,
    p_second boolean DEFAULT NULL) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE revision bigint; second boolean;
BEGIN
    IF p_authority IS NULL THEN RAISE EXCEPTION USING MESSAGE='management_access_denied'; END IF;
    PERFORM kb_control.require_management_access_context_v1(p_authority,p_space,'space.publication.v1',NULL);
    IF (p_expected IS NULL)<>(p_second IS NULL) THEN RAISE EXCEPTION USING MESSAGE='publication_policy_invalid'; END IF;
    -- 与同空间首次确认共用锁，确认固定的是该事务看到的完整策略修订。
    IF p_expected IS NOT NULL THEN PERFORM 1 FROM kb_control.space_registry WHERE space_ref=p_space FOR UPDATE; END IF;
    SELECT policy.revision,policy.require_second_confirmation INTO revision,second
      FROM kb_control.publication_policy policy WHERE space_ref=p_space ORDER BY policy.revision DESC LIMIT 1;
    revision:=COALESCE(revision,0); second:=COALESCE(second,false);
    IF p_expected IS NOT NULL THEN
        IF p_expected<>revision THEN RAISE EXCEPTION USING MESSAGE='publication_revision_changed'; END IF;
        revision:=revision+1; second:=p_second;
        INSERT INTO kb_control.publication_policy VALUES(p_space,revision,second,p_authority->'actor',clock_timestamp());
    END IF;
    RETURN jsonb_build_object('space_ref',p_space,'revision',revision::text,'require_second_confirmation',second);
END;
$$;

CREATE FUNCTION kb_control.publication_draft_v1(p_space uuid,p_authority jsonb,p_expected bigint DEFAULT NULL,
    p_selection jsonb DEFAULT NULL) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE item kb_control.publication_draft%ROWTYPE;
BEGIN
    IF p_authority IS NULL THEN RAISE EXCEPTION USING MESSAGE='management_access_denied'; END IF;
    PERFORM kb_control.require_management_access_context_v1(p_authority,p_space,'space.publication.v1',NULL);
    IF (p_expected IS NULL)<>(p_selection IS NULL) THEN RAISE EXCEPTION USING MESSAGE='publication_draft_invalid'; END IF;
    IF p_expected IS NOT NULL THEN
        PERFORM 1 FROM kb_control.space_registry WHERE space_ref=p_space FOR UPDATE;
        IF octet_length(p_selection::text)>262144 THEN
            RAISE EXCEPTION USING MESSAGE='publication_draft_capacity_exceeded';
        END IF;
        IF (SELECT array_agg(key ORDER BY key) FROM jsonb_object_keys(p_selection) key)
              IS DISTINCT FROM ARRAY['conflicts','excluded_version_refs','included_version_refs','mode','remove_exception_refs']
           OR p_selection->>'mode' NOT IN ('all','selected')
           OR jsonb_typeof(p_selection->'mode') IS DISTINCT FROM 'string'
           OR EXISTS(SELECT 1 FROM jsonb_each(p_selection) field WHERE field.key<>'mode'
                     AND CASE WHEN jsonb_typeof(field.value)='array' THEN jsonb_array_length(field.value)>1000
                              ELSE true END)
           OR (p_selection->>'mode'='all' AND p_selection->'included_version_refs'<>'[]'::jsonb)
           OR (p_selection->>'mode'='selected' AND p_selection->'excluded_version_refs'<>'[]'::jsonb)
        THEN RAISE EXCEPTION USING MESSAGE='publication_draft_invalid'; END IF;
    END IF;
    SELECT * INTO item FROM kb_control.publication_draft WHERE space_ref=p_space
      AND (identity_source,actor_ref,organization_ref)=(p_authority#>>'{actor,identity_source}',
          p_authority#>>'{actor,user_account_ref}',p_authority#>>'{actor,organization_context_ref}');
    IF p_expected IS NOT NULL THEN
        IF COALESCE(item.revision,0)<>p_expected THEN RAISE EXCEPTION USING MESSAGE='publication_revision_changed'; END IF;
        INSERT INTO kb_control.publication_draft VALUES(p_space,p_authority#>>'{actor,identity_source}',
            p_authority#>>'{actor,user_account_ref}',p_authority#>>'{actor,organization_context_ref}',
            p_expected+1,p_selection-'remove_exception_refs',clock_timestamp())
          ON CONFLICT(space_ref,identity_source,actor_ref,organization_ref) DO UPDATE
            SET revision=EXCLUDED.revision,selection=EXCLUDED.selection,updated_at=EXCLUDED.updated_at
          RETURNING * INTO item;
        DELETE FROM kb_control.publication_draft_exception exception
         WHERE (exception.space_ref,exception.identity_source,exception.actor_ref,exception.organization_ref)=
               (item.space_ref,item.identity_source,item.actor_ref,item.organization_ref)
           AND p_selection->'remove_exception_refs' ? exception.source_version_ref::text;
    END IF;
    RETURN jsonb_build_object('space_ref',p_space,'revision',COALESCE(item.revision,0)::text,
        'selection',COALESCE(item.selection,'{"mode":"all","included_version_refs":[],"excluded_version_refs":[],"conflicts":[]}'::jsonb)
          ||jsonb_build_object('exceptions',COALESCE((SELECT jsonb_agg(jsonb_build_object(
                'source_version_ref',exception.source_version_ref,
                'terms_digest','sha256:'||encode(exception.terms_digest,'hex'))
                ORDER BY exception.source_version_ref)
              FROM kb_control.publication_draft_exception exception
             WHERE (exception.space_ref,exception.identity_source,exception.actor_ref,exception.organization_ref)=
                 (p_space,p_authority#>>'{actor,identity_source}',p_authority#>>'{actor,user_account_ref}',
                  p_authority#>>'{actor,organization_context_ref}')),'[]'::jsonb)),
        'updated_at',item.updated_at);
END;
$$;

CREATE FUNCTION kb_control.publication_draft_exception_v1(p_space uuid,p_authority jsonb,p_version uuid,
    p_expected bigint DEFAULT NULL,p_terms jsonb DEFAULT NULL) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE item kb_control.publication_draft%ROWTYPE; result jsonb;
BEGIN
    IF p_authority IS NULL THEN RAISE EXCEPTION USING MESSAGE='management_access_denied'; END IF;
    PERFORM kb_control.require_management_access_context_v1(p_authority,p_space,'space.publication.v1',NULL);
    IF p_version IS NULL OR pg_catalog.get_byte(pg_catalog.uuid_send(p_version),6) >> 4<>7
       OR pg_catalog.get_byte(pg_catalog.uuid_send(p_version),8) >> 6<>2
       OR (p_expected IS NULL AND p_terms IS NOT NULL)
       OR (p_terms IS NOT NULL AND (jsonb_typeof(p_terms)<>'object' OR octet_length(p_terms::text)>16384))
    THEN RAISE EXCEPTION USING MESSAGE='publication_draft_invalid'; END IF;
    IF p_terms IS NOT NULL THEN PERFORM kb_catalog.require_source_use_terms_v1(p_terms); END IF;
    IF p_expected IS NULL THEN
        SELECT terms INTO result FROM kb_control.publication_draft_exception WHERE space_ref=p_space
          AND (identity_source,actor_ref,organization_ref)=(p_authority#>>'{actor,identity_source}',
              p_authority#>>'{actor,user_account_ref}',p_authority#>>'{actor,organization_context_ref}')
          AND source_version_ref=p_version;
        RETURN result;
    END IF;
    PERFORM 1 FROM kb_control.space_registry WHERE space_ref=p_space FOR UPDATE;
    SELECT * INTO item FROM kb_control.publication_draft WHERE space_ref=p_space
      AND (identity_source,actor_ref,organization_ref)=(p_authority#>>'{actor,identity_source}',
          p_authority#>>'{actor,user_account_ref}',p_authority#>>'{actor,organization_context_ref}');
    IF COALESCE(item.revision,0)<>p_expected THEN RAISE EXCEPTION USING MESSAGE='publication_revision_changed'; END IF;
    IF p_terms IS NOT NULL AND NOT EXISTS(SELECT 1 FROM kb_control.publication_draft_exception
        WHERE (space_ref,identity_source,actor_ref,organization_ref,source_version_ref)=
              (p_space,p_authority#>>'{actor,identity_source}',p_authority#>>'{actor,user_account_ref}',
               p_authority#>>'{actor,organization_context_ref}',p_version))
       AND (SELECT count(*) FROM kb_control.publication_draft_exception
        WHERE (space_ref,identity_source,actor_ref,organization_ref)=
              (p_space,p_authority#>>'{actor,identity_source}',p_authority#>>'{actor,user_account_ref}',
               p_authority#>>'{actor,organization_context_ref}'))>=1000
    THEN RAISE EXCEPTION USING MESSAGE='publication_draft_capacity_exceeded'; END IF;
    INSERT INTO kb_control.publication_draft VALUES(p_space,p_authority#>>'{actor,identity_source}',
        p_authority#>>'{actor,user_account_ref}',p_authority#>>'{actor,organization_context_ref}',p_expected+1,
        '{"mode":"all","included_version_refs":[],"excluded_version_refs":[],"conflicts":[]}'::jsonb,clock_timestamp())
      ON CONFLICT(space_ref,identity_source,actor_ref,organization_ref) DO UPDATE
        SET revision=EXCLUDED.revision,updated_at=EXCLUDED.updated_at RETURNING * INTO item;
    IF p_terms IS NULL THEN
        DELETE FROM kb_control.publication_draft_exception WHERE
          (space_ref,identity_source,actor_ref,organization_ref,source_version_ref)=
          (item.space_ref,item.identity_source,item.actor_ref,item.organization_ref,p_version);
    ELSE
        INSERT INTO kb_control.publication_draft_exception(space_ref,identity_source,actor_ref,organization_ref,
            source_version_ref,terms) VALUES(item.space_ref,item.identity_source,item.actor_ref,
            item.organization_ref,p_version,p_terms)
          ON CONFLICT(space_ref,identity_source,actor_ref,organization_ref,source_version_ref)
          DO UPDATE SET terms=EXCLUDED.terms;
    END IF;
    RETURN kb_control.publication_draft_v1(p_space,p_authority);
END;
$$;

-- 目录 owner 只投影发布所需元数据；控制 owner 不获得正文表或整表读取权限。
SET LOCAL ROLE kb_catalog_owner;
CREATE FUNCTION kb_catalog.publication_sources_v1(p_space uuid,p_versions uuid[])
RETURNS TABLE(source_version_ref uuid,metadata jsonb)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    WITH versions AS MATERIALIZED (
        SELECT version.*,source.source_label,source.access_state,
               source.owner_identity_source,source.owner_ref
          FROM kb_catalog.source_version version JOIN kb_catalog.source source USING(space_ref,source_ref)
         WHERE version.space_ref=p_space AND version.source_version_ref=ANY(p_versions)
    ), policies AS MATERIALIZED (
        SELECT selected.source_ref,(SELECT jsonb_agg(to_jsonb(policy) ORDER BY acl_policy_ref,acl_policy_version)
            FROM kb_catalog.source_policy_bindings_v1(p_space,selected.source_ref) policy) bindings
          FROM (SELECT DISTINCT versions.source_ref FROM versions) selected
    )
    SELECT version.source_version_ref,jsonb_build_object('source_label',version.source_label,'version_label',version.version_label,
      'rights_digest','sha256:'||encode(sha256(kb_catalog.canonical_json_v1(version.rights_confirmation_record)),'hex'),
      'rights_expires_at',version.rights_expires_at,'confirmation_ref',version.rights_confirmation_operation_ref,
      'scope_digest','sha256:'||encode(sha256(kb_catalog.canonical_json_v1(jsonb_build_object(
        'version',version.source_version_ref,'digest',encode(version.source_version_digest,'hex'),
        'source',version.source_ref,'state',version.access_state,
        'owner',jsonb_build_array(version.owner_identity_source,version.owner_ref),'policies',policies.bindings))),'hex'))
      FROM versions version JOIN policies USING(source_ref);
$$;
REVOKE ALL ON FUNCTION kb_catalog.publication_sources_v1(uuid,uuid[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.publication_sources_v1(uuid,uuid[]) TO kb_control_owner;
SET LOCAL ROLE kb_control_owner;

-- 分页浏览与完整预检共用候选来源及元数据投影；最终成员按完整草稿另行核定。
CREATE FUNCTION kb_control.publication_eligible_sources_v1(p_space uuid)
RETURNS TABLE(source_ref uuid,source_version_ref uuid,pending_use boolean)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT item.source_ref,item.source_version_ref,item.pending_use
      FROM kb_catalog.project_source_currentness_v1(p_space,statement_timestamp(),ARRAY[]::uuid[]) item
     WHERE (item.governed AND item.currentness='current' AND item.access_state='readable')
        OR (item.pending_use AND (NOT item.governed OR item.currentness IN ('current','future_effective')));
$$;

CREATE FUNCTION kb_control.publication_project_sources_v1(p_space uuid,p_sources jsonb,p_conflicts jsonb)
RETURNS TABLE(source_version_ref uuid,record jsonb)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    WITH eligible AS MATERIALIZED (
        SELECT * FROM jsonb_to_recordset(p_sources)
            AS source(source_ref uuid,source_version_ref uuid,pending_use boolean)
    ), selected AS MATERIALIZED (
        SELECT eligible.*,item.metadata FROM eligible JOIN kb_catalog.publication_sources_v1(
            p_space,ARRAY(SELECT eligible.source_version_ref FROM eligible)) item USING(source_version_ref)
    )
    SELECT selected.source_version_ref,jsonb_build_object(
        'source_ref',selected.source_ref,'source_version_ref',selected.source_version_ref,
        'source_label',metadata->'source_label','version_label',metadata->'version_label',
        'scope_digest',metadata->'scope_digest',
        'rights_digest',CASE WHEN NOT selected.pending_use THEN metadata->'rights_digest' END,
        'pending_use',selected.pending_use,
        'prior_conflict_group_refs',COALESCE((SELECT jsonb_agg(DISTINCT member->'conflict_group_ref'
                ORDER BY member->'conflict_group_ref') FROM kb_control.space_registry registry
              JOIN kb_catalog.query_retrieval_metadata_v1 snapshot ON snapshot.space_ref=registry.space_ref
              CROSS JOIN LATERAL jsonb_array_elements(snapshot.record->'source_items') member
             WHERE registry.space_ref=p_space AND snapshot.record_kind='freshness_snapshot'
               AND snapshot.record->>'knowledge_version_ref'=registry.active_knowledge_version_ref::text
               AND member->>'source_ref'=selected.source_ref::text AND member->'conflict_group_ref'<>'null'::jsonb),'[]'::jsonb),
        'conflict_group_ref',(SELECT value->'conflict_group_ref' FROM jsonb_array_elements(p_conflicts)
                              WHERE value->>'source_version_ref'=selected.source_version_ref::text))
      FROM selected;
$$;

CREATE FUNCTION kb_control.publication_source_page_v1(p_space uuid,p_authority jsonb,p_after uuid DEFAULT NULL)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE draft jsonb; result jsonb;
BEGIN
    IF p_authority IS NULL THEN RAISE EXCEPTION USING MESSAGE='management_access_denied'; END IF;
    PERFORM kb_control.require_management_access_context_v1(p_authority,p_space,'space.publication.v1',NULL);
    PERFORM set_config('kb_control.space_ref',p_space::text,true);
    draft:=kb_control.publication_draft_v1(p_space,p_authority);
    WITH eligible AS MATERIALIZED (
        SELECT * FROM kb_control.publication_eligible_sources_v1(p_space)
    ), page AS MATERIALIZED (
        SELECT * FROM eligible WHERE p_after IS NULL OR source_version_ref>p_after
         ORDER BY source_version_ref LIMIT 25
    )
    SELECT jsonb_build_object(
        'items',COALESCE((SELECT jsonb_agg(projected.record ORDER BY projected.source_version_ref)
            FROM kb_control.publication_project_sources_v1(p_space,
                COALESCE((SELECT jsonb_agg(to_jsonb(page) ORDER BY page.source_version_ref) FROM page),'[]'::jsonb),
                draft#>'{selection,conflicts}') projected),'[]'::jsonb),
        'next_after_ref',CASE WHEN EXISTS(SELECT 1 FROM eligible WHERE source_version_ref>
            (SELECT max(source_version_ref::text)::uuid FROM page))
            THEN (SELECT max(source_version_ref::text)::uuid FROM page) ELSE NULL END,
        'total',(SELECT count(*) FROM eligible)) INTO result;
    RETURN result;
END;
$$;

-- 人工草稿和空间规则使用相同的成员投影、条款核验、容量限制和快照摘要。
CREATE FUNCTION kb_control.publication_preflight_snapshot_v1(p_space uuid,p_authority jsonb,draft jsonb,policy jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE registry kb_control.space_registry%ROWTYPE; sources jsonb; excluded_sources jsonb;
    blockers jsonb:='[]'::jsonb; result jsonb; selection jsonb:=draft->'selection'; review jsonb;
    candidates jsonb; current_members uuid[]; usage_blockers jsonb;
BEGIN
    SELECT * INTO STRICT registry FROM kb_control.space_registry WHERE space_ref=p_space;
    PERFORM set_config('kb_control.space_ref',p_space::text,true);
    IF registry.state<>'active' THEN blockers:=blockers||'"publication_space_unavailable"'::jsonb; END IF;
    IF registry.pending_access_revision IS NOT NULL THEN blockers:=blockers||'"publication_sync_pending"'::jsonb; END IF;
    SELECT COALESCE(jsonb_agg(to_jsonb(item) ORDER BY item.source_version_ref),'[]'::jsonb) INTO candidates
      FROM kb_control.publication_eligible_sources_v1(p_space) item;
    -- 先应用完整草稿，再投影确认后的当前成员；分页与容量上限不能截断来源关系。
    WITH selected AS MATERIALIZED (
        SELECT * FROM jsonb_to_recordset(candidates)
            AS item(source_ref uuid,source_version_ref uuid,pending_use boolean)
         WHERE CASE WHEN selection->>'mode'='selected'
               THEN selection->'included_version_refs' ? item.source_version_ref::text
               ELSE NOT (selection->'excluded_version_refs' ? item.source_version_ref::text) END
    ), projected AS MATERIALIZED (
        SELECT * FROM kb_catalog.project_source_currentness_v1(p_space,statement_timestamp(),
            ARRAY(SELECT selected.source_version_ref FROM selected WHERE selected.pending_use))
    ) SELECT COALESCE(array_agg(selected.source_version_ref ORDER BY selected.source_version_ref),ARRAY[]::uuid[])
      INTO current_members FROM selected JOIN projected USING(source_version_ref)
     WHERE projected.governed AND projected.currentness='current'
       AND (projected.access_state='readable' OR selected.pending_use);
    WITH eligible AS MATERIALIZED (
        SELECT * FROM jsonb_to_recordset(candidates)
            AS item(source_ref uuid,source_version_ref uuid,pending_use boolean)
    ), chosen AS MATERIALIZED (
        SELECT eligible.*
          FROM eligible WHERE source_version_ref IN (
              SELECT version_ref FROM unnest(current_members) item(version_ref) ORDER BY version_ref LIMIT 1001
          ) OR selection->'excluded_version_refs' ? source_version_ref::text
            OR selection->'included_version_refs' ? source_version_ref::text
            OR EXISTS(SELECT 1 FROM jsonb_array_elements(selection->'exceptions') choice
                      WHERE choice->>'source_version_ref'=eligible.source_version_ref::text)
            OR EXISTS(SELECT 1 FROM jsonb_array_elements(selection->'conflicts') choice
                      WHERE choice->>'source_version_ref'=eligible.source_version_ref::text)
    ) SELECT COALESCE(jsonb_agg(item.record ORDER BY item.source_version_ref),'[]'::jsonb) INTO sources
      FROM kb_control.publication_project_sources_v1(p_space,
            COALESCE((SELECT jsonb_agg(to_jsonb(chosen) ORDER BY source_version_ref) FROM chosen),'[]'::jsonb),
            selection->'conflicts') item;
    IF EXISTS(SELECT 1 FROM (
        SELECT value #>> '{}' AS ref FROM jsonb_array_elements(selection->'excluded_version_refs')
        UNION SELECT value #>> '{}' FROM jsonb_array_elements(selection->'included_version_refs')
        UNION SELECT value->>'source_version_ref' FROM jsonb_array_elements(selection->'exceptions')
        UNION SELECT value->>'source_version_ref' FROM jsonb_array_elements(selection->'conflicts')) selected
        WHERE NOT EXISTS(SELECT 1 FROM jsonb_array_elements(sources) source WHERE source->>'source_version_ref'=selected.ref))
    THEN blockers:=blockers||'"publication_draft_stale"'::jsonb; END IF;
    SELECT COALESCE(jsonb_agg(item ORDER BY item->>'source_version_ref'),'[]'::jsonb) INTO excluded_sources
      FROM jsonb_array_elements(sources) item WHERE NOT ((item->>'source_version_ref')::uuid=ANY(current_members));
    SELECT COALESCE(jsonb_agg(item ORDER BY item->>'source_version_ref'),'[]'::jsonb) INTO sources
      FROM jsonb_array_elements(sources) item WHERE (item->>'source_version_ref')::uuid=ANY(current_members);
    -- 上限约束本次采用集合；已排除的资料不能让空间永久无法发布。
    IF jsonb_array_length(sources)>1000 THEN blockers:=blockers||'"publication_capacity_exceeded"'::jsonb; END IF;
    IF jsonb_array_length(sources)=0 THEN blockers:=blockers||'"publication_sources_empty"'::jsonb; END IF;
    SELECT COALESCE(jsonb_agg(jsonb_build_object('source_version_ref',item->'source_version_ref',
        'conflict_group_ref',item->'conflict_group_ref') ORDER BY item->>'source_version_ref'),'[]'::jsonb)
      INTO review FROM jsonb_array_elements(sources) item;
    -- 预留 bigint 修订的最大表示长度；正式构建仍保持既有 64 KiB 请求限制。
    IF octet_length(kb_catalog.canonical_json_v1(jsonb_build_object('schema_version',1,
        'operation_ref','01900000-0000-7000-8000-000000000000','command_type','knowledge_version.build.v1',
        'space_ref',p_space,'expected_access_revision','9223372036854775807',
        'payload',jsonb_build_object('build_scope','space','source_governance_review',review))))>65536
    THEN blockers:=blockers||'"publication_request_capacity_exceeded"'::jsonb; END IF;
    -- 只核本次待确认成员；已选例外须匹配操作者草稿摘要，不能因缺失或失效而回退默认规则。
    WITH selected_terms AS (
        SELECT source->>'source_version_ref' AS source_version_ref,
               CASE WHEN choice->>'source_version_ref' IS NULL THEN 'space_rule'
                    ELSE 'version_exception' END AS terms_source,
               CASE WHEN choice->>'source_version_ref' IS NULL THEN registry.usage_rule->'terms'
                    ELSE exception.terms END AS terms
          FROM jsonb_array_elements(sources) source
          LEFT JOIN jsonb_array_elements(selection->'exceptions') choice
            ON choice->>'source_version_ref'=source->>'source_version_ref'
          LEFT JOIN kb_control.publication_draft_exception exception
            ON (exception.space_ref,exception.identity_source,exception.actor_ref,exception.organization_ref,
                exception.source_version_ref)=(p_space,p_authority#>>'{actor,identity_source}',
                p_authority#>>'{actor,user_account_ref}',p_authority#>>'{actor,organization_context_ref}',
                (source->>'source_version_ref')::uuid)
           AND 'sha256:'||encode(exception.terms_digest,'hex')=choice->>'terms_digest'
         WHERE (source->>'pending_use')::boolean
    ), assessed AS (
        SELECT source_version_ref,terms_source,
               CASE WHEN terms IS NULL THEN 'missing'
                    WHEN (terms->>'valid_from')::timestamptz>statement_timestamp() THEN 'not_yet_valid'
                    WHEN (terms->>'expires_at')::timestamptz<=statement_timestamp() THEN 'expired'
               END AS reason FROM selected_terms
    ) SELECT COALESCE(jsonb_agg(to_jsonb(assessed) ORDER BY source_version_ref)
        FILTER (WHERE reason IS NOT NULL),'[]'::jsonb) INTO usage_blockers FROM assessed;
    IF usage_blockers<>'[]'::jsonb THEN blockers:=blockers||'"publication_use_terms_required"'::jsonb; END IF;
    -- 已知冲突不因重新打开页面或清空缺省值而被默认为无冲突。
    IF EXISTS(SELECT 1 FROM kb_catalog.query_retrieval_metadata_v1 snapshot
        CROSS JOIN LATERAL jsonb_array_elements(snapshot.record->'source_items') member
        WHERE snapshot.space_ref=p_space AND snapshot.record_kind='freshness_snapshot'
          AND snapshot.record->>'knowledge_version_ref'=registry.active_knowledge_version_ref::text
          AND member->'conflict_group_ref'<>'null'::jsonb AND EXISTS(
            SELECT 1 FROM jsonb_array_elements(sources) selected WHERE selected->>'source_ref'=member->>'source_ref'
              AND NOT EXISTS(SELECT 1 FROM jsonb_array_elements(selection->'conflicts') decision
                             WHERE decision->>'source_version_ref'=selected->>'source_version_ref')))
    THEN blockers:=blockers||'"publication_conflict_review_required"'::jsonb; END IF;
    result:=jsonb_build_object('space_ref',p_space,'access_revision',registry.access_revision::text,
        'rule_revision',registry.usage_rule_revision::text,'active_knowledge_version_ref',registry.active_knowledge_version_ref,
        'policy',policy,'draft_revision',draft->'revision','selection',selection,'sources',sources,
        'excluded_sources',excluded_sources,'blockers',blockers);
    result:=result||jsonb_build_object('reusable_candidate',kb_control.reusable_publication_candidate_v1(result));
    RETURN jsonb_build_object('snapshot',result||jsonb_build_object(
        'snapshot_digest','sha256:'||encode(sha256(kb_catalog.canonical_json_v1(result)),'hex')),
        'usage_blockers',usage_blockers);
END;
$$;

REVOKE ALL ON FUNCTION kb_control.publication_preflight_snapshot_v1(uuid,jsonb,jsonb,jsonb) FROM PUBLIC;

CREATE FUNCTION kb_control.publication_preflight_v1(p_space uuid,p_authority jsonb) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    IF p_authority IS NULL THEN RAISE EXCEPTION USING MESSAGE='management_access_denied'; END IF;
    PERFORM kb_control.require_management_access_context_v1(p_authority,p_space,'space.publication.v1',NULL);
    RETURN kb_control.publication_preflight_snapshot_v1(p_space,p_authority,
        kb_control.publication_draft_v1(p_space,p_authority),kb_control.publication_policy_v1(p_space,p_authority));
END;
$$;

CREATE FUNCTION kb_control.publication_view_v1(p_ref uuid) RETURNS jsonb
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT jsonb_build_object('publication_ref',run.publication_ref,'space_ref',run.space_ref,
        'revision',run.revision::text,'confirmation_revision',run.confirmation_revision,
        'phase',run.phase,'stop_requested',run.stop_requested,
        'require_second_confirmation',(run.snapshot#>>'{policy,require_second_confirmation}')::boolean,
        'candidate_version_ref',run.candidate_version_ref,'snapshot',run.snapshot,'blocker',run.blocker,
        'accepted_at',run.accepted_at,'completed_at',run.completed_at,'observed_at',statement_timestamp(),
        'actions',CASE WHEN run.completed_at IS NOT NULL OR run.stop_requested THEN '[]'::jsonb
            WHEN run.phase='awaiting_confirmation' THEN '["confirm","stop"]'::jsonb
            WHEN run.phase='blocked' THEN CASE WHEN run.blocker IN ('publication_snapshot_changed',
                    'publication_candidate_missing','publication_candidate_binding_invalid','publication_candidate_revision_invalid')
                THEN '["reconfirm","stop"]'::jsonb ELSE '["retry","reconfirm","stop"]'::jsonb END
            ELSE '["stop"]'::jsonb END,
        'steps',COALESCE((SELECT jsonb_agg(jsonb_build_object(
            'step_ref',step.step_ref,'kind',step.kind,'ordinal',step.ordinal,'attempt',step.attempt,
            'confirmation_revision',step.confirmation_revision,
            'operation_ref',step.operation_ref,'request_digest','sha256:'||encode(step.request_digest,'hex'),
            'state',COALESCE(operation.state,CASE WHEN step.confirmation_revision=run.confirmation_revision
                THEN 'prepared' ELSE 'superseded' END),'accepted_at',operation.accepted_at,
            'completed_at',operation.completed_at,'failure_code',operation.failure_code
        ) ORDER BY step.ordinal,step.attempt) FROM kb_control.publication_step step
          LEFT JOIN kb_control.operation operation USING(operation_ref) WHERE step.publication_ref=run.publication_ref),'[]'::jsonb))
      FROM kb_control.space_publication run WHERE run.publication_ref=p_ref;
$$;

CREATE FUNCTION kb_control.read_publication_v1(p_space uuid,p_authority jsonb,p_ref uuid DEFAULT NULL) RETURNS jsonb
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE selected uuid;
BEGIN
    IF p_authority IS NULL THEN RAISE EXCEPTION USING MESSAGE='management_access_denied'; END IF;
    PERFORM kb_control.require_management_access_context_v1(p_authority,p_space,'space.publication.v1',NULL);
    SELECT publication_ref INTO selected FROM kb_control.space_publication
      WHERE space_ref=p_space AND CASE WHEN p_ref IS NULL THEN completed_at IS NULL ELSE publication_ref=p_ref END;
    RETURN kb_control.publication_view_v1(selected);
END;
$$;

CREATE FUNCTION kb_control.freeze_publication_exceptions_v1(p_ref uuid,p_revision integer,p_authority jsonb,p_snapshot jsonb)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE expected integer; inserted integer;
BEGIN
    SELECT count(*) INTO expected FROM jsonb_array_elements(p_snapshot#>'{selection,exceptions}') exception
     WHERE EXISTS(SELECT 1 FROM jsonb_array_elements(p_snapshot->'sources') source
                  WHERE source->>'source_version_ref'=exception->>'source_version_ref');
    INSERT INTO kb_control.publication_confirmation_exception(publication_ref,confirmation_revision,source_version_ref,terms)
    SELECT p_ref,p_revision,draft.source_version_ref,draft.terms
      FROM jsonb_array_elements(p_snapshot#>'{selection,exceptions}') exception
      JOIN kb_control.publication_draft_exception draft ON draft.space_ref=(p_snapshot->>'space_ref')::uuid
       AND draft.identity_source=p_authority#>>'{actor,identity_source}'
       AND draft.actor_ref=p_authority#>>'{actor,user_account_ref}'
       AND draft.organization_ref=p_authority#>>'{actor,organization_context_ref}'
       AND draft.source_version_ref::text=exception->>'source_version_ref'
       AND 'sha256:'||encode(draft.terms_digest,'hex')=exception->>'terms_digest'
     WHERE EXISTS(SELECT 1 FROM jsonb_array_elements(p_snapshot->'sources') source
                  WHERE source->>'source_version_ref'=exception->>'source_version_ref');
    GET DIAGNOSTICS inserted = ROW_COUNT;
    IF inserted<>expected THEN RAISE EXCEPTION USING MESSAGE='publication_snapshot_changed'; END IF;
END;
$$;

-- 调用方已锁定空间并验证输入；两种来源沿用同一冻结事务和发布步骤。
CREATE FUNCTION kb_control.freeze_publication_v1(p_ref uuid,p_space uuid,snapshot jsonb,digest bytea,
    p_authority jsonb,p_caller bigint) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    INSERT INTO kb_control.operation(operation_ref,space_ref,command_type,request_digest,caller_uid,state,accepted_authority)
      VALUES(p_ref,p_space,'space.publication.v1',digest,p_caller,'accepted',p_authority);
    INSERT INTO kb_control.space_publication(publication_ref,space_ref,snapshot,phase,candidate_version_ref)
      VALUES(p_ref,p_space,snapshot,CASE WHEN snapshot->>'reusable_candidate' IS NULL THEN 'confirming_usage'
        WHEN (snapshot#>>'{policy,require_second_confirmation}')::boolean THEN 'awaiting_confirmation' ELSE 'activating' END,
        (snapshot#>>'{reusable_candidate,knowledge_version_ref}')::uuid);
    INSERT INTO kb_control.publication_confirmation(publication_ref,revision,snapshot,actor)
      VALUES(p_ref,1,snapshot,COALESCE(p_authority->'actor',p_authority));
    PERFORM kb_control.freeze_publication_exceptions_v1(p_ref,1,p_authority,snapshot);
    RETURN kb_control.publication_view_v1(p_ref);
END;
$$;

REVOKE ALL ON FUNCTION kb_control.freeze_publication_v1(uuid,uuid,jsonb,bytea,jsonb,bigint) FROM PUBLIC;

CREATE FUNCTION kb_control.start_publication_v1(p_ref uuid,p_space uuid,p_snapshot text,p_draft bigint,
    p_authority jsonb,p_caller bigint) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE snapshot jsonb; active uuid; digest bytea; original kb_control.operation%ROWTYPE;
BEGIN
    IF p_authority IS NULL THEN RAISE EXCEPTION USING MESSAGE='management_access_denied'; END IF;
    PERFORM kb_control.require_management_access_context_v1(p_authority,p_space,'space.publication.v1',NULL);
    PERFORM pg_catalog.pg_advisory_xact_lock_shared(1230263115,1112944691);
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(
        'administrative_operation:'||p_ref::text,0));
    PERFORM 1 FROM kb_control.space_registry WHERE space_ref=p_space FOR UPDATE;
    digest:=sha256(kb_catalog.canonical_json_v1(jsonb_build_object('space_ref',p_space,
        'snapshot_digest',p_snapshot,'draft_revision',p_draft::text)));
    SELECT * INTO original FROM kb_control.operation WHERE operation_ref=p_ref;
    IF FOUND THEN
        IF original.command_type<>'space.publication.v1' OR original.request_digest<>digest
           OR original.accepted_authority->'actor' IS DISTINCT FROM p_authority->'actor'
        THEN RAISE EXCEPTION USING MESSAGE='operation_request_conflict'; END IF;
        RETURN kb_control.publication_view_v1(p_ref);
    END IF;
    SELECT publication_ref INTO active FROM kb_control.space_publication WHERE space_ref=p_space AND completed_at IS NULL;
    IF active IS NOT NULL THEN RETURN kb_control.publication_view_v1(active); END IF;
    snapshot:=kb_control.publication_preflight_v1(p_space,p_authority)->'snapshot';
    IF snapshot->>'snapshot_digest' IS DISTINCT FROM p_snapshot OR (snapshot->>'draft_revision')::bigint IS DISTINCT FROM p_draft
    THEN RAISE EXCEPTION USING MESSAGE='publication_snapshot_changed'; END IF;
    IF snapshot->'blockers'<>'[]'::jsonb THEN RAISE EXCEPTION USING MESSAGE='publication_preflight_blocked'; END IF;
    RETURN kb_control.freeze_publication_v1(p_ref,p_space,snapshot,digest,p_authority,p_caller);
END;
$$;

CREATE FUNCTION kb_control.publication_action_v1(p_ref uuid,p_action text,p_expected bigint,p_command uuid,p_authority jsonb,
    p_snapshot text DEFAULT NULL,p_draft bigint DEFAULT NULL)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE run kb_control.space_publication%ROWTYPE; previous kb_control.publication_action%ROWTYPE; fresh jsonb;
BEGIN
    SELECT * INTO STRICT run FROM kb_control.space_publication WHERE publication_ref=p_ref FOR UPDATE;
    IF p_authority IS NULL THEN RAISE EXCEPTION USING MESSAGE='management_access_denied'; END IF;
    PERFORM kb_control.require_management_access_context_v1(p_authority,run.space_ref,'space.publication.v1',NULL);
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(
        'publication_action:'||p_command::text,0));
    SELECT * INTO previous FROM kb_control.publication_action WHERE command_ref=p_command;
    IF FOUND THEN
        IF (previous.publication_ref,previous.action,previous.expected_revision,previous.snapshot_digest,previous.draft_revision)
           IS DISTINCT FROM (p_ref,p_action,p_expected,p_snapshot,p_draft)
           OR previous.actor IS DISTINCT FROM p_authority->'actor'
        THEN RAISE EXCEPTION USING MESSAGE='operation_request_conflict'; END IF;
        RETURN kb_control.publication_view_v1(p_ref);
    END IF;
    IF run.revision<>p_expected THEN RAISE EXCEPTION USING MESSAGE='publication_revision_changed'; END IF;
    IF run.completed_at IS NOT NULL OR p_action NOT IN ('confirm','reconfirm','retry','stop')
       OR NOT (kb_control.publication_view_v1(p_ref)->'actions' ? p_action)
       OR (p_action<>'reconfirm' AND (p_snapshot IS NOT NULL OR p_draft IS NOT NULL))
    THEN RAISE EXCEPTION USING MESSAGE='publication_action_unavailable'; END IF;
    IF p_action='reconfirm' THEN
        IF EXISTS(SELECT 1 FROM kb_control.publication_step step JOIN kb_control.operation operation USING(operation_ref)
            WHERE step.publication_ref=p_ref AND (operation.state IN ('accepted','running','result_unknown')
                OR (kb_control.operation_progress_v1(operation.operation_ref)->>'needs_refresh')::boolean))
        THEN RAISE EXCEPTION USING MESSAGE='publication_step_still_running'; END IF;
        PERFORM 1 FROM kb_control.space_registry WHERE space_ref=run.space_ref FOR UPDATE;
        fresh:=kb_control.publication_preflight_v1(run.space_ref,p_authority)->'snapshot';
        IF fresh->>'snapshot_digest' IS DISTINCT FROM p_snapshot OR (fresh->>'draft_revision')::bigint IS DISTINCT FROM p_draft
        THEN RAISE EXCEPTION USING MESSAGE='publication_snapshot_changed'; END IF;
        IF fresh->'blockers'<>'[]'::jsonb THEN RAISE EXCEPTION USING MESSAGE='publication_preflight_blocked'; END IF;
        -- 再确认只修改本次范围；首次固定的发布策略不随空间配置变化。
        fresh:=jsonb_set(fresh,'{policy}',run.snapshot->'policy')-'snapshot_digest';
        fresh:=fresh||jsonb_build_object('snapshot_digest','sha256:'||encode(sha256(kb_catalog.canonical_json_v1(fresh)),'hex'));
        INSERT INTO kb_control.publication_confirmation(publication_ref,revision,snapshot,actor)
          VALUES(p_ref,run.confirmation_revision+1,fresh,p_authority->'actor');
        PERFORM kb_control.freeze_publication_exceptions_v1(p_ref,run.confirmation_revision+1,p_authority,fresh);
    END IF;
    INSERT INTO kb_control.publication_action(command_ref,publication_ref,action,expected_revision,actor,snapshot_digest,draft_revision)
      VALUES(p_command,p_ref,p_action,p_expected,p_authority->'actor',p_snapshot,p_draft);
    UPDATE kb_control.space_publication SET revision=revision+1,lease_ref=NULL,lease_until=NULL,
        confirmation_revision=confirmation_revision+CASE WHEN p_action='reconfirm' THEN 1 ELSE 0 END,
        snapshot=COALESCE(fresh,snapshot),
        candidate_version_ref=CASE WHEN p_action='reconfirm' THEN (fresh#>>'{reusable_candidate,knowledge_version_ref}')::uuid ELSE candidate_version_ref END,
        retry_requested=p_action='retry',
        stop_requested=stop_requested OR p_action='stop',
        activation_confirmed=CASE WHEN p_action='reconfirm' THEN false ELSE activation_confirmed OR p_action='confirm' END,
        phase=CASE WHEN p_action='stop' THEN 'stopping' WHEN p_action='confirm' THEN 'activating'
            WHEN p_action='reconfirm' AND fresh->>'reusable_candidate' IS NOT NULL THEN
                CASE WHEN (fresh#>>'{policy,require_second_confirmation}')::boolean THEN 'awaiting_confirmation' ELSE 'activating' END
            ELSE 'confirming_usage' END,
        blocker=NULL,next_attempt_at=clock_timestamp() WHERE publication_ref=p_ref;
    RETURN kb_control.publication_view_v1(p_ref);
END;
$$;

REVOKE ALL ON FUNCTION kb_control.publication_policy_v1(uuid,jsonb,bigint,boolean),
    kb_control.publication_draft_v1(uuid,jsonb,bigint,jsonb),
    kb_control.publication_draft_exception_v1(uuid,jsonb,uuid,bigint,jsonb),
    kb_control.publication_eligible_sources_v1(uuid),kb_control.publication_project_sources_v1(uuid,jsonb,jsonb),
    kb_control.publication_source_page_v1(uuid,jsonb,uuid),
    kb_control.publication_preflight_v1(uuid,jsonb),kb_control.publication_view_v1(uuid),
    kb_control.freeze_publication_exceptions_v1(uuid,integer,jsonb,jsonb),
    kb_control.read_publication_v1(uuid,jsonb,uuid),kb_control.start_publication_v1(uuid,uuid,text,bigint,jsonb,bigint),
    kb_control.publication_action_v1(uuid,text,bigint,uuid,jsonb,text,bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.publication_policy_v1(uuid,jsonb,bigint,boolean),
    kb_control.publication_draft_v1(uuid,jsonb,bigint,jsonb),
    kb_control.publication_draft_exception_v1(uuid,jsonb,uuid,bigint,jsonb),kb_control.publication_preflight_v1(uuid,jsonb),
    kb_control.publication_source_page_v1(uuid,jsonb,uuid),
    kb_control.read_publication_v1(uuid,jsonb,uuid),kb_control.start_publication_v1(uuid,uuid,text,bigint,jsonb,bigint),
    kb_control.publication_action_v1(uuid,text,bigint,uuid,jsonb,text,bigint) TO kb_control_service;
