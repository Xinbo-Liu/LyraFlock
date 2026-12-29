-- Name: import_package; Type: TABLE; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE TABLE kb_catalog.import_package (
    space_ref uuid NOT NULL,
    import_package_ref uuid NOT NULL,
    manifest_canonical_bytes bytea NOT NULL,
    manifest_digest bytea NOT NULL,
    producer_identity_source text NOT NULL,
    producer_ref text NOT NULL,
    object_count integer NOT NULL,
    total_size_bytes bigint NOT NULL,
    state text NOT NULL,
    processing_stage text,
    processing_revision bigint NOT NULL,
    processing_claim_ref uuid,
    processing_claim_expires_at timestamp(6) with time zone,
    processing_last_heartbeat_at timestamp(6) with time zone,
    processing_operation_ref uuid,
    terminal_failure_codes text[],
    finished_at timestamp(6) with time zone,
    terminal_operation_ref uuid,
    created_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT import_package_check CHECK ((((state = 'processing'::text) AND (processing_stage IS NOT NULL) AND (processing_claim_ref IS NOT NULL) AND (processing_claim_expires_at IS NOT NULL) AND (processing_last_heartbeat_at IS NOT NULL) AND (processing_operation_ref IS NOT NULL) AND (terminal_failure_codes IS NULL) AND (finished_at IS NULL) AND (terminal_operation_ref IS NULL)) OR ((state = 'accepted'::text) AND (processing_stage IS NULL) AND (processing_claim_ref IS NULL) AND (processing_claim_expires_at IS NULL) AND (processing_last_heartbeat_at IS NULL) AND (processing_operation_ref IS NULL) AND (cardinality(terminal_failure_codes) = 0) AND (finished_at IS NOT NULL) AND (terminal_operation_ref IS NOT NULL)) OR ((state = 'rejected'::text) AND (processing_stage IS NULL) AND (processing_claim_ref IS NULL) AND (processing_claim_expires_at IS NULL) AND (processing_last_heartbeat_at IS NULL) AND (processing_operation_ref IS NULL) AND (cardinality(terminal_failure_codes) > 0) AND (finished_at IS NOT NULL) AND (terminal_operation_ref IS NOT NULL)) OR ((state = ANY (ARRAY['failed_retryable'::text, 'failed_terminal'::text, 'canceled'::text])) AND (processing_stage IS NULL) AND (processing_claim_ref IS NULL) AND (processing_claim_expires_at IS NULL) AND (processing_last_heartbeat_at IS NULL) AND (processing_operation_ref IS NULL) AND (cardinality(terminal_failure_codes) > 0) AND (finished_at IS NOT NULL) AND (terminal_operation_ref IS NOT NULL)))),
    CONSTRAINT import_package_import_package_ref_check CHECK ((((get_byte(uuid_send(import_package_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(import_package_ref), 8) >> 6) = 2))),
    CONSTRAINT import_package_manifest_digest_check CHECK ((octet_length(manifest_digest) = 32)),
    CONSTRAINT import_package_object_count_check CHECK (((object_count >= 1) AND (object_count <= 1000))),
    CONSTRAINT import_package_processing_claim_ref_check CHECK (((processing_claim_ref IS NULL) OR (((get_byte(uuid_send(processing_claim_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(processing_claim_ref), 8) >> 6) = 2)))),
    CONSTRAINT import_package_processing_revision_check CHECK ((processing_revision > 0)),
    CONSTRAINT import_package_processing_stage_check CHECK ((processing_stage = ANY (ARRAY['identity_check'::text, 'malware_scan'::text, 'parse'::text, 'content_scan'::text, 'catalog_commit'::text]))),
    CONSTRAINT import_package_producer_ref_check CHECK ((producer_ref <> ''::text)),
    CONSTRAINT import_package_producer_identity_source_check CHECK (producer_identity_source IN ('workbench')),
    CONSTRAINT import_package_state_check CHECK ((state = ANY (ARRAY['processing'::text, 'accepted'::text, 'rejected'::text, 'failed_retryable'::text, 'failed_terminal'::text, 'canceled'::text]))),
    CONSTRAINT import_package_total_size_bytes_check CHECK (((total_size_bytes >= 1) AND (total_size_bytes <= '8589934592'::bigint)))
);

ALTER TABLE ONLY kb_catalog.import_package FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_catalog.import_package OWNER TO kb_catalog_owner;

--
-- Name: advance_import_package_processing(uuid, uuid, bigint, uuid, text, timestamp with time zone, text, text[]); Type: FUNCTION; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE FUNCTION kb_catalog.advance_import_package_processing(p_space_ref uuid, p_import_package_ref uuid, p_expected_revision bigint, p_processing_claim_ref uuid, p_next_stage text, p_processing_claim_expires_at timestamp with time zone, p_terminal_state text, p_failure_codes text[]) RETURNS SETOF kb_catalog.import_package
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $_$
DECLARE
    current_stage text;
    allowed_next_stage text;
BEGIN
    SELECT package.processing_stage
      INTO current_stage
      FROM kb_catalog.import_package AS package
     WHERE package.space_ref = p_space_ref
       AND package.import_package_ref = p_import_package_ref
       AND package.state = 'processing'
       AND package.processing_revision = p_expected_revision
       AND package.processing_claim_ref = p_processing_claim_ref
       AND (
           p_terminal_state IS NOT NULL
           OR package.processing_claim_expires_at >= pg_catalog.clock_timestamp()
       )
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING MESSAGE = 'import_processing_revision_or_claim_conflict';
    END IF;
    allowed_next_stage := CASE current_stage
        WHEN 'identity_check' THEN 'malware_scan'
        WHEN 'malware_scan' THEN 'parse'
        WHEN 'parse' THEN 'content_scan'
        WHEN 'content_scan' THEN 'catalog_commit'
        ELSE NULL
    END;
    IF p_next_stage IS NULL THEN
        p_next_stage := current_stage;
    END IF;
    IF p_terminal_state IS NULL AND p_next_stage IS DISTINCT FROM current_stage
       AND p_next_stage IS DISTINCT FROM allowed_next_stage THEN
        RAISE EXCEPTION USING MESSAGE = 'import_processing_stage_conflict';
    END IF;
    IF p_terminal_state IS NOT NULL
       AND p_terminal_state NOT IN ('rejected', 'failed_retryable', 'failed_terminal', 'canceled') THEN
        RAISE EXCEPTION USING MESSAGE = 'import_processing_terminal_state_invalid';
    END IF;
    IF p_terminal_state IS NULL AND p_failure_codes IS NOT NULL THEN
        RAISE EXCEPTION USING MESSAGE = 'import_nonterminal_failure_codes_forbidden';
    END IF;
    IF p_terminal_state IS NOT NULL
       AND COALESCE(pg_catalog.cardinality(p_failure_codes), 0) = 0 THEN
        RAISE EXCEPTION USING MESSAGE = 'import_terminal_failure_codes_required';
    END IF;
    IF EXISTS (
        SELECT 1 FROM pg_catalog.unnest(p_failure_codes) AS failure(code)
         WHERE failure.code IS NULL
            OR failure.code !~ '^[a-z][a-z0-9_]{0,127}$'
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'import_failure_code_invalid';
    END IF;
    IF p_failure_codes IS NOT NULL AND p_failure_codes IS DISTINCT FROM ARRAY(
        SELECT distinct_failure.code
          FROM (
              SELECT DISTINCT failure.code
                FROM pg_catalog.unnest(p_failure_codes) AS failure(code)
          ) AS distinct_failure
         ORDER BY pg_catalog.convert_to(distinct_failure.code, 'UTF8')
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'import_failure_codes_not_canonical';
    END IF;
    IF p_terminal_state IS NULL AND p_processing_claim_expires_at <= pg_catalog.clock_timestamp() THEN
        RAISE EXCEPTION USING MESSAGE = 'import_processing_claim_expired';
    END IF;
    RETURN QUERY
    UPDATE kb_catalog.import_package AS package
       SET processing_stage = CASE WHEN p_terminal_state IS NULL THEN p_next_stage ELSE NULL END,
           processing_revision = package.processing_revision + 1,
           processing_claim_expires_at = CASE
               WHEN p_terminal_state IS NULL THEN p_processing_claim_expires_at ELSE NULL END,
           processing_last_heartbeat_at = CASE
               WHEN p_terminal_state IS NULL THEN pg_catalog.clock_timestamp() ELSE NULL END,
           processing_claim_ref = CASE WHEN p_terminal_state IS NULL THEN p_processing_claim_ref ELSE NULL END,
           processing_operation_ref = CASE WHEN p_terminal_state IS NULL THEN package.processing_operation_ref ELSE NULL END,
           state = COALESCE(p_terminal_state, 'processing'),
           terminal_failure_codes = p_failure_codes,
           finished_at = CASE WHEN p_terminal_state IS NOT NULL THEN pg_catalog.clock_timestamp() ELSE NULL END,
           terminal_operation_ref = CASE
               WHEN p_terminal_state IS NOT NULL THEN package.processing_operation_ref ELSE NULL END
     WHERE package.space_ref = p_space_ref
       AND package.import_package_ref = p_import_package_ref
    RETURNING package.*;
END;
$_$;


ALTER FUNCTION kb_catalog.advance_import_package_processing(p_space_ref uuid, p_import_package_ref uuid, p_expected_revision bigint, p_processing_claim_ref uuid, p_next_stage text, p_processing_claim_expires_at timestamp with time zone, p_terminal_state text, p_failure_codes text[]) OWNER TO kb_catalog_owner;

--
-- Name: source; Type: TABLE; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE TABLE kb_catalog.source (
    space_ref uuid NOT NULL,
    source_ref uuid NOT NULL,
    -- 首次接受的共享导入生产者是稳定归属；后续版本不能更换资料所有者。
    owner_identity_source text NOT NULL CHECK (owner_identity_source IN ('workbench')),
    owner_ref text NOT NULL CHECK (length(owner_ref) BETWEEN 1 AND 256),
    -- 整份资料显式设定的规则适用于后续版本；NULL 保留原导入对象各自的初始规则。
    assigned_acl_policy_ref uuid,
    assigned_acl_policy_version bigint,
    source_label text NOT NULL,
    classification text NOT NULL,
    access_state text NOT NULL,
    current_source_version_ref uuid NOT NULL,
    created_operation_ref uuid NOT NULL,
    created_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    recycled_at timestamp(6) with time zone,
    purge_after timestamp(6) with time zone,
    recycle_operation_ref uuid,
    CONSTRAINT source_access_state_check CHECK ((access_state = ANY (ARRAY['readable'::text, 'recycled'::text, 'revoked'::text]))),
    CONSTRAINT source_recycle_state_check CHECK (
        (recycled_at IS NULL AND purge_after IS NULL AND recycle_operation_ref IS NULL AND access_state <> 'recycled')
        OR (recycled_at IS NOT NULL AND purge_after IS NOT NULL AND recycle_operation_ref IS NOT NULL
            AND pg_catalog.isfinite(recycled_at) AND purge_after = recycled_at + interval '30 days'
            AND access_state IN ('recycled', 'revoked'))
    ),
    CONSTRAINT source_source_label_check CHECK ((source_label <> ''::text)),
    CONSTRAINT source_assigned_policy_check CHECK (
        (assigned_acl_policy_ref IS NULL AND assigned_acl_policy_version IS NULL)
        OR (assigned_acl_policy_ref IS NOT NULL AND assigned_acl_policy_version IS NOT NULL AND assigned_acl_policy_version>0)),
    CONSTRAINT source_source_ref_check CHECK ((((get_byte(uuid_send(source_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(source_ref), 8) >> 6) = 2)))
);

ALTER TABLE ONLY kb_catalog.source FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_catalog.source OWNER TO kb_catalog_owner;

--
-- Name: apply_source_access_state(uuid, uuid, text); Type: FUNCTION; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE FUNCTION kb_catalog.apply_source_access_state(p_space_ref uuid, p_source_ref uuid, p_new_access_state text) RETURNS SETOF kb_catalog.source
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
    action_code text;
    expected_source_version_ref uuid;
    expected_rights_expires_at timestamptz;
BEGIN
    action_code := pg_catalog.split_part(p_new_access_state, '|', 1);
    IF action_code NOT IN (
        'inspect_readable', 'inspect_unrevoked', 'inspect_rights_expired', 'revoked', 'rights_expired',
        'recycled', 'restore'
    ) OR (
        action_code IN ('inspect_readable', 'inspect_unrevoked', 'revoked', 'restore')
        AND p_new_access_state <> action_code
    ) OR (
        action_code IN ('inspect_rights_expired', 'rights_expired')
        AND (
            pg_catalog.split_part(p_new_access_state, '|', 2) = ''
            OR pg_catalog.split_part(p_new_access_state, '|', 3) = ''
            OR pg_catalog.split_part(p_new_access_state, '|', 4) <> ''
        )
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'source_access_transition_invalid';
    END IF;

    IF action_code IN ('inspect_rights_expired', 'rights_expired') THEN
        expected_source_version_ref :=
            pg_catalog.split_part(p_new_access_state, '|', 2)::uuid;
        expected_rights_expires_at :=
            pg_catalog.split_part(p_new_access_state, '|', 3)::timestamptz;
    END IF;

    IF action_code = 'recycled' THEN
        IF pg_catalog.split_part(p_new_access_state, '|', 2) = ''
           OR pg_catalog.split_part(p_new_access_state, '|', 3) <> '' THEN
            RAISE EXCEPTION USING MESSAGE = 'source_recycle_operation_invalid';
        END IF;
        RETURN QUERY
        UPDATE kb_catalog.source AS source_row
           SET access_state = 'recycled', recycled_at = pg_catalog.transaction_timestamp(),
               purge_after = pg_catalog.transaction_timestamp() + interval '30 days',
               recycle_operation_ref = pg_catalog.split_part(p_new_access_state, '|', 2)::uuid
         WHERE source_row.space_ref = p_space_ref AND source_row.source_ref = p_source_ref
           AND source_row.access_state = 'readable'
        RETURNING source_row.*;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'source_recycle_state_conflict';
        END IF;
        RETURN;
    ELSIF action_code = 'restore' THEN
        RETURN QUERY
        UPDATE kb_catalog.source AS source_row
           SET access_state = 'readable', recycled_at = NULL, purge_after = NULL, recycle_operation_ref = NULL
         WHERE source_row.space_ref = p_space_ref AND source_row.source_ref = p_source_ref
           AND source_row.access_state = 'recycled' AND source_row.purge_after > pg_catalog.clock_timestamp()
           AND kb_catalog.source_restore_reason_v1(
               p_space_ref, p_source_ref, source_row.current_source_version_ref, pg_catalog.clock_timestamp()
           ) IS NULL
        RETURNING source_row.*;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'source_restore_not_allowed';
        END IF;
        RETURN;
    ELSIF action_code IN ('inspect_readable', 'inspect_unrevoked') THEN
        RETURN QUERY
        SELECT source_row.*
          FROM kb_catalog.source AS source_row
         WHERE source_row.space_ref = p_space_ref
           AND source_row.source_ref = p_source_ref
           AND (source_row.access_state = 'readable'
                OR (action_code = 'inspect_unrevoked' AND source_row.access_state = 'recycled'))
         FOR SHARE;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'source_access_revision_conflict';
        END IF;
        RETURN;
    ELSIF action_code IN ('inspect_rights_expired', 'rights_expired') THEN
        RETURN QUERY
        SELECT source_row.*
          FROM kb_catalog.source AS source_row
          JOIN kb_catalog.source_version AS source_version
            ON (source_version.space_ref, source_version.source_ref)
             = (source_row.space_ref, source_row.source_ref)
          JOIN kb_catalog.import_package AS package
            ON (package.space_ref, package.import_package_ref)
             = (source_version.space_ref, source_version.import_package_ref)
           AND package.state = 'accepted'
         WHERE source_row.space_ref = p_space_ref
           AND source_row.source_ref = p_source_ref
           AND source_row.access_state IN ('readable', 'recycled')
           AND source_version.source_version_ref = expected_source_version_ref
           AND source_version.rights_expires_at = expected_rights_expires_at
           AND source_version.rights_expires_at <= pg_catalog.clock_timestamp()
         FOR SHARE OF source_row, source_version;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'source_rights_expiry_revision_conflict';
        END IF;
        -- 版本权利时间由不可变声明和当前 UTC 派生；此操作只核验，不撤销整条来源。
        RETURN;
    END IF;

    RETURN QUERY
    UPDATE kb_catalog.source AS source_row
       SET access_state = 'revoked'
     WHERE source_row.space_ref = p_space_ref
       AND source_row.source_ref = p_source_ref
       AND source_row.access_state IN ('readable', 'recycled')
       AND action_code = 'revoked'
    RETURNING source_row.*;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING MESSAGE = 'source_access_revision_conflict';
    END IF;
END;
$$;


ALTER FUNCTION kb_catalog.apply_source_access_state(p_space_ref uuid, p_source_ref uuid, p_new_access_state text) OWNER TO kb_catalog_owner;

--
-- Name: material_acl_binding; Type: TABLE; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE TABLE kb_catalog.material_acl_binding (
    space_ref uuid NOT NULL,
    material_ref uuid NOT NULL,
    acl_policy_ref uuid NOT NULL,
    acl_policy_version bigint NOT NULL,
    effective_access_revision bigint NOT NULL,
    updated_operation_ref uuid NOT NULL,
    updated_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT material_acl_binding_effective_access_revision_check CHECK ((effective_access_revision > 0))
);

ALTER TABLE ONLY kb_catalog.material_acl_binding FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_catalog.material_acl_binding OWNER TO kb_catalog_owner;

--
-- Name: assign_material_policy(uuid, uuid, uuid, bigint, bigint, uuid); Type: FUNCTION; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE FUNCTION kb_catalog.assign_material_policy(p_space_ref uuid, p_material_ref uuid, p_acl_policy_ref uuid, p_acl_policy_version bigint, p_effective_access_revision bigint, p_operation_ref uuid) RETURNS SETOF kb_catalog.material_acl_binding
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
BEGIN
    IF p_effective_access_revision = 0 AND p_operation_ref IS NULL THEN
        RETURN QUERY
        SELECT binding.*
          FROM kb_catalog.material_acl_binding AS binding
         WHERE binding.space_ref = p_space_ref AND binding.material_ref = p_material_ref
         FOR SHARE;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'material_policy_binding_missing';
        END IF;
        RETURN;
    END IF;
    IF p_effective_access_revision <= 0 OR p_operation_ref IS NULL THEN
        RAISE EXCEPTION USING MESSAGE = 'material_policy_assignment_identity_invalid';
    END IF;
    RETURN QUERY
    UPDATE kb_catalog.material_acl_binding AS binding
       SET acl_policy_ref = p_acl_policy_ref,
           acl_policy_version = p_acl_policy_version,
           effective_access_revision = p_effective_access_revision,
           updated_operation_ref = p_operation_ref,
           updated_at = pg_catalog.clock_timestamp()
     WHERE binding.space_ref = p_space_ref AND binding.material_ref = p_material_ref
    RETURNING binding.*;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING MESSAGE = 'material_policy_binding_missing';
    END IF;
END;
$$;


ALTER FUNCTION kb_catalog.assign_material_policy(p_space_ref uuid, p_material_ref uuid, p_acl_policy_ref uuid, p_acl_policy_version bigint, p_effective_access_revision bigint, p_operation_ref uuid) OWNER TO kb_catalog_owner;

--

CREATE FUNCTION kb_catalog.require_import_source_ownership_v1(p_space_ref uuid,p_manifest jsonb,p_audience text,
    p_authority jsonb)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    IF p_audience NOT IN ('organization_private','platform_public') OR p_audience IS NULL THEN
        RAISE EXCEPTION USING MESSAGE='import_space_audience_invalid';
    END IF;
    IF p_authority IS NOT NULL AND (p_manifest->>'producer_identity_source',p_manifest->>'producer_ref')
       IS DISTINCT FROM (p_authority#>>'{actor,identity_source}',p_authority#>>'{actor,user_account_ref}') THEN
        RAISE EXCEPTION USING MESSAGE='import_manifest_producer_conflict';
    END IF;
    IF p_audience='organization_private'
       AND COALESCE(p_authority->>'role','member') NOT IN ('organization_admin','platform_admin') AND EXISTS(
        SELECT 1 FROM pg_catalog.jsonb_array_elements(p_manifest->'objects') object
        JOIN kb_catalog.source source
          ON source.space_ref=p_space_ref AND source.source_ref::text=object->>'source_ref'
        WHERE (source.owner_identity_source,source.owner_ref) IS DISTINCT FROM
              (p_manifest->>'producer_identity_source',p_manifest->>'producer_ref')
    ) THEN RAISE EXCEPTION USING MESSAGE='import_source_owner_conflict'; END IF;
END;
$$;
REVOKE ALL ON FUNCTION kb_catalog.require_import_source_ownership_v1(uuid,jsonb,text,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.require_import_source_ownership_v1(uuid,jsonb,text,jsonb) TO kb_control_owner;

-- 单独回收过期领取，数据库时钟与行锁共同裁定，续租和回收只有一方能成功。
CREATE FUNCTION kb_catalog.expire_import_claim_v1() RETURNS SETOF kb_catalog.import_package
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    PERFORM pg_catalog.pg_advisory_xact_lock(1230263115, 1229869908);
    RETURN QUERY UPDATE kb_catalog.import_package AS package
       SET state='failed_retryable', processing_stage=NULL, processing_revision=processing_revision+1,
           processing_claim_ref=NULL, processing_claim_expires_at=NULL, processing_last_heartbeat_at=NULL,
           processing_operation_ref=NULL, terminal_failure_codes=ARRAY['import_processing_claim_expired']::text[],
           finished_at=pg_catalog.clock_timestamp(), terminal_operation_ref=processing_operation_ref
     WHERE state='processing' AND processing_claim_expires_at < pg_catalog.clock_timestamp()
     RETURNING package.*;
END;
$$;
ALTER FUNCTION kb_catalog.expire_import_claim_v1() OWNER TO kb_catalog_owner;
REVOKE ALL ON FUNCTION kb_catalog.expire_import_claim_v1() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.expire_import_claim_v1() TO kb_control_owner;

CREATE FUNCTION kb_catalog.available_import_slots_v1() RETURNS integer
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $$
    SELECT 2 - pg_catalog.count(*)::integer
      FROM (SELECT 1 FROM kb_catalog.import_package WHERE state='processing' LIMIT 2) AS occupied;
$$;
ALTER FUNCTION kb_catalog.available_import_slots_v1() OWNER TO kb_catalog_owner;
REVOKE ALL ON FUNCTION kb_catalog.available_import_slots_v1() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.available_import_slots_v1() TO kb_control_owner;

CREATE FUNCTION kb_catalog.begin_import_package_processing(p_space_ref uuid, p_import_package_ref uuid, p_manifest_canonical_bytes bytea, p_manifest_digest_input_canonical_bytes bytea, p_manifest_digest bytea, p_processing_claim_ref uuid, p_processing_claim_expires_at timestamp with time zone, p_processing_operation_ref uuid) RETURNS SETOF kb_catalog.import_package
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
    active_package kb_catalog.import_package%ROWTYPE;
    expired_package kb_catalog.import_package%ROWTYPE;
    requested_claim_expired boolean := false;
    manifest_document jsonb;
    manifest_digest_input_document jsonb;
    manifest_keys text[];
    digest_input_keys text[];
    derived_producer_ref text;
    derived_producer_identity_source text;
    derived_object_count integer;
    derived_total_size_bytes bigint;
BEGIN
    -- 仅领取事务核对宿主的两个名额。解析与扫描在各包自己的租约中进行。
    PERFORM pg_catalog.pg_advisory_xact_lock(1230263115, 1229869908);

    IF p_processing_claim_expires_at <= pg_catalog.clock_timestamp() THEN
        RAISE EXCEPTION USING MESSAGE = 'import_processing_claim_expired';
    END IF;
    IF pg_catalog.octet_length(p_manifest_digest) IS DISTINCT FROM 32
       OR p_manifest_canonical_bytes IS NULL
       OR p_manifest_digest_input_canonical_bytes IS NULL THEN
        RAISE EXCEPTION USING MESSAGE = 'import_manifest_identity_invalid';
    END IF;
    BEGIN
        manifest_document := pg_catalog.convert_from(p_manifest_canonical_bytes, 'UTF8')::jsonb;
        manifest_digest_input_document := pg_catalog.convert_from(
            p_manifest_digest_input_canonical_bytes, 'UTF8'
        )::jsonb;
    EXCEPTION
        WHEN OTHERS THEN
            RAISE EXCEPTION USING MESSAGE = 'import_manifest_canonical_bytes_invalid';
    END;
    IF pg_catalog.jsonb_typeof(manifest_document) IS DISTINCT FROM 'object'
       OR pg_catalog.jsonb_typeof(manifest_digest_input_document) IS DISTINCT FROM 'object'
       OR manifest_digest_input_document ? 'manifest_digest'
       OR pg_catalog.sha256(p_manifest_digest_input_canonical_bytes)
          IS DISTINCT FROM p_manifest_digest
       OR manifest_document
          IS DISTINCT FROM manifest_digest_input_document || pg_catalog.jsonb_build_object(
              'manifest_digest', 'sha256:' || pg_catalog.encode(p_manifest_digest, 'hex')
          ) THEN
        RAISE EXCEPTION USING MESSAGE = 'import_manifest_digest_input_mismatch';
    END IF;
    SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8'))
      INTO manifest_keys
      FROM pg_catalog.jsonb_object_keys(manifest_document) AS manifest_key(key);
    SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8'))
      INTO digest_input_keys
      FROM pg_catalog.jsonb_object_keys(manifest_digest_input_document) AS manifest_key(key);
    IF manifest_keys IS DISTINCT FROM ARRAY[
        'acl_policies', 'lineage_declarations', 'manifest_digest', 'objects',
        'package_ref', 'produced_at', 'producer_identity_source', 'producer_ref', 'rights_bases',
        'rights_declarations', 'schema_version', 'space_ref'
    ]::text[]
       OR digest_input_keys IS DISTINCT FROM ARRAY[
           'acl_policies', 'lineage_declarations', 'objects', 'package_ref',
           'produced_at', 'producer_identity_source', 'producer_ref', 'rights_bases', 'rights_declarations',
           'schema_version', 'space_ref'
       ]::text[] THEN
        RAISE EXCEPTION USING MESSAGE = 'import_manifest_fields_invalid';
    END IF;
    IF pg_catalog.jsonb_typeof(manifest_document -> 'objects') IS DISTINCT FROM 'array'
       OR pg_catalog.jsonb_typeof(manifest_document -> 'rights_bases') IS DISTINCT FROM 'array'
       OR pg_catalog.jsonb_typeof(manifest_document -> 'rights_declarations') IS DISTINCT FROM 'array'
       OR pg_catalog.jsonb_typeof(manifest_document -> 'lineage_declarations') IS DISTINCT FROM 'array'
       OR pg_catalog.jsonb_typeof(manifest_document -> 'acl_policies') IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION USING MESSAGE = 'import_manifest_collection_type_invalid';
    END IF;
    BEGIN
        IF (manifest_document ->> 'schema_version')::integer IS DISTINCT FROM 1
           OR (manifest_document ->> 'space_ref')::uuid IS DISTINCT FROM p_space_ref
           OR (manifest_document ->> 'package_ref')::uuid IS DISTINCT FROM p_import_package_ref
           OR manifest_document ->> 'manifest_digest'
              IS DISTINCT FROM 'sha256:' || pg_catalog.encode(p_manifest_digest, 'hex') THEN
            RAISE EXCEPTION USING MESSAGE = 'import_manifest_envelope_mismatch';
        END IF;
        derived_producer_ref := manifest_document ->> 'producer_ref';
        derived_producer_identity_source := manifest_document ->> 'producer_identity_source';
        derived_object_count := pg_catalog.jsonb_array_length(manifest_document -> 'objects');
        SELECT pg_catalog.sum((object_row.value ->> 'size_bytes')::bigint)
          INTO derived_total_size_bytes
          FROM pg_catalog.jsonb_array_elements(manifest_document -> 'objects') AS object_row(value);
    EXCEPTION
        WHEN invalid_text_representation OR numeric_value_out_of_range THEN
            RAISE EXCEPTION USING MESSAGE = 'import_manifest_scalar_type_invalid';
    END;
    IF derived_producer_ref IS NULL OR derived_producer_ref = ''
       OR COALESCE(derived_producer_identity_source NOT IN ('workbench'), true)
       OR derived_object_count NOT BETWEEN 1 AND 1000
       OR derived_total_size_bytes NOT BETWEEN 1 AND 8589934592 THEN
        RAISE EXCEPTION USING MESSAGE = 'import_manifest_capacity_invalid';
    END IF;
    IF EXISTS (
        SELECT 1
          FROM pg_catalog.jsonb_array_elements(manifest_document -> 'objects') AS object_row(value)
         WHERE pg_catalog.jsonb_typeof(object_row.value) IS DISTINCT FROM 'object'
            OR (
                SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8'))
                  FROM pg_catalog.jsonb_object_keys(object_row.value) AS object_key(key)
            ) IS DISTINCT FROM ARRAY[
                'acl_policy_digest', 'acl_policy_ref', 'acl_policy_version',
                'business_effective_at', 'business_timezone', 'citation_as_of_visibility',
                'citation_source_label', 'citation_version_label', 'classification_ref',
                'media_type', 'original_filename', 'relative_path', 'rights_basis_ref', 'sha256', 'size_bytes',
                'source_lineage_ref', 'source_object_ref', 'source_ref', 'source_version_ref'
            ]::text[]
            OR (object_row.value->'original_filename'<>'null'::jsonb AND (
                pg_catalog.jsonb_typeof(object_row.value->'original_filename') IS DISTINCT FROM 'string'
                OR pg_catalog.length(object_row.value->>'original_filename') NOT BETWEEN 1 AND 255
                OR object_row.value->>'original_filename' !~ '[^[:space:]]'
                OR object_row.value->>'original_filename' ~ '[[:cntrl:]/]'
                OR pg_catalog.strpos(object_row.value->>'original_filename',pg_catalog.chr(92))>0))
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'import_manifest_object_fields_invalid';
    END IF;
    IF EXISTS (
        WITH ordered_objects AS (
            SELECT object_row.ordinality,
                   pg_catalog.convert_to(object_row.value ->> 'relative_path', 'UTF8') AS path_bytes,
                   pg_catalog.lag(
                       pg_catalog.convert_to(object_row.value ->> 'relative_path', 'UTF8')
                   ) OVER (ORDER BY object_row.ordinality) AS previous_path_bytes
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'objects')
                   WITH ORDINALITY AS object_row(value, ordinality)
        )
        SELECT 1
          FROM ordered_objects
         WHERE previous_path_bytes IS NOT NULL AND path_bytes <= previous_path_bytes
    ) OR (
        SELECT pg_catalog.count(DISTINCT object_row.value ->> 'source_object_ref')
          FROM pg_catalog.jsonb_array_elements(manifest_document -> 'objects') AS object_row(value)
    ) IS DISTINCT FROM derived_object_count::bigint THEN
        RAISE EXCEPTION USING MESSAGE = 'import_manifest_object_identity_invalid';
    END IF;

    -- 把本事务回收的每一份原操作都交控制面终结。过期的原包必须由新操作重试。
    FOR expired_package IN SELECT * FROM kb_catalog.expire_import_claim_v1() LOOP
        RETURN NEXT expired_package;
        IF (expired_package.space_ref, expired_package.import_package_ref)
           = (p_space_ref, p_import_package_ref) THEN
            requested_claim_expired := true;
        END IF;
    END LOOP;
    IF requested_claim_expired THEN RETURN; END IF;

    SELECT package.* INTO active_package
      FROM kb_catalog.import_package AS package
     WHERE package.space_ref=p_space_ref AND package.import_package_ref=p_import_package_ref
       AND package.state='processing'
     FOR UPDATE;
    IF FOUND THEN
        IF active_package.manifest_canonical_bytes = p_manifest_canonical_bytes
           AND active_package.manifest_digest = p_manifest_digest
           AND active_package.producer_ref = derived_producer_ref
           AND active_package.producer_identity_source = derived_producer_identity_source
           AND active_package.object_count = derived_object_count
           AND active_package.total_size_bytes = derived_total_size_bytes
           AND active_package.processing_claim_ref = p_processing_claim_ref
           AND active_package.processing_operation_ref = p_processing_operation_ref THEN
            RETURN NEXT active_package;
        END IF;
        RETURN;
    END IF;
    IF kb_catalog.available_import_slots_v1() = 0 THEN RETURN; END IF;

    SELECT package.* INTO active_package FROM kb_catalog.import_package AS package
     WHERE package.space_ref=p_space_ref AND package.import_package_ref=p_import_package_ref FOR UPDATE;
    IF FOUND AND active_package.state='failed_retryable' THEN
        IF active_package.manifest_canonical_bytes IS DISTINCT FROM p_manifest_canonical_bytes
           OR active_package.manifest_digest IS DISTINCT FROM p_manifest_digest
           OR active_package.producer_ref IS DISTINCT FROM derived_producer_ref
           OR active_package.producer_identity_source IS DISTINCT FROM derived_producer_identity_source
           OR active_package.object_count IS DISTINCT FROM derived_object_count
           OR active_package.total_size_bytes IS DISTINCT FROM derived_total_size_bytes
           OR active_package.processing_stage IS NOT NULL OR active_package.processing_claim_ref IS NOT NULL
           OR active_package.processing_claim_expires_at IS NOT NULL
           OR active_package.processing_last_heartbeat_at IS NOT NULL OR active_package.processing_operation_ref IS NOT NULL
           OR active_package.terminal_operation_ref IS NULL OR active_package.finished_at IS NULL
           OR pg_catalog.cardinality(active_package.terminal_failure_codes)<1
           OR active_package.terminal_operation_ref=p_processing_operation_ref THEN
            RAISE EXCEPTION USING MESSAGE='import_retry_original_package_identity_mismatch';
        END IF;
        -- 旧失败快照先交控制 owner 验证；任一后续错误会回滚本次重新领取。
        RETURN NEXT active_package;
        RETURN QUERY UPDATE kb_catalog.import_package AS package
           SET state='processing',processing_stage='identity_check',
               processing_revision=package.processing_revision+1,
               processing_claim_ref=p_processing_claim_ref,processing_claim_expires_at=p_processing_claim_expires_at,
               processing_last_heartbeat_at=pg_catalog.clock_timestamp(),processing_operation_ref=p_processing_operation_ref,
               terminal_failure_codes=NULL,finished_at=NULL,terminal_operation_ref=NULL
         WHERE package.space_ref=p_space_ref AND package.import_package_ref=p_import_package_ref
           AND package.state='failed_retryable' AND package.processing_revision=active_package.processing_revision
           AND package.terminal_operation_ref=active_package.terminal_operation_ref
           AND package.manifest_canonical_bytes=p_manifest_canonical_bytes AND package.manifest_digest=p_manifest_digest
        RETURNING package.*;
        IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='import_retry_revision_conflict'; END IF;
        RETURN;
    END IF;

    IF EXISTS (
        SELECT 1
          FROM kb_catalog.import_package AS existing_package
         WHERE existing_package.space_ref = p_space_ref
           AND (
               existing_package.import_package_ref = p_import_package_ref
               OR existing_package.manifest_digest = p_manifest_digest
           )
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_identity_reuse_forbidden';
    END IF;

    RETURN QUERY
    INSERT INTO kb_catalog.import_package (
        space_ref, import_package_ref, manifest_canonical_bytes, manifest_digest,
        producer_identity_source, producer_ref,
        object_count, total_size_bytes, state, processing_stage, processing_revision,
        processing_claim_ref, processing_claim_expires_at, processing_last_heartbeat_at,
        processing_operation_ref
    ) VALUES (
        p_space_ref, p_import_package_ref, p_manifest_canonical_bytes, p_manifest_digest,
        derived_producer_identity_source, derived_producer_ref, derived_object_count, derived_total_size_bytes,
        'processing', 'identity_check', 1,
        p_processing_claim_ref, p_processing_claim_expires_at, pg_catalog.clock_timestamp(),
        p_processing_operation_ref
    )
    RETURNING *;
END;
$$;


ALTER FUNCTION kb_catalog.begin_import_package_processing(p_space_ref uuid, p_import_package_ref uuid, p_manifest_canonical_bytes bytea, p_manifest_digest_input_canonical_bytes bytea, p_manifest_digest bytea, p_processing_claim_ref uuid, p_processing_claim_expires_at timestamp with time zone, p_processing_operation_ref uuid) OWNER TO kb_catalog_owner;

--
-- Name: canonical_json_v1(jsonb); Type: FUNCTION; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE FUNCTION kb_catalog.canonical_json_v1(document jsonb) RETURNS bytea
    LANGUAGE plpgsql IMMUTABLE STRICT SECURITY DEFINER
    SET search_path TO ''
    AS $_$
DECLARE
    encoded text;
BEGIN
    CASE pg_catalog.jsonb_typeof(document)
    WHEN 'object' THEN
        SELECT '{' || COALESCE(pg_catalog.string_agg(
            pg_catalog.to_jsonb(item.key)::text || ':' || pg_catalog.convert_from(
                kb_catalog.canonical_json_v1(item.value), 'UTF8'
            ), ',' ORDER BY pg_catalog.convert_to(item.key, 'UTF8')), '') || '}' INTO encoded
          FROM pg_catalog.jsonb_each(document) AS item(key,value);
    WHEN 'array' THEN
        SELECT '[' || COALESCE(pg_catalog.string_agg(pg_catalog.convert_from(
            kb_catalog.canonical_json_v1(item.value), 'UTF8'
        ), ',' ORDER BY item.ordinality), '') || ']' INTO encoded
          FROM pg_catalog.jsonb_array_elements(document) WITH ORDINALITY AS item(value,ordinality);
    WHEN 'number' THEN
        encoded := document::text;
        IF encoded !~ '^-?(0|[1-9][0-9]*)$' OR encoded::numeric NOT BETWEEN -9007199254740991 AND 9007199254740991 THEN
            RAISE EXCEPTION USING MESSAGE = 'canonical_json_number_invalid';
        END IF;
    WHEN 'string', 'boolean', 'null' THEN
        -- PostgreSQL JSON 字符串转义保留 UTF-8；本层不把 JSON 文本二次按 SQL 字符串转义。
        encoded := document::text;
    ELSE RAISE EXCEPTION USING MESSAGE = 'canonical_json_type_invalid';
    END CASE;
    RETURN pg_catalog.convert_to(encoded, 'UTF8');
END;
$_$;


ALTER FUNCTION kb_catalog.canonical_json_v1(document jsonb) OWNER TO kb_catalog_owner;

-- 声明校验只检查结构及期限先后关系；覆盖范围由操作者在采用规则确认版本时核对。
CREATE FUNCTION kb_catalog.require_source_use_terms_v1(p_terms jsonb) RETURNS void
LANGUAGE plpgsql IMMUTABLE SECURITY DEFINER SET search_path TO '' AS $$
BEGIN
    IF pg_catalog.jsonb_typeof(p_terms) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION USING MESSAGE='rights_terms_fields_invalid';
    END IF;
    IF ARRAY(SELECT key FROM pg_catalog.jsonb_object_keys(p_terms) AS item(key) ORDER BY key COLLATE "C")
       IS DISTINCT FROM ARRAY['basis_kind','coverage','evidence_text','expires_at','rights_holder','title','valid_from']::text[]
       OR EXISTS(SELECT 1 FROM pg_catalog.jsonb_each(p_terms) AS item(key,value)
           WHERE CASE WHEN key IN ('rights_holder','expires_at') AND value='null'::jsonb THEN false
                 ELSE pg_catalog.jsonb_typeof(value) IS DISTINCT FROM 'string'
                   OR pg_catalog.length(pg_catalog.btrim(value #>> '{}'))=0
                   OR pg_catalog.length(value #>> '{}')>CASE key WHEN 'title' THEN 80 WHEN 'coverage' THEN 512
                       WHEN 'evidence_text' THEN 2048 WHEN 'rights_holder' THEN 256 ELSE 64 END
                   OR pg_catalog.replace(value #>> '{}',E'\n','') ~ '[[:cntrl:]]' END)
       OR (p_terms->>'basis_kind' IN ('license','contract','owner_permission','publication_terms')) IS NOT TRUE
       OR (p_terms->>'valid_from' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z$') IS NOT TRUE
       OR (p_terms->'expires_at'<>'null'::jsonb AND
           (p_terms->>'expires_at' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z$') IS NOT TRUE) THEN
        RAISE EXCEPTION USING MESSAGE='rights_terms_fields_invalid';
    END IF;
    IF (p_terms->>'valid_from')::timestamptz >= (p_terms->>'expires_at')::timestamptz THEN
        RAISE EXCEPTION USING MESSAGE='rights_window_invalid';
    END IF;
END;
$$;
ALTER FUNCTION kb_catalog.require_source_use_terms_v1(jsonb) OWNER TO kb_catalog_owner;
REVOKE ALL ON FUNCTION kb_catalog.require_source_use_terms_v1(jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.require_source_use_terms_v1(jsonb) TO kb_control_owner;

-- 控制事务已核验当前管理职责并锁定空间及规则；确认人不替换资料所有者或 ACL。
CREATE FUNCTION kb_catalog.confirm_source_rights_v1(p_space_ref uuid, p_operation_ref uuid,
    p_operator_identity_source text, p_operator_ref text,
    p_confirmations jsonb, p_rule jsonb, p_rule_revision bigint, p_confirmed_at timestamptz,
    p_use_context text) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' SET "TimeZone" TO 'UTC' AS $$
DECLARE
    item jsonb;
    terms jsonb;
    version_row kb_catalog.source_version%ROWTYPE;
    confirmation jsonb;
    basis_ref uuid;
    declaration_ref uuid;
    responsible_ref text:=CASE WHEN p_operator_identity_source='space_rule' THEN p_rule->>'responsible_organization' ELSE p_operator_ref END;
    source_refs jsonb := '[]'::jsonb;
    version_refs jsonb := '[]'::jsonb;
BEGIN
    IF p_use_context IS NULL OR p_use_context !~ '^[a-z][a-z0-9_]{0,63}$' THEN
        RAISE EXCEPTION USING MESSAGE='source_rights_use_context_invalid';
    END IF;
    FOR item IN SELECT value FROM pg_catalog.jsonb_array_elements(p_confirmations) LOOP
        SELECT version.* INTO version_row FROM kb_catalog.source_version AS version
          JOIN kb_catalog.source AS source ON source.space_ref=version.space_ref AND source.source_ref=version.source_ref
          JOIN kb_catalog.import_package AS package ON package.space_ref=version.space_ref
             AND package.import_package_ref=version.import_package_ref
         WHERE version.space_ref=p_space_ref AND version.source_version_ref=(item->>'source_version_ref')::uuid
           AND version.rights_basis_ref IS NULL AND source.access_state='readable'
           AND package.state='accepted'
         FOR UPDATE OF version;
        IF NOT FOUND THEN RAISE EXCEPTION USING MESSAGE='source_rights_confirmation_conflict'; END IF;
        terms := NULLIF(item->'exception_terms','null'::jsonb);
        IF terms IS NULL THEN
            -- 记录实际确认来源，空间规则的内容责任主体为所属组织。
            IF p_rule IS NULL THEN
                RAISE EXCEPTION USING MESSAGE='usage_rule_confirmation_required';
            END IF;
            terms := p_rule->'terms';
        END IF;
        PERFORM kb_catalog.require_source_use_terms_v1(terms);
        IF (terms->>'valid_from')::timestamptz>p_confirmed_at
           OR (terms->>'expires_at')::timestamptz<=p_confirmed_at THEN
            RAISE EXCEPTION USING MESSAGE='source_rights_window_unavailable';
        END IF;
        confirmation := pg_catalog.jsonb_build_object(
            'schema_version',1,'operation_ref',p_operation_ref,
            'operator_identity_source',p_operator_identity_source,'operator_ref',p_operator_ref,
            'space_ref',p_space_ref,'source_ref',version_row.source_ref,
            'source_version_ref',version_row.source_version_ref,'confirmed_at',p_confirmed_at,
            'rule_revision',CASE WHEN item->'exception_terms'='null'::jsonb THEN p_rule_revision::text ELSE NULL END,
            'rule_operation_ref',CASE WHEN item->'exception_terms'='null'::jsonb THEN p_rule->>'operation_ref' ELSE NULL END,
            'terms',terms);
        IF p_operator_identity_source='space_rule' THEN
            IF responsible_ref IS NULL THEN RAISE EXCEPTION USING MESSAGE='management_access_denied'; END IF;
            confirmation:=confirmation||jsonb_build_object('upload_operation_ref',(SELECT package.terminal_operation_ref
                FROM kb_catalog.import_package package WHERE package.space_ref=p_space_ref
                 AND package.import_package_ref=version_row.import_package_ref));
        END IF;
        basis_ref:=pg_catalog.uuidv7(); declaration_ref:=pg_catalog.uuidv7();
        UPDATE kb_catalog.source_version AS version SET
            rights_basis_ref=basis_ref, rights_declaration_ref=declaration_ref,
            rights_expires_at=(terms->>'expires_at')::timestamptz,
            rights_confirmation_operation_ref=p_operation_ref, rights_confirmation_record=confirmation,
            rights_basis_record=pg_catalog.jsonb_build_object(
                'schema_version','kb.source-rights-basis/1','basis_ref',basis_ref,
                'basis_kind',terms->>'basis_kind','evidence_digest','sha256:' || pg_catalog.encode(
                    pg_catalog.sha256(kb_catalog.canonical_json_v1(confirmation)),'hex'),
                'evidence_location','kb-operation:' || p_operation_ref::text || '/' || version_row.source_version_ref::text,
                'provider_ref',responsible_ref,'permitted_use',pg_catalog.jsonb_build_array(p_use_context),
                'redistribution_mode','none','valid_from',terms->>'valid_from','valid_until',terms->>'expires_at'),
            rights_declaration_record=pg_catalog.jsonb_build_object(
                'schema_version','kb.source-rights-declaration/1','declaration_ref',declaration_ref,
                'space_ref',p_space_ref,'source_ref',version_row.source_ref,
                'source_version_ref',version_row.source_version_ref,'basis_ref',basis_ref,
                'content_owner_ref',responsible_ref,'permitted_use',p_use_context,
                'rights_expires_at',terms->>'expires_at')
         WHERE version.space_ref=p_space_ref AND version.source_version_ref=version_row.source_version_ref;
        source_refs:=source_refs || pg_catalog.to_jsonb(version_row.source_ref::text);
        version_refs:=version_refs || pg_catalog.to_jsonb(version_row.source_version_ref::text);
    END LOOP;
    RETURN pg_catalog.jsonb_build_object('source_refs',source_refs,'source_version_refs',version_refs,
        'operator_identity_source',p_operator_identity_source,
        'operator_ref',p_operator_ref,'rule_revision',p_rule_revision::text);
END;
$$;
ALTER FUNCTION kb_catalog.confirm_source_rights_v1(uuid,uuid,text,text,jsonb,jsonb,bigint,timestamptz,text) OWNER TO kb_catalog_owner;
REVOKE ALL ON FUNCTION kb_catalog.confirm_source_rights_v1(uuid,uuid,text,text,jsonb,jsonb,bigint,timestamptz,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.confirm_source_rights_v1(uuid,uuid,text,text,jsonb,jsonb,bigint,timestamptz,text) TO kb_control_owner;

--
