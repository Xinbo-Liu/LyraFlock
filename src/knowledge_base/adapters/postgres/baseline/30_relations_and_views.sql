-- Name: canonical_document; Type: TABLE; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE TABLE kb_catalog.canonical_document (
    space_ref uuid NOT NULL,
    canonical_document_ref uuid NOT NULL,
    source_version_ref uuid NOT NULL,
    document_parse_result_ref uuid NOT NULL,
    content_object_ref text NOT NULL,
    canonical_digest bytea NOT NULL,
    structural_inventory_digest bytea NOT NULL,
    size_bytes bigint NOT NULL,
    created_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT canonical_document_canonical_digest_check CHECK ((octet_length(canonical_digest) = 32)),
    CONSTRAINT canonical_document_canonical_document_ref_check CHECK ((((get_byte(uuid_send(canonical_document_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(canonical_document_ref), 8) >> 6) = 2))),
    CONSTRAINT canonical_document_size_bytes_check CHECK ((size_bytes > 0)),
    CONSTRAINT canonical_document_structural_inventory_digest_check CHECK ((octet_length(structural_inventory_digest) = 32))
);

ALTER TABLE ONLY kb_catalog.canonical_document FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_catalog.canonical_document OWNER TO kb_catalog_owner;

--
-- Name: document_parse_result; Type: TABLE; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE TABLE kb_catalog.document_parse_result (
    space_ref uuid NOT NULL,
    document_parse_result_ref uuid NOT NULL,
    source_object_ref uuid NOT NULL,
    parser_identity_digest bytea NOT NULL,
    input_inventory_digest bytea NOT NULL,
    output_inventory_digest bytea,
    structure_counts jsonb NOT NULL,
    locator_rebuild_failure_count integer NOT NULL,
    resource_usage jsonb NOT NULL,
    termination_code text NOT NULL,
    state text NOT NULL,
    created_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    parser_identity jsonb,
    CONSTRAINT document_parse_result_document_parse_result_ref_check CHECK ((((get_byte(uuid_send(document_parse_result_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(document_parse_result_ref), 8) >> 6) = 2))),
    CONSTRAINT document_parse_result_input_inventory_digest_check CHECK ((octet_length(input_inventory_digest) = 32)),
    CONSTRAINT document_parse_result_locator_rebuild_failure_count_check CHECK ((locator_rebuild_failure_count >= 0)),
    CONSTRAINT document_parse_result_output_inventory_digest_check CHECK (((output_inventory_digest IS NULL) OR (octet_length(output_inventory_digest) = 32))),
    CONSTRAINT document_parse_result_parser_identity_digest_check CHECK ((octet_length(parser_identity_digest) = 32)),
    CONSTRAINT document_parse_result_parser_identity_record_check CHECK (parser_identity IS NULL OR (jsonb_typeof(parser_identity)='object' AND sha256(convert_to(parser_identity::text,'UTF8'))=parser_identity_digest)),
    CONSTRAINT document_parse_result_state_check CHECK ((state = ANY (ARRAY['complete'::text, 'complete_with_known_limitations'::text, 'incomplete'::text, 'unverifiable'::text])))
);

ALTER TABLE ONLY kb_catalog.document_parse_result FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_catalog.document_parse_result OWNER TO kb_catalog_owner;

--
-- Name: evidence_unit; Type: TABLE; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE TABLE kb_catalog.evidence_unit (
    space_ref uuid NOT NULL,
    evidence_unit_ref uuid NOT NULL,
    material_ref uuid NOT NULL,
    parent_unit_ref uuid,
    attempt_ref uuid NOT NULL,
    unit_kind text NOT NULL,
    stable_locator_ref text NOT NULL,
    unit_ordinal bigint NOT NULL,
    parent_stable_locator_ref text NOT NULL,
    start_token bigint NOT NULL,
    end_token_exclusive bigint NOT NULL,
    start_byte bigint NOT NULL,
    end_byte_exclusive bigint NOT NULL,
    required_relations_digest bytea NOT NULL,
    knowledge_version_ref uuid NOT NULL,
    unit_identity_digest bytea NOT NULL,
    content_object_ref text NOT NULL,
    content_digest bytea NOT NULL,
    token_count integer NOT NULL,
    created_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    point_write_digest bytea NOT NULL,
    retrieval_input_digest bytea NOT NULL,
    CONSTRAINT evidence_unit_content_byte_range_valid CHECK (((start_byte >= 0) AND (end_byte_exclusive > start_byte))),
    CONSTRAINT evidence_unit_content_digest_check CHECK ((octet_length(content_digest) = 32)),
    CONSTRAINT evidence_unit_content_object_identity CHECK ((content_object_ref = ('sha256:'::text || encode(content_digest, 'hex'::text)))),
    CONSTRAINT evidence_unit_evidence_unit_ref_check CHECK ((((get_byte(uuid_send(evidence_unit_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(evidence_unit_ref), 8) >> 6) = 2))),
    CONSTRAINT evidence_unit_ordinal_nonnegative CHECK ((unit_ordinal >= 0)),
    CONSTRAINT evidence_unit_parent_stable_locator_nonempty CHECK (((parent_stable_locator_ref <> ''::text) AND (parent_stable_locator_ref !~ '[[:cntrl:]]'::text))),
    CONSTRAINT evidence_unit_point_write_digest_length CHECK ((octet_length(point_write_digest) = 32)),
    CONSTRAINT evidence_unit_required_relations_digest_length CHECK ((octet_length(required_relations_digest) = 32)),
    CONSTRAINT evidence_unit_retrieval_input_digest_length CHECK ((octet_length(retrieval_input_digest) = 32)),
    CONSTRAINT evidence_unit_token_count_check CHECK ((token_count > 0)),
    CONSTRAINT evidence_unit_token_range_valid CHECK (((start_token >= 0) AND (end_token_exclusive > start_token) AND ((token_count)::bigint = (end_token_exclusive - start_token)))),
    CONSTRAINT evidence_unit_unit_identity_digest_check CHECK ((octet_length(unit_identity_digest) = 32))
);

ALTER TABLE ONLY kb_catalog.evidence_unit FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_catalog.evidence_unit OWNER TO kb_catalog_owner;

--
-- Name: freshness_snapshot; Type: TABLE; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE TABLE kb_catalog.freshness_snapshot (
    space_ref uuid NOT NULL,
    freshness_snapshot_ref uuid NOT NULL,
    access_revision bigint NOT NULL,
    knowledge_version_ref uuid NOT NULL,
    source_version_universe_digest bytea NOT NULL,
    source_items jsonb NOT NULL,
    supersession_digest bytea NOT NULL,
    freshness_policy_digest bytea NOT NULL,
    evaluated_at timestamp(6) with time zone NOT NULL,
    valid_through timestamp(6) with time zone,
    snapshot_digest bytea NOT NULL,
    CONSTRAINT freshness_snapshot_access_revision_check CHECK ((access_revision > 0)),
    CONSTRAINT freshness_snapshot_check CHECK ((valid_through > evaluated_at)),
    CONSTRAINT freshness_snapshot_freshness_policy_digest_check CHECK ((octet_length(freshness_policy_digest) = 32)),
    CONSTRAINT freshness_snapshot_freshness_snapshot_ref_check CHECK ((((get_byte(uuid_send(freshness_snapshot_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(freshness_snapshot_ref), 8) >> 6) = 2))),
    CONSTRAINT freshness_snapshot_snapshot_digest_check CHECK ((octet_length(snapshot_digest) = 32)),
    CONSTRAINT freshness_snapshot_source_version_universe_digest_check CHECK ((octet_length(source_version_universe_digest) = 32)),
    CONSTRAINT freshness_snapshot_supersession_digest_check CHECK ((octet_length(supersession_digest) = 32))
);

ALTER TABLE ONLY kb_catalog.freshness_snapshot FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_catalog.freshness_snapshot OWNER TO kb_catalog_owner;

--
-- Name: identifier_alias; Type: TABLE; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE TABLE kb_catalog.identifier_alias (
    space_ref uuid NOT NULL,
    alias_ref uuid NOT NULL,
    source_version_ref uuid NOT NULL,
    material_ref uuid NOT NULL,
    identifier_type text NOT NULL,
    normalized_value text NOT NULL,
    extraction_rule_ref text NOT NULL,
    created_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT identifier_alias_alias_ref_check CHECK ((((get_byte(uuid_send(alias_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(alias_ref), 8) >> 6) = 2))),
    CONSTRAINT identifier_alias_normalized_value_check CHECK (((normalized_value <> ''::text) AND (normalized_value !~ '[[:cntrl:]]'::text)))
);

ALTER TABLE ONLY kb_catalog.identifier_alias FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_catalog.identifier_alias OWNER TO kb_catalog_owner;

--
-- Name: malware_scan_result; Type: TABLE; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE TABLE kb_catalog.malware_scan_result (
    space_ref uuid NOT NULL,
    malware_scan_result_ref uuid NOT NULL,
    source_object_ref uuid NOT NULL,
    scan_stage text NOT NULL,
    scanner_identity_digest bytea NOT NULL,
    input_digest bytea NOT NULL,
    state text NOT NULL,
    result_code text,
    scanned_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT malware_scan_result_check CHECK (((state = 'clean'::text) = (result_code IS NULL))),
    CONSTRAINT malware_scan_result_input_digest_check CHECK ((octet_length(input_digest) = 32)),
    CONSTRAINT malware_scan_result_malware_scan_result_ref_check CHECK ((((get_byte(uuid_send(malware_scan_result_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(malware_scan_result_ref), 8) >> 6) = 2))),
    CONSTRAINT malware_scan_result_scan_stage_check CHECK ((scan_stage = ANY (ARRAY['raw'::text, 'canonical'::text]))),
    CONSTRAINT malware_scan_result_scanner_identity_digest_check CHECK ((octet_length(scanner_identity_digest) = 32)),
    CONSTRAINT malware_scan_result_state_check CHECK ((state = ANY (ARRAY['clean'::text, 'detected'::text, 'error'::text, 'timeout'::text, 'unknown'::text])))
);

ALTER TABLE ONLY kb_catalog.malware_scan_result FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_catalog.malware_scan_result OWNER TO kb_catalog_owner;

--
-- Name: material; Type: TABLE; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE TABLE kb_catalog.material (
    space_ref uuid NOT NULL,
    material_ref uuid NOT NULL,
    source_version_ref uuid NOT NULL,
    canonical_document_ref uuid NOT NULL,
    material_kind text NOT NULL,
    stable_locator_ref text NOT NULL,
    content_digest bytea NOT NULL,
    derivation_digest bytea NOT NULL,
    metadata jsonb NOT NULL,
    created_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT material_content_digest_check CHECK ((octet_length(content_digest) = 32)),
    CONSTRAINT material_derivation_digest_check CHECK ((octet_length(derivation_digest) = 32)),
    CONSTRAINT material_material_ref_check CHECK ((((get_byte(uuid_send(material_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(material_ref), 8) >> 6) = 2)))
);

ALTER TABLE ONLY kb_catalog.material FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_catalog.material OWNER TO kb_catalog_owner;

--
-- Name: retrieval_manifest; Type: TABLE; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE TABLE kb_catalog.retrieval_manifest (
    space_ref uuid NOT NULL,
    retrieval_manifest_ref uuid NOT NULL,
    attempt_ref uuid NOT NULL,
    knowledge_version_ref uuid NOT NULL,
    collection_ref text NOT NULL,
    point_count bigint NOT NULL,
    evidence_unit_count bigint NOT NULL,
    point_evidence_inventory_digest bytea NOT NULL,
    qdrant_record_inventory_digest bytea NOT NULL,
    collection_schema_digest bytea NOT NULL,
    index_finalization_record_digest bytea NOT NULL,
    manifest_digest bytea NOT NULL,
    created_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    non_retrievable_segments bytea NOT NULL,
    CONSTRAINT retrieval_manifest_check CHECK ((point_count = evidence_unit_count)),
    CONSTRAINT retrieval_manifest_collection_schema_digest_check CHECK ((octet_length(collection_schema_digest) = 32)),
    CONSTRAINT retrieval_manifest_evidence_unit_count_check CHECK ((evidence_unit_count > 0)),
    CONSTRAINT retrieval_manifest_index_finalization_record_digest_check CHECK ((octet_length(index_finalization_record_digest) = 32)),
    CONSTRAINT retrieval_manifest_manifest_digest_check CHECK ((octet_length(manifest_digest) = 32)),
    CONSTRAINT retrieval_manifest_point_count_check CHECK ((point_count > 0)),
    CONSTRAINT retrieval_manifest_point_evidence_inventory_digest_check CHECK ((octet_length(point_evidence_inventory_digest) = 32)),
    CONSTRAINT retrieval_manifest_qdrant_record_inventory_digest_check CHECK ((octet_length(qdrant_record_inventory_digest) = 32)),
    CONSTRAINT retrieval_manifest_retrieval_manifest_ref_check CHECK ((((get_byte(uuid_send(retrieval_manifest_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(retrieval_manifest_ref), 8) >> 6) = 2)))
);

ALTER TABLE ONLY kb_catalog.retrieval_manifest FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_catalog.retrieval_manifest OWNER TO kb_catalog_owner;

--
-- Name: COLUMN retrieval_manifest.non_retrievable_segments; Type: COMMENT; Schema: kb_catalog; Owner: kb_catalog_owner
--



--
-- Name: source_object; Type: TABLE; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE TABLE kb_catalog.source_object (
    space_ref uuid NOT NULL,
    source_object_ref uuid NOT NULL,
    source_version_ref uuid NOT NULL,
    relative_path text NOT NULL,
    original_filename text,
    media_type text NOT NULL,
    size_bytes bigint NOT NULL,
    object_digest bytea NOT NULL,
    content_object_ref text NOT NULL,
    -- 对象字节及清单不可变；当前目录权限与材料绑定沿同一次访问修订生效。
    directory_acl_policy_ref uuid NOT NULL,
    directory_acl_policy_version bigint NOT NULL CHECK (directory_acl_policy_version > 0),
    created_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT source_object_object_digest_check CHECK ((octet_length(object_digest) = 32)),
    CONSTRAINT source_object_original_filename_check CHECK (original_filename IS NULL OR (
        length(original_filename) BETWEEN 1 AND 255 AND original_filename ~ '[^[:space:]]'
        AND original_filename !~ '[[:cntrl:]/]' AND strpos(original_filename,chr(92))=0)),
    CONSTRAINT source_object_relative_path_check CHECK ((relative_path !~ '(^/|(^|/)\\.\\.?($|/))'::text)),
    CONSTRAINT source_object_size_bytes_check CHECK (((size_bytes >= 1) AND (size_bytes <= 104857600))),
    CONSTRAINT source_object_source_object_ref_check CHECK ((((get_byte(uuid_send(source_object_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(source_object_ref), 8) >> 6) = 2)))
);

ALTER TABLE ONLY kb_catalog.source_object FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_catalog.source_object OWNER TO kb_catalog_owner;

--
-- Name: source_version; Type: TABLE; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE TABLE kb_catalog.source_version (
    space_ref uuid NOT NULL,
    source_version_ref uuid NOT NULL,
    source_ref uuid NOT NULL,
    import_package_ref uuid NOT NULL,
    version_label text NOT NULL,
    rights_basis_ref uuid,
    rights_declaration_ref uuid,
    source_lineage_ref uuid NOT NULL,
    rights_expires_at timestamp(6) with time zone,
    rights_basis_record jsonb,
    rights_declaration_record jsonb,
    rights_confirmation_operation_ref uuid,
    rights_confirmation_record jsonb,
    business_as_of timestamp(6) with time zone,
    source_version_digest bytea NOT NULL,
    created_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    -- 未确认使用条件的版本保留分析结果；完整权利记录一次性补齐，查询不回写导入包。
    CONSTRAINT source_version_rights_confirmation_check CHECK ((
        (rights_confirmation_operation_ref IS NULL AND rights_confirmation_record IS NULL)
        OR (rights_confirmation_operation_ref IS NOT NULL AND rights_confirmation_record IS NOT NULL
            AND rights_basis_ref IS NOT NULL AND jsonb_typeof(rights_confirmation_record)='object'
            AND (rights_confirmation_record->>'operation_ref')::uuid=rights_confirmation_operation_ref
            AND (rights_confirmation_record->>'space_ref')::uuid=space_ref
            AND (rights_confirmation_record->>'source_ref')::uuid=source_ref
            AND (rights_confirmation_record->>'source_version_ref')::uuid=source_version_ref)
    ) IS TRUE),
    CONSTRAINT source_version_rights_basis_ref_check CHECK ((((get_byte(uuid_send(rights_basis_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(rights_basis_ref), 8) >> 6) = 2))),
    CONSTRAINT source_version_rights_declaration_ref_check CHECK ((((get_byte(uuid_send(rights_declaration_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(rights_declaration_ref), 8) >> 6) = 2))),
    CONSTRAINT source_version_source_lineage_ref_check CHECK ((((get_byte(uuid_send(source_lineage_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(source_lineage_ref), 8) >> 6) = 2))),
    CONSTRAINT source_version_source_version_digest_check CHECK ((octet_length(source_version_digest) = 32)),
    CONSTRAINT source_version_source_version_ref_check CHECK ((((get_byte(uuid_send(source_version_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(source_version_ref), 8) >> 6) = 2)))
);

ALTER TABLE ONLY kb_catalog.source_version FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_catalog.source_version OWNER TO kb_catalog_owner;

-- 未确认版本与明确长期授权均可能没有到期值，确认记录及权利依据决定其不同含义。
ALTER TABLE kb_catalog.source_version ADD CONSTRAINT source_version_rights_complete CHECK ((
    (rights_basis_ref IS NULL AND rights_declaration_ref IS NULL AND rights_expires_at IS NULL
     AND rights_basis_record IS NULL AND rights_declaration_record IS NULL)
    OR (rights_basis_ref IS NOT NULL AND rights_declaration_ref IS NOT NULL
        AND rights_basis_record IS NOT NULL AND rights_declaration_record IS NOT NULL
        AND jsonb_typeof(rights_basis_record) = 'object' AND jsonb_typeof(rights_declaration_record) = 'object'
        AND (rights_basis_record->>'basis_ref')::uuid = rights_basis_ref
        AND (rights_declaration_record->>'basis_ref')::uuid = rights_basis_ref
        AND (rights_declaration_record->>'declaration_ref')::uuid = rights_declaration_ref
        AND (rights_declaration_record->>'space_ref')::uuid = space_ref
        AND (rights_declaration_record->>'source_ref')::uuid = source_ref
        AND (rights_declaration_record->>'source_version_ref')::uuid = source_version_ref
        AND isfinite((rights_basis_record->>'valid_from')::timestamptz)
        AND ((rights_expires_at IS NOT NULL
              AND (rights_declaration_record->>'rights_expires_at')::timestamptz = rights_expires_at
              AND isfinite(rights_expires_at)
              AND (rights_basis_record->>'valid_from')::timestamptz < rights_expires_at
              AND (rights_basis_record->>'valid_until' IS NULL
                   OR rights_expires_at <= (rights_basis_record->>'valid_until')::timestamptz))
             OR (rights_expires_at IS NULL AND rights_confirmation_operation_ref IS NOT NULL
                 AND rights_confirmation_record #> '{terms,expires_at}' = 'null'::jsonb
                 AND rights_basis_record->'valid_until' = 'null'::jsonb
                 AND rights_declaration_record->'rights_expires_at' = 'null'::jsonb)))
) IS TRUE);

--
-- 每一行把发布固定的一份来源版本绑定到实际保存已封存分段的构建。
-- 再次采用文件时直接指向原包，成员关系不形成逐代追溯链。
CREATE TABLE kb_catalog.file_evidence_member (
    space_ref uuid NOT NULL,
    knowledge_version_ref uuid NOT NULL,
    attempt_ref uuid NOT NULL,
    source_version_ref uuid NOT NULL,
    origin_version_ref uuid NOT NULL,
    origin_attempt_ref uuid NOT NULL,
    file_review_digest bytea NOT NULL CHECK (octet_length(file_review_digest)=32),
    build_input_digest bytea NOT NULL CHECK (octet_length(build_input_digest)=32),
    PRIMARY KEY (space_ref, knowledge_version_ref, attempt_ref, source_version_ref),
    CHECK ((attempt_ref=origin_attempt_ref)=(knowledge_version_ref=origin_version_ref))
);
ALTER TABLE kb_catalog.file_evidence_member OWNER TO kb_catalog_owner;
CREATE INDEX file_evidence_member_origin ON kb_catalog.file_evidence_member
    (space_ref, origin_attempt_ref, source_version_ref);
ALTER TABLE kb_catalog.file_evidence_member ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_catalog.file_evidence_member FORCE ROW LEVEL SECURITY;
CREATE POLICY file_evidence_member_scope ON kb_catalog.file_evidence_member
    USING (current_user='kb_catalog_owner' OR space_ref::text=current_setting('kb_control.space_ref',true));

-- 仅保存候选集合内重新绑定的定长写入摘要。正文、分段、向量输入和父关系始终取自原包。
CREATE TABLE kb_catalog.file_point_receipt (
    space_ref uuid NOT NULL, knowledge_version_ref uuid NOT NULL, attempt_ref uuid NOT NULL,
    source_version_ref uuid NOT NULL, origin_point_ref uuid NOT NULL,
    point_write_digest bytea NOT NULL CHECK (octet_length(point_write_digest)=32),
    PRIMARY KEY (space_ref,attempt_ref,origin_point_ref)
);
ALTER TABLE kb_catalog.file_point_receipt OWNER TO kb_catalog_owner;
ALTER TABLE kb_catalog.file_point_receipt ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_catalog.file_point_receipt FORCE ROW LEVEL SECURITY;
CREATE POLICY file_point_receipt_scope ON kb_catalog.file_point_receipt
    USING (current_user='kb_catalog_owner' OR space_ref::text=current_setting('kb_control.space_ref',true));

-- 公开引用的 UUIDv7 沿用当前发布的时间戳与原有的 74 位分段摘要。
CREATE FUNCTION kb_catalog.published_file_unit_ref_v1(p_attempt uuid,p_material uuid,p_ordinal bigint,p_locator text)
RETURNS uuid LANGUAGE sql IMMUTABLE STRICT SET search_path TO '' AS $$
    SELECT (left(replace(p_attempt::text,'-',''),12)||'7'||left(h,3)||
            to_hex((b'10'||substring(('x'||substr(h,4,16))::bit(64) FROM 1 FOR 62))::bit(64)::bigint))::uuid
      FROM (SELECT encode(sha256(convert_to('knowledge_evidence_unit_ref_v1','UTF8')||uuid_send(p_attempt)||
                          uuid_send(p_material)||int8send(p_ordinal)||convert_to(p_locator,'UTF8')),'hex') AS h) digest;
$$;

CREATE FUNCTION kb_catalog.published_file_unit_digest_v1(p_version uuid,p_attempt uuid,p_parent uuid,
    p_relations bytea,p_unit kb_catalog.evidence_unit) RETURNS bytea
LANGUAGE sql IMMUTABLE SET search_path TO '' AS $$
    SELECT sha256(convert_to('knowledge_evidence_unit_identity_v3','UTF8')||uuid_send(p_version)||
        uuid_send(p_attempt)||uuid_send(p_unit.material_ref)||coalesce(uuid_send(p_parent),decode(repeat('00',16),'hex'))||
        int8send(p_unit.unit_ordinal)||sha256(convert_to(p_unit.unit_kind,'UTF8'))||
        sha256(convert_to(p_unit.stable_locator_ref,'UTF8'))||sha256(convert_to(p_unit.parent_stable_locator_ref,'UTF8'))||
        int8send(p_unit.start_token)||int8send(p_unit.end_token_exclusive)||int8send(p_unit.start_byte)||
        int8send(p_unit.end_byte_exclusive)||sha256(convert_to(p_unit.content_object_ref,'UTF8'))||p_unit.content_digest||
        p_relations||int8send(p_unit.token_count::bigint));
$$;

ALTER FUNCTION kb_catalog.published_file_unit_ref_v1(uuid,uuid,bigint,text) OWNER TO kb_catalog_owner;
ALTER FUNCTION kb_catalog.published_file_unit_digest_v1(uuid,uuid,uuid,bytea,kb_catalog.evidence_unit) OWNER TO kb_catalog_owner;

-- 发布中的点、公开引用和父引用均沿用原版本算法；文件成员的物理来源独立固定。
CREATE VIEW kb_catalog.published_file_evidence_v1 AS
    SELECT m.space_ref,
           CASE WHEN own.local THEN e.evidence_unit_ref ELSE kb_catalog.published_file_unit_ref_v1(
               m.attempt_ref,e.material_ref,e.unit_ordinal,e.stable_locator_ref) END AS evidence_unit_ref,
           e.material_ref, bound.parent_ref AS parent_unit_ref, m.attempt_ref, e.unit_kind, e.stable_locator_ref,
           e.unit_ordinal, e.parent_stable_locator_ref, e.start_token, e.end_token_exclusive,
           e.start_byte, e.end_byte_exclusive, bound.relations AS required_relations_digest, m.knowledge_version_ref,
           CASE WHEN own.local THEN e.unit_identity_digest ELSE kb_catalog.published_file_unit_digest_v1(
               m.knowledge_version_ref,m.attempt_ref,bound.parent_ref,bound.relations,e) END AS unit_identity_digest,
           e.content_object_ref,e.content_digest,e.token_count,e.created_at,
           CASE WHEN own.local THEN e.point_write_digest ELSE receipt.point_write_digest END AS point_write_digest,
           e.retrieval_input_digest,m.source_version_ref,e.evidence_unit_ref AS origin_point_ref
      FROM kb_catalog.file_evidence_member m
      JOIN kb_catalog.material mat ON (mat.space_ref,mat.source_version_ref)=(m.space_ref,m.source_version_ref)
      JOIN kb_catalog.evidence_unit e ON (e.space_ref,e.knowledge_version_ref,e.attempt_ref,e.material_ref)=
          (m.space_ref,m.origin_version_ref,m.origin_attempt_ref,mat.material_ref)
      LEFT JOIN kb_catalog.file_point_receipt receipt ON (receipt.space_ref,receipt.attempt_ref,receipt.origin_point_ref)=
          (m.space_ref,m.attempt_ref,e.evidence_unit_ref)
      LEFT JOIN kb_catalog.evidence_unit parent ON (parent.space_ref,parent.evidence_unit_ref)=(e.space_ref,e.parent_unit_ref)
      CROSS JOIN LATERAL (SELECT m.attempt_ref=m.origin_attempt_ref AS local) own
      CROSS JOIN LATERAL (SELECT CASE WHEN own.local THEN e.parent_unit_ref ELSE kb_catalog.published_file_unit_ref_v1(
                m.attempt_ref,parent.material_ref,parent.unit_ordinal,parent.stable_locator_ref) END AS parent_ref,
           CASE WHEN own.local THEN e.required_relations_digest ELSE sha256(convert_to('knowledge_evidence_required_relations_v1','UTF8')||
                m.build_input_digest||uuid_send(e.material_ref)) END AS relations) bound
     WHERE current_user='kb_catalog_owner' OR m.space_ref::text=current_setting('kb_control.space_ref',true);

ALTER VIEW kb_catalog.published_file_evidence_v1 OWNER TO kb_catalog_owner;

-- 在当前空间先按代际、材料与单元的 UUID 筛选，再生成绑定校验需要的完整原记录。
CREATE VIEW kb_catalog.query_file_evidence_v1 WITH (security_barrier='true') AS
 SELECT evidence.space_ref, evidence.knowledge_version_ref, evidence.attempt_ref,
    evidence.material_ref, evidence.evidence_unit_ref,
    'evidence_unit'::text AS record_kind,
    (evidence.evidence_unit_ref)::text AS record_ref,
    jsonb_build_object('evidence_unit_ref', evidence.evidence_unit_ref, 'source_ref', source_version.source_ref, 'material_ref', evidence.material_ref, 'parent_unit_ref', evidence.parent_unit_ref, 'attempt_ref', evidence.attempt_ref, 'unit_kind', evidence.unit_kind, 'stable_locator_ref', evidence.stable_locator_ref, 'knowledge_version_ref', evidence.knowledge_version_ref, 'unit_identity_digest_hex', encode(evidence.unit_identity_digest, 'hex'::text), 'point_write_digest_hex', encode(evidence.point_write_digest, 'hex'::text), 'unit_ordinal', evidence.unit_ordinal, 'parent_stable_locator_ref', evidence.parent_stable_locator_ref, 'token_range', jsonb_build_object('start_token', evidence.start_token, 'end_token_exclusive', evidence.end_token_exclusive), 'content_byte_range', jsonb_build_object('start_byte', evidence.start_byte, 'end_byte_exclusive', evidence.end_byte_exclusive), 'content_object_ref', evidence.content_object_ref, 'content_digest_hex', encode(evidence.content_digest, 'hex'::text), 'retrieval_input_digest_hex', encode(evidence.retrieval_input_digest, 'hex'::text), 'required_relations_digest_hex', encode(evidence.required_relations_digest, 'hex'::text), 'token_count', evidence.token_count, 'chunking_version', 'knowledge_chunking_v1', 'created_at', evidence.created_at) AS record
   FROM kb_catalog.published_file_evidence_v1 evidence
   JOIN kb_catalog.material material ON (material.space_ref,material.material_ref)=(evidence.space_ref,evidence.material_ref)
   JOIN kb_catalog.source_version source_version
     ON (source_version.space_ref,source_version.source_version_ref)=(material.space_ref,material.source_version_ref)
  WHERE (evidence.space_ref =
        (SELECT CASE
            WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
            ELSE NULL::uuid
        END));

ALTER VIEW kb_catalog.query_file_evidence_v1 OWNER TO kb_catalog_owner;

-- Name: query_evidence_metadata_v1; Type: VIEW; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE VIEW kb_catalog.query_evidence_metadata_v1 WITH (security_barrier='true') AS
 SELECT package.space_ref,
    'import_processing_result'::text AS record_kind,
    (package.import_package_ref)::text AS record_ref,
    jsonb_build_object('import_package_ref', package.import_package_ref, 'manifest_digest_hex', encode(package.manifest_digest, 'hex'::text), 'producer_identity_source', package.producer_identity_source, 'producer_ref', package.producer_ref, 'object_count', package.object_count, 'total_size_bytes', package.total_size_bytes, 'state', package.state, 'terminal_failure_codes', package.terminal_failure_codes, 'finished_at', package.finished_at, 'terminal_operation_ref', package.terminal_operation_ref) AS record
   FROM kb_catalog.import_package package
  WHERE (package.space_ref =
        (SELECT CASE
            WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
            ELSE NULL::uuid
        END))
UNION ALL
 SELECT source_row.space_ref,
    'source'::text AS record_kind,
    (source_row.source_ref)::text AS record_ref,
    jsonb_build_object('source_ref', source_row.source_ref, 'owner_identity_source', source_row.owner_identity_source, 'owner_ref', source_row.owner_ref, 'source_label', source_row.source_label, 'classification_ref', source_row.classification, 'access_state', source_row.access_state, 'recycled_at', source_row.recycled_at, 'purge_after', source_row.purge_after, 'recycle_operation_ref', source_row.recycle_operation_ref, 'current_source_version_ref', source_row.current_source_version_ref, 'created_operation_ref', source_row.created_operation_ref, 'created_at', source_row.created_at) AS record
   FROM kb_catalog.source source_row
  WHERE (source_row.space_ref =
        (SELECT CASE
            WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
            ELSE NULL::uuid
        END))
UNION ALL
 SELECT version.space_ref,
    'source_version'::text AS record_kind,
    (version.source_version_ref)::text AS record_ref,
    jsonb_build_object('source_version_ref', version.source_version_ref, 'source_ref', version.source_ref, 'current_source_version_ref', source_row.current_source_version_ref, 'access_state', source_row.access_state, 'import_package_ref', version.import_package_ref, 'producer_identity_source', package.producer_identity_source, 'producer_ref', package.producer_ref, 'rights_state', CASE WHEN version.rights_basis_ref IS NULL THEN 'pending_confirmation' ELSE 'confirmed' END, 'version_label', version.version_label, 'rights_basis_ref', version.rights_basis_ref, 'rights_declaration_ref', version.rights_declaration_ref, 'rights_confirmation_operation_ref', version.rights_confirmation_operation_ref, 'rights_effective_at', (version.rights_basis_record->>'valid_from'), 'source_lineage_ref', version.source_lineage_ref, 'rights_expires_at', version.rights_expires_at, 'business_effective_at', version.business_as_of, 'business_timezone', (manifest_object.value ->> 'business_timezone'::text), 'citation_source_label', (manifest_object.value ->> 'citation_source_label'::text), 'citation_version_label', (manifest_object.value ->> 'citation_version_label'::text), 'citation_as_of_visibility', (manifest_object.value ->> 'citation_as_of_visibility'::text), 'classification_ref', (manifest_object.value ->> 'classification_ref'::text), 'source_version_digest_hex', encode(version.source_version_digest, 'hex'::text), 'created_at', version.created_at) AS record
   FROM (((kb_catalog.source_version version
     JOIN kb_catalog.source source_row ON (((source_row.space_ref = version.space_ref) AND (source_row.source_ref = version.source_ref))))
     JOIN kb_catalog.import_package package ON (((package.space_ref = version.space_ref) AND (package.import_package_ref = version.import_package_ref))))
     JOIN LATERAL ( SELECT object_row.value
           FROM jsonb_array_elements(((convert_from(package.manifest_canonical_bytes, 'UTF8'::name))::jsonb -> 'objects'::text)) object_row(value)
          WHERE ((object_row.value ->> 'source_version_ref'::text) = (version.source_version_ref)::text)
          ORDER BY ((object_row.value ->> 'source_object_ref'::text))::uuid
         LIMIT 1) manifest_object ON (true))
  WHERE (version.space_ref =
        (SELECT CASE
            WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
            ELSE NULL::uuid
        END))
UNION ALL
 SELECT DISTINCT package.space_ref,
    'source_rights_basis'::text AS record_kind,
    (basis.value ->> 'basis_ref'::text) AS record_ref,
    jsonb_build_object('schema_version', (basis.value ->> 'schema_version'::text), 'import_package_ref', package.import_package_ref, 'basis_ref', (basis.value ->> 'basis_ref'::text), 'basis_kind', (basis.value ->> 'basis_kind'::text), 'evidence_digest', (basis.value ->> 'evidence_digest'::text), 'permitted_use', (basis.value -> 'permitted_use'::text), 'redistribution_mode', (basis.value ->> 'redistribution_mode'::text), 'rights_effective_at', (basis.value ->> 'valid_from'::text), 'valid_until', (basis.value -> 'valid_until'::text)) AS record
   FROM kb_catalog.import_package package
     JOIN kb_catalog.source_version version USING(space_ref, import_package_ref)
     CROSS JOIN LATERAL (SELECT version.rights_basis_record AS value) basis
  WHERE ((package.space_ref =
        (SELECT CASE
            WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
            ELSE NULL::uuid
        END)) AND (package.state = 'accepted'::text) AND version.rights_basis_ref IS NOT NULL)
UNION ALL
 SELECT package.space_ref,
    'source_rights_declaration'::text AS record_kind,
    (declaration.value ->> 'declaration_ref'::text) AS record_ref,
    declaration.value AS record
   FROM kb_catalog.import_package package
     JOIN kb_catalog.source_version version USING(space_ref, import_package_ref)
     CROSS JOIN LATERAL (SELECT version.rights_declaration_record AS value) declaration
  WHERE ((package.space_ref =
        (SELECT CASE
            WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
            ELSE NULL::uuid
        END)) AND (package.state = 'accepted'::text) AND version.rights_declaration_ref IS NOT NULL)
UNION ALL
 SELECT package.space_ref,
    'source_lineage'::text AS record_kind,
    (lineage.value ->> 'source_lineage_ref'::text) AS record_ref,
    lineage.value AS record
   FROM (kb_catalog.import_package package
     CROSS JOIN LATERAL jsonb_array_elements(((convert_from(package.manifest_canonical_bytes, 'UTF8'::name))::jsonb -> 'lineage_declarations'::text)) lineage(value))
  WHERE ((package.space_ref =
        (SELECT CASE
            WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
            ELSE NULL::uuid
        END)) AND (package.state = 'accepted'::text))
UNION ALL
 SELECT material.space_ref,
    'material'::text AS record_kind,
    (material.material_ref)::text AS record_ref,
    jsonb_build_object('material_ref', material.material_ref, 'source_version_ref', material.source_version_ref, 'canonical_document_ref', material.canonical_document_ref, 'material_kind', material.material_kind, 'stable_locator_ref', material.stable_locator_ref, 'content_digest_hex', encode(material.content_digest, 'hex'::text), 'derivation_digest_hex', encode(material.derivation_digest, 'hex'::text), 'metadata', material.metadata, 'created_at', material.created_at) AS record
   FROM kb_catalog.material material
  WHERE (material.space_ref =
        (SELECT CASE
            WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
            ELSE NULL::uuid
        END))
UNION ALL
 SELECT binding.space_ref,
    'material_acl_binding'::text AS record_kind,
    (binding.material_ref)::text AS record_ref,
    jsonb_build_object('material_ref', binding.material_ref, 'acl_policy_ref', binding.acl_policy_ref, 'acl_policy_version', binding.acl_policy_version, 'effective_access_revision', binding.effective_access_revision, 'updated_operation_ref', binding.updated_operation_ref, 'updated_at', binding.updated_at) AS record
   FROM kb_catalog.material_acl_binding binding
  WHERE (binding.space_ref =
        (SELECT CASE
            WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
            ELSE NULL::uuid
        END))
UNION ALL
 SELECT alias.space_ref,
    'identifier_alias'::text AS record_kind,
    (alias.alias_ref)::text AS record_ref,
    jsonb_build_object('alias_ref', alias.alias_ref, 'source_version_ref', alias.source_version_ref, 'material_ref', alias.material_ref, 'identifier_type', alias.identifier_type, 'normalized_value', alias.normalized_value, 'extraction_rule_ref', alias.extraction_rule_ref, 'created_at', alias.created_at) AS record
   FROM kb_catalog.identifier_alias alias
  WHERE (alias.space_ref =
        (SELECT CASE
            WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
            ELSE NULL::uuid
        END))
UNION ALL
 SELECT document.space_ref,
    'canonical_document'::text AS record_kind,
    (document.canonical_document_ref)::text AS record_ref,
    jsonb_build_object('canonical_document_ref', document.canonical_document_ref, 'source_version_ref', document.source_version_ref, 'document_parse_result_ref', document.document_parse_result_ref, 'source_identity', ( SELECT jsonb_build_object('source_object_ref', original.source_object_ref, 'object_digest_hex', encode(original.object_digest, 'hex'::text), 'media_type', original.media_type) AS jsonb_build_object
           FROM (kb_catalog.document_parse_result parsed
             JOIN kb_catalog.source_object original ON (((original.space_ref = parsed.space_ref) AND (original.source_object_ref = parsed.source_object_ref))))
          WHERE ((parsed.space_ref = document.space_ref) AND (parsed.document_parse_result_ref = document.document_parse_result_ref) AND (original.source_version_ref = document.source_version_ref) AND (parsed.state = ANY (ARRAY['complete'::text, 'complete_with_known_limitations'::text])))), 'content_object_ref', document.content_object_ref, 'canonical_digest_hex', encode(document.canonical_digest, 'hex'::text), 'structural_inventory_digest_hex', encode(document.structural_inventory_digest, 'hex'::text), 'size_bytes', document.size_bytes, 'created_at', document.created_at) AS record
   FROM kb_catalog.canonical_document document
  WHERE (document.space_ref =
        (SELECT CASE
            WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
            ELSE NULL::uuid
        END))
UNION ALL
 SELECT evidence.space_ref, evidence.record_kind, evidence.record_ref, evidence.record
   FROM kb_catalog.query_file_evidence_v1 AS evidence
UNION ALL
 SELECT source_row.space_ref,
    'build_input_material'::text AS record_kind,
    COALESCE((material.material_ref)::text, ('source:'::text || (source_row.source_ref)::text)) AS record_ref,
    jsonb_build_object('material_ref', material.material_ref, 'source_ref', source_row.source_ref, 'source_version_ref', version.source_version_ref, 'source_version_digest_hex', encode(version.source_version_digest, 'hex'::text), 'rights_effective_at', ((rights_basis.value ->> 'valid_from'::text))::timestamp with time zone, 'rights_expires_at', version.rights_expires_at, 'business_effective_at', version.business_as_of, 'business_timezone', (manifest_object.value ->> 'business_timezone'::text), 'source_label', (manifest_object.value ->> 'citation_source_label'::text), 'version_label', (manifest_object.value ->> 'citation_version_label'::text), 'citation_as_of_visibility', (manifest_object.value ->> 'citation_as_of_visibility'::text), 'classification_ref', (manifest_object.value ->> 'classification_ref'::text), 'canonical_document_ref', material.canonical_document_ref, 'content_object_ref', ('sha256:'::text || encode(material.content_digest, 'hex'::text)), 'canonical_digest_hex', encode(document.canonical_digest, 'hex'::text), 'structural_inventory_digest_hex', encode(document.structural_inventory_digest, 'hex'::text), 'canonical_document_size_bytes', document.size_bytes, 'canonical_size_bytes',
        CASE
            WHEN (((material.metadata #>> '{parent_locator,locator_kind}'::text[]) = 'canonical_node'::text) AND (((material.metadata #>> '{parent_locator,byte_range,start_byte}'::text[]))::bigint >= 0) AND (((material.metadata #>> '{parent_locator,byte_range,end_byte_exclusive}'::text[]))::bigint <= document.size_bytes) AND (((material.metadata #>> '{parent_locator,byte_range,end_byte_exclusive}'::text[]))::bigint > ((material.metadata #>> '{parent_locator,byte_range,start_byte}'::text[]))::bigint)) THEN (((material.metadata #>> '{parent_locator,byte_range,end_byte_exclusive}'::text[]))::bigint - ((material.metadata #>> '{parent_locator,byte_range,start_byte}'::text[]))::bigint)
            ELSE NULL::bigint
        END, 'material_kind', material.material_kind, 'stable_locator_ref', material.stable_locator_ref, 'material_content_digest_hex', encode(material.content_digest, 'hex'::text), 'material_derivation_digest_hex', encode(material.derivation_digest, 'hex'::text), 'material_metadata', material.metadata, 'acl_policy_ref', binding.acl_policy_ref, 'acl_policy_version', binding.acl_policy_version, 'binding_access_revision', binding.effective_access_revision, 'import_package_ref', version.import_package_ref, 'import_package_state', package.state) AS record
   FROM kb_catalog.source AS source_row
     JOIN kb_catalog.source_version AS version ON version.space_ref=source_row.space_ref AND version.source_ref=source_row.source_ref
     JOIN kb_catalog.import_package AS package ON package.space_ref=version.space_ref AND package.import_package_ref=version.import_package_ref
     LEFT JOIN LATERAL (
         SELECT object_row.value FROM jsonb_array_elements(convert_from(package.manifest_canonical_bytes,'UTF8')::jsonb->'objects') AS object_row(value)
          WHERE object_row.value->>'source_version_ref'=version.source_version_ref::text
          ORDER BY (object_row.value->>'source_object_ref')::uuid LIMIT 1
     ) AS manifest_object ON true
     LEFT JOIN LATERAL (SELECT version.rights_basis_record AS value) AS rights_basis ON version.rights_basis_ref IS NOT NULL
     LEFT JOIN kb_catalog.material AS material ON material.space_ref=version.space_ref AND material.source_version_ref=version.source_version_ref
     LEFT JOIN kb_catalog.canonical_document AS document ON document.space_ref=material.space_ref
       AND document.source_version_ref=material.source_version_ref AND document.canonical_document_ref=material.canonical_document_ref
     LEFT JOIN kb_catalog.material_acl_binding AS binding ON binding.space_ref=material.space_ref AND binding.material_ref=material.material_ref
  WHERE ((source_row.access_state = 'readable'::text) AND package.state='accepted' AND version.rights_basis_ref IS NOT NULL AND (source_row.space_ref =
        (SELECT CASE
            WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
            ELSE NULL::uuid
        END)));


ALTER VIEW kb_catalog.query_evidence_metadata_v1 OWNER TO kb_catalog_owner;

CREATE VIEW kb_catalog.backup_source_members_v1 WITH (security_barrier='true') AS
 SELECT source_row.space_ref,
    'backup_source_member'::text AS record_kind,
    COALESCE((object_row.source_object_ref)::text, ('source:'::text || (source_row.source_ref)::text)) AS record_ref,
    jsonb_build_object('space_ref', source_row.space_ref, 'source_ref', source_row.source_ref, 'source_version_ref', version.source_version_ref, 'import_package_ref', version.import_package_ref, 'source_object_ref', object_row.source_object_ref, 'classification_code', source_row.classification, 'rights_basis_ref', version.rights_basis_ref, 'rights_declaration_ref', version.rights_declaration_ref, 'source_lineage_ref', version.source_lineage_ref, 'rights_expires_at', version.rights_expires_at, 'source_object_relative_path', object_row.relative_path, 'source_object_sha256', ('sha256:'::text || encode(object_row.object_digest, 'hex'::text)), 'source_object_size_bytes', object_row.size_bytes, 'cas_relative_path',
        CASE
            WHEN (object_row.content_object_ref = ('sha256:'::text || encode(object_row.object_digest, 'hex'::text))) THEN ((((((('cas/'::text || replace((source_row.space_ref)::text, '-'::text, ''::text)) || '/sha256/'::text) || substr(object_row.content_object_ref, 8, 2)) || '/'::text) || substr(object_row.content_object_ref, 10, 2)) || '/'::text) || substr(object_row.content_object_ref, 8))
            ELSE NULL::text
        END, 'manifest_relative_path', (('manifests/'::text || (version.import_package_ref)::text) || '.json'::text), 'manifest_sha256', ('sha256:'::text || encode(sha256(package.manifest_canonical_bytes), 'hex'::text)), 'manifest_size_bytes', octet_length(package.manifest_canonical_bytes), 'canonical_members', COALESCE(canonical.members, '[]'::jsonb)) AS record
   FROM ((((kb_catalog.source source_row
     JOIN kb_catalog.source_version version ON (((version.space_ref = source_row.space_ref) AND (version.source_ref = source_row.source_ref))))
     JOIN kb_catalog.import_package package ON (((package.space_ref = version.space_ref) AND (package.import_package_ref = version.import_package_ref))))
     LEFT JOIN kb_catalog.source_object object_row ON (((object_row.space_ref = version.space_ref) AND (object_row.source_version_ref = version.source_version_ref))))
     LEFT JOIN LATERAL ( WITH documents AS (
                 SELECT document.space_ref,
                    document.canonical_document_ref,
                    document.source_version_ref,
                    document.document_parse_result_ref,
                    document.content_object_ref,
                    document.canonical_digest,
                    document.structural_inventory_digest,
                    document.size_bytes,
                    document.created_at
                   FROM (kb_catalog.canonical_document document
                     JOIN kb_catalog.document_parse_result parsed ON (((parsed.space_ref = document.space_ref) AND (parsed.document_parse_result_ref = document.document_parse_result_ref))))
                  WHERE ((document.space_ref = object_row.space_ref) AND (document.source_version_ref = object_row.source_version_ref) AND (parsed.source_object_ref = object_row.source_object_ref))
                ), materials AS (
                 SELECT material.space_ref,
                    material.material_ref,
                    material.source_version_ref,
                    material.canonical_document_ref,
                    material.material_kind,
                    material.stable_locator_ref,
                    material.content_digest,
                    material.derivation_digest,
                    material.metadata,
                    material.created_at,
                        CASE
                            WHEN (((material.metadata #>> '{parent_locator,locator_kind}'::text[]) = 'canonical_node'::text) AND (((material.metadata #>> '{parent_locator,byte_range,start_byte}'::text[]))::bigint >= 0) AND (((material.metadata #>> '{parent_locator,byte_range,end_byte_exclusive}'::text[]))::bigint <= document.size_bytes) AND (((material.metadata #>> '{parent_locator,byte_range,end_byte_exclusive}'::text[]))::bigint > ((material.metadata #>> '{parent_locator,byte_range,start_byte}'::text[]))::bigint)) THEN (((material.metadata #>> '{parent_locator,byte_range,end_byte_exclusive}'::text[]))::bigint - ((material.metadata #>> '{parent_locator,byte_range,start_byte}'::text[]))::bigint)
                            ELSE NULL::bigint
                        END AS size_bytes
                   FROM (kb_catalog.material material
                     JOIN documents document ON (((material.space_ref = document.space_ref) AND (material.canonical_document_ref = document.canonical_document_ref))))
                  WHERE (material.source_version_ref = document.source_version_ref)
                ), physical_objects AS (
                 SELECT document.content_object_ref,
                    document.canonical_digest AS digest,
                    document.size_bytes,
                    NULL::uuid AS knowledge_version_ref,
                    NULL::uuid AS attempt_ref
                   FROM documents document
                UNION ALL
                 SELECT ('sha256:'::text || encode(material.content_digest, 'hex'::text)),
                    material.content_digest,
                    material.size_bytes,
                    NULL::uuid AS uuid,
                    NULL::uuid AS uuid
                   FROM materials material
                UNION ALL
                 SELECT evidence.content_object_ref,
                    evidence.content_digest,
                    (evidence.end_byte_exclusive - evidence.start_byte),
                    NULL::uuid AS uuid,
                    NULL::uuid AS uuid
                   FROM (kb_catalog.evidence_unit evidence
                     JOIN materials material ON (((material.space_ref = evidence.space_ref) AND (material.material_ref = evidence.material_ref))))
                UNION ALL
                 SELECT evidence.content_object_ref,
                    evidence.content_digest,
                    (evidence.end_byte_exclusive - evidence.start_byte),
                    evidence.knowledge_version_ref,
                    evidence.attempt_ref
                   FROM ((kb_catalog.published_file_evidence_v1 evidence
                     JOIN materials material ON (((material.space_ref = evidence.space_ref) AND (material.material_ref = evidence.material_ref))))
                     JOIN kb_catalog.retrieval_manifest manifest ON (((manifest.space_ref = evidence.space_ref) AND (manifest.knowledge_version_ref = evidence.knowledge_version_ref) AND (manifest.attempt_ref = evidence.attempt_ref))))
                UNION ALL
                 SELECT ('sha256:'::text || encode(material.content_digest, 'hex'::text)),
                    material.content_digest,
                    material.size_bytes,
                    manifest.knowledge_version_ref,
                    manifest.attempt_ref
                   FROM (materials material
                     JOIN kb_catalog.retrieval_manifest manifest ON ((manifest.space_ref = material.space_ref)))
                  WHERE (EXISTS ( SELECT 1
                           FROM kb_catalog.freshness_snapshot snapshot
                          WHERE ((snapshot.space_ref = manifest.space_ref) AND (snapshot.knowledge_version_ref = manifest.knowledge_version_ref) AND (EXISTS ( SELECT 1
                                   FROM jsonb_array_elements(snapshot.source_items) item(value)
                                  WHERE ((item.value ->> 'source_version_ref'::text) = (material.source_version_ref)::text))))))
                ), files AS (
                 SELECT DISTINCT
                        CASE
                            WHEN (physical_objects.content_object_ref = ('sha256:'::text || encode(physical_objects.digest, 'hex'::text))) THEN ((((((
                            CASE
                                WHEN (physical_objects.knowledge_version_ref IS NULL) THEN ('cas/'::text || replace((object_row.space_ref)::text, '-'::text, ''::text))
                                ELSE ((((('canonical/'::text || (object_row.space_ref)::text) || '/'::text) || (physical_objects.knowledge_version_ref)::text) || '/'::text) || (physical_objects.attempt_ref)::text)
                            END || '/sha256/'::text) || substr(physical_objects.content_object_ref, 8, 2)) || '/'::text) || substr(physical_objects.content_object_ref, 10, 2)) || '/'::text) || substr(physical_objects.content_object_ref, 8))
                            ELSE NULL::text
                        END AS relative_path,
                    physical_objects.digest,
                    physical_objects.size_bytes
                   FROM physical_objects
                )
         SELECT jsonb_agg(jsonb_build_object('canonical_relative_path', files.relative_path, 'canonical_sha256', ('sha256:'::text || encode(files.digest, 'hex'::text)), 'canonical_size_bytes', files.size_bytes) ORDER BY (files.relative_path COLLATE "C"), files.size_bytes) AS members
           FROM files) canonical ON (true))
  WHERE (((source_row.access_state = 'readable'::text OR (source_row.access_state = 'recycled'::text AND source_row.purge_after > pg_catalog.statement_timestamp()))) AND (package.state = 'accepted'::text) AND (source_row.space_ref =
        (SELECT CASE
            WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
            ELSE NULL::uuid
        END)));
ALTER VIEW kb_catalog.backup_source_members_v1 OWNER TO kb_catalog_owner;

--
-- Name: query_retrieval_metadata_v1; Type: VIEW; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE VIEW kb_catalog.query_retrieval_metadata_v1 WITH (security_barrier='true') AS
 SELECT manifest.space_ref,
    'retrieval_manifest'::text AS record_kind,
    (manifest.retrieval_manifest_ref)::text AS record_ref,
    jsonb_build_object('retrieval_manifest_ref', manifest.retrieval_manifest_ref, 'attempt_ref', manifest.attempt_ref, 'knowledge_version_ref', manifest.knowledge_version_ref, 'collection_ref', manifest.collection_ref, 'point_count', manifest.point_count, 'evidence_unit_count', manifest.evidence_unit_count, 'point_evidence_inventory_digest_hex', encode(manifest.point_evidence_inventory_digest, 'hex'::text), 'qdrant_record_inventory_digest_hex', encode(manifest.qdrant_record_inventory_digest, 'hex'::text), 'collection_schema_digest_hex', encode(manifest.collection_schema_digest, 'hex'::text), 'index_finalization_record_digest_hex', encode(manifest.index_finalization_record_digest, 'hex'::text), 'manifest_digest_hex', encode(manifest.manifest_digest, 'hex'::text), 'created_at', manifest.created_at) AS record
   FROM kb_catalog.retrieval_manifest manifest
  WHERE (manifest.space_ref =
        (SELECT CASE
            WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
            ELSE NULL::uuid
        END))
UNION ALL
 SELECT freshness.space_ref,
    'freshness_snapshot'::text AS record_kind,
    (freshness.freshness_snapshot_ref)::text AS record_ref,
    jsonb_build_object('freshness_snapshot_ref', freshness.freshness_snapshot_ref, 'access_revision', freshness.access_revision, 'knowledge_version_ref', freshness.knowledge_version_ref, 'source_version_universe_digest_hex', encode(freshness.source_version_universe_digest, 'hex'::text), 'source_items', freshness.source_items, 'supersession_digest_hex', encode(freshness.supersession_digest, 'hex'::text), 'freshness_policy_digest_hex', encode(freshness.freshness_policy_digest, 'hex'::text), 'evaluated_at', freshness.evaluated_at, 'valid_through', freshness.valid_through, 'snapshot_digest_hex', encode(freshness.snapshot_digest, 'hex'::text)) AS record
   FROM kb_catalog.freshness_snapshot freshness
  WHERE (freshness.space_ref =
        (SELECT CASE
            WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
            ELSE NULL::uuid
        END));


ALTER VIEW kb_catalog.query_retrieval_metadata_v1 OWNER TO kb_catalog_owner;


SET LOCAL ROLE kb_control_owner;
--
-- Name: access_change; Type: TABLE; Schema: kb_control; Owner: kb_control_owner
--

CREATE TABLE kb_control.access_change (
    schema_version integer NOT NULL,
    space_ref uuid NOT NULL,
    access_revision bigint NOT NULL,
    change_ref uuid NOT NULL,
    change_type text NOT NULL,
    object_kind text NOT NULL,
    object_ref text NOT NULL,
    details jsonb NOT NULL,
    operation_ref uuid NOT NULL,
    changed_at timestamp(6) with time zone NOT NULL,
    -- 原业务受理时点与控制面采用观测各有职责；历史 ACL 区间使用后者。
    adopted_at timestamp(6) with time zone DEFAULT pg_catalog.clock_timestamp() NOT NULL,
    change_canonical_bytes bytea NOT NULL,
    change_digest bytea NOT NULL,
    CONSTRAINT access_change_access_revision_check CHECK ((access_revision > 0)),
    CONSTRAINT access_change_change_digest_check CHECK ((octet_length(change_digest) = 32)),
    CONSTRAINT access_change_change_ref_check CHECK ((((get_byte(uuid_send(change_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(change_ref), 8) >> 6) = 2))),
    CONSTRAINT access_change_change_type_check CHECK ((change_type = ANY (ARRAY['space_created'::text, 'import_package_accepted'::text, 'space_closing'::text, 'space_closed'::text, 'material_policy_assigned'::text, 'source_policy_assigned'::text, 'source_revoked'::text, 'source_recycled'::text, 'source_restored'::text, 'source_rights_confirmed'::text, 'source_rights_expired'::text]))),
    CONSTRAINT access_change_check CHECK ((sha256(change_canonical_bytes) = change_digest)),
    CONSTRAINT access_change_object_kind_check CHECK ((object_kind = ANY (ARRAY['space'::text, 'source'::text, 'material'::text, 'acl_policy'::text]))),
    CONSTRAINT access_change_schema_version_check CHECK ((schema_version = 1))
);

ALTER TABLE ONLY kb_control.access_change FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_control.access_change OWNER TO kb_control_owner;
CREATE TRIGGER access_change_queue_remote_copy AFTER INSERT ON kb_control.access_change
    FOR EACH ROW EXECUTE FUNCTION kb_control.queue_committed_access_change_v1();

--
-- Name: acl_policy; Type: TABLE; Schema: kb_control; Owner: kb_control_owner
--

CREATE TABLE kb_control.acl_policy (
    schema_version integer NOT NULL,
    space_ref uuid NOT NULL,
    acl_policy_ref uuid NOT NULL,
    policy_version bigint NOT NULL,
    policy_kind text NOT NULL,
    allow_user_account_refs jsonb DEFAULT '[]'::jsonb NOT NULL,
    allow_department_refs jsonb DEFAULT '[]'::jsonb NOT NULL,
    allow_position_refs jsonb DEFAULT '[]'::jsonb NOT NULL,
    deny_user_account_refs jsonb DEFAULT '[]'::jsonb NOT NULL,
    deny_department_refs jsonb DEFAULT '[]'::jsonb NOT NULL,
    deny_position_refs jsonb DEFAULT '[]'::jsonb NOT NULL,
    required_scope_refs text[] DEFAULT '{}'::text[] NOT NULL,
    effective_at timestamp(6) with time zone NOT NULL,
    expires_at timestamp(6) with time zone,
    canonical_digest bytea NOT NULL,
    CONSTRAINT acl_policy_acl_policy_ref_check CHECK ((((get_byte(uuid_send(acl_policy_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(acl_policy_ref), 8) >> 6) = 2))),
    CONSTRAINT acl_policy_canonical_digest_check CHECK ((octet_length(canonical_digest) = 32)),
    CONSTRAINT acl_policy_selector_arrays_check CHECK (
        jsonb_typeof(allow_user_account_refs) = 'array'
        AND jsonb_typeof(allow_department_refs) = 'array'
        AND jsonb_typeof(allow_position_refs) = 'array'
        AND jsonb_typeof(deny_user_account_refs) = 'array'
        AND jsonb_typeof(deny_department_refs) = 'array'
        AND jsonb_typeof(deny_position_refs) = 'array'
    ),
    CONSTRAINT acl_policy_check CHECK (((expires_at IS NULL) OR (expires_at > effective_at))),
    CONSTRAINT acl_policy_policy_kind_check CHECK ((policy_kind = ANY (ARRAY['space_authenticated'::text, 'restricted'::text]))),
    CONSTRAINT acl_policy_policy_version_check CHECK ((policy_version > 0)),
    CONSTRAINT acl_policy_schema_version_check CHECK ((schema_version = 1))
);

ALTER TABLE ONLY kb_control.acl_policy FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_control.acl_policy OWNER TO kb_control_owner;

--
-- Name: backup_set; Type: TABLE; Schema: kb_control; Owner: kb_control_owner
--

CREATE TABLE kb_control.backup_set (
    schema_version integer NOT NULL,
    backup_set_ref uuid NOT NULL,
    repository_snapshot_ref text,
    postgres_backup_ref text,
    space_inventory_canonical_bytes bytea NOT NULL,
    space_inventory_digest bytea NOT NULL,
    source_inventory_canonical_bytes bytea NOT NULL,
    source_inventory_digest bytea NOT NULL,
    source_inventory_repository_ref text,
    artifact_inventory_canonical_bytes bytea NOT NULL,
    artifact_inventory_digest bytea NOT NULL,
    artifact_inventory_repository_ref text,
    content_pin_deadline timestamp(6) with time zone NOT NULL,
    state text NOT NULL,
    created_operation_ref uuid NOT NULL,
    created_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    verified_at timestamp(6) with time zone,
    CONSTRAINT backup_set_artifact_inventory_digest_check CHECK ((octet_length(artifact_inventory_digest) = 32)),
    CONSTRAINT backup_set_backup_set_ref_check CHECK ((((get_byte(uuid_send(backup_set_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(backup_set_ref), 8) >> 6) = 2))),
    CONSTRAINT backup_set_check CHECK (((state = ANY (ARRAY['complete'::text, 'verified'::text])) = ((repository_snapshot_ref IS NOT NULL) AND (postgres_backup_ref IS NOT NULL) AND (source_inventory_repository_ref IS NOT NULL) AND (artifact_inventory_repository_ref IS NOT NULL)))),
    CONSTRAINT backup_set_check1 CHECK (((state = 'verified'::text) = (verified_at IS NOT NULL))),
    CONSTRAINT backup_set_schema_version_check CHECK ((schema_version = 1)),
    CONSTRAINT backup_set_source_inventory_digest_check CHECK ((octet_length(source_inventory_digest) = 32)),
    CONSTRAINT backup_set_space_inventory_digest_check CHECK ((octet_length(space_inventory_digest) = 32)),
    CONSTRAINT backup_set_state_check CHECK ((state = ANY (ARRAY['creating'::text, 'complete'::text, 'verified'::text, 'failed'::text])))
);


ALTER TABLE kb_control.backup_set OWNER TO kb_control_owner;

--
-- Name: deletion_obligation; Type: TABLE; Schema: kb_control; Owner: kb_control_owner
--

CREATE TABLE kb_control.deletion_obligation (
    obligation_ref uuid NOT NULL,
    space_ref uuid,
    trigger_object_kind text NOT NULL,
    trigger_object_ref text NOT NULL,
    target_kind text NOT NULL,
    target_ref text NOT NULL,
    due_at timestamp(6) with time zone NOT NULL,
    outbox_ref uuid NOT NULL,
    state text NOT NULL,
    result_digest bytea,
    created_operation_ref uuid NOT NULL,
    created_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    completed_at timestamp(6) with time zone,
    postgres_retirement_wal_file text,
    CONSTRAINT deletion_obligation_check CHECK ((((trigger_object_kind = ANY (ARRAY['backup_set'::text, 'recovery_check'::text])) AND (space_ref IS NULL)) OR (trigger_object_kind = 'operation'::text) OR ((trigger_object_kind <> ALL (ARRAY['backup_set'::text, 'operation'::text, 'recovery_check'::text])) AND (space_ref IS NOT NULL)))),
    CONSTRAINT deletion_obligation_check1 CHECK (
CASE
    WHEN (trigger_object_kind = 'answer'::text) THEN ((jsonb_typeof((trigger_object_ref)::jsonb) = 'object'::text) AND (((trigger_object_ref)::jsonb ->> 'authorization_space_ref'::text) IS NOT NULL) AND (((trigger_object_ref)::jsonb ->> 'conversation_id'::text) IS NOT NULL) AND (((trigger_object_ref)::jsonb ->> 'message_id'::text) IS NOT NULL) AND ((trigger_object_ref)::jsonb = jsonb_build_object('authorization_space_ref', ((trigger_object_ref)::jsonb ->> 'authorization_space_ref'::text), 'conversation_id', ((trigger_object_ref)::jsonb ->> 'conversation_id'::text), 'message_id', ((trigger_object_ref)::jsonb ->> 'message_id'::text))) AND (trigger_object_ref = (((((('{"authorization_space_ref":'::text || (to_jsonb(((trigger_object_ref)::jsonb ->> 'authorization_space_ref'::text)))::text) || ',"conversation_id":'::text) || (to_jsonb(((trigger_object_ref)::jsonb ->> 'conversation_id'::text)))::text) || ',"message_id":'::text) || (to_jsonb(((trigger_object_ref)::jsonb ->> 'message_id'::text)))::text) || '}'::text)) AND ((((trigger_object_ref)::jsonb ->> 'authorization_space_ref'::text))::uuid = space_ref) AND (((trigger_object_ref)::jsonb ->> 'conversation_id'::text) ~ '^[A-Za-z0-9_-]{1,128}$'::text) AND (((trigger_object_ref)::jsonb ->> 'message_id'::text) ~ '^[A-Za-z0-9_-]{1,128}$'::text))
    ELSE (trigger_object_ref ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text)
END),
    CONSTRAINT deletion_obligation_check2 CHECK (
CASE trigger_object_kind
    WHEN 'space'::text THEN (target_kind = ANY (ARRAY['source_cas'::text, 'canonical_content'::text, 'evidence_content'::text, 'qdrant_collection'::text, 'postgres_relation'::text, 'postgres_wal'::text, 'identifier_alias'::text, 'snapshot_staging'::text, 'cache'::text, 'grounded_answer'::text, 'backup_snapshot'::text, 'build_workspace'::text, 'writer_credential'::text, 'task_workspace'::text, 'content_log'::text]))
    WHEN 'source_version'::text THEN (target_kind = ANY (ARRAY['source_cas'::text, 'canonical_content'::text, 'evidence_content'::text, 'qdrant_collection'::text, 'postgres_relation'::text, 'postgres_wal'::text, 'identifier_alias'::text, 'snapshot_staging'::text, 'cache'::text, 'grounded_answer'::text, 'backup_snapshot'::text, 'build_workspace'::text, 'writer_credential'::text, 'task_workspace'::text, 'content_log'::text]))
    WHEN 'knowledge_version'::text THEN (target_kind = ANY (ARRAY['canonical_content'::text, 'evidence_content'::text, 'qdrant_collection'::text, 'postgres_relation'::text, 'postgres_wal'::text, 'identifier_alias'::text, 'snapshot_staging'::text, 'cache'::text, 'grounded_answer'::text, 'backup_snapshot'::text, 'build_workspace'::text, 'writer_credential'::text, 'task_workspace'::text, 'content_log'::text]))
    WHEN 'build_attempt'::text THEN (target_kind = ANY (ARRAY['evidence_content'::text, 'qdrant_collection'::text, 'postgres_relation'::text, 'postgres_wal'::text, 'snapshot_staging'::text, 'cache'::text, 'build_workspace'::text, 'writer_credential'::text, 'task_workspace'::text, 'canonical_content'::text]))
    WHEN 'cas_publication'::text THEN (target_kind='publication_cas'::text)
    WHEN 'evaluation_run'::text THEN (target_kind = ANY (ARRAY['postgres_relation'::text, 'postgres_wal'::text, 'snapshot_staging'::text, 'task_workspace'::text, 'content_log'::text]))
    WHEN 'answer'::text THEN (target_kind = ANY (ARRAY['cache'::text, 'grounded_answer'::text, 'backup_snapshot'::text, 'content_log'::text]))
    WHEN 'backup_set'::text THEN (target_kind = ANY (ARRAY['snapshot_staging'::text, 'backup_snapshot'::text, 'task_workspace'::text]))
    WHEN 'operation'::text THEN ((target_kind = 'task_workspace'::text) OR ((space_ref IS NOT NULL) AND (target_kind = ANY (ARRAY['cache'::text, 'grounded_answer'::text]))))
    WHEN 'recovery_check'::text THEN (target_kind = ANY (ARRAY['snapshot_staging'::text, 'task_workspace'::text]))
    WHEN 'source_lineage'::text THEN (target_kind = ANY (ARRAY['source_cas'::text, 'canonical_content'::text, 'evidence_content'::text, 'qdrant_collection'::text, 'postgres_relation'::text, 'postgres_wal'::text, 'identifier_alias'::text, 'snapshot_staging'::text, 'cache'::text, 'grounded_answer'::text, 'backup_snapshot'::text, 'task_workspace'::text, 'content_log'::text]))
    ELSE false
END),
    CONSTRAINT deletion_obligation_check3 CHECK (((target_ref <> ''::text) AND (target_ref !~ '[[:cntrl:]]'::text) AND ((target_kind <> 'postgres_relation'::text) OR (target_ref = ((('postgres_relation|'::text || trigger_object_kind) || '|'::text) || trigger_object_ref))) AND ((target_kind <> 'postgres_wal'::text) OR (target_ref = ((('postgres_wal|'::text || trigger_object_kind) || '|'::text) || trigger_object_ref))) AND ((trigger_object_kind <> 'operation'::text) OR (trigger_object_ref = (created_operation_ref)::text)))),
    CONSTRAINT deletion_obligation_check4 CHECK ((((state = 'succeeded'::text) AND (result_digest IS NOT NULL) AND (completed_at IS NOT NULL)) OR ((state = ANY (ARRAY['pending'::text, 'running'::text, 'failed'::text])) AND (result_digest IS NULL) AND (completed_at IS NULL)))),
    CONSTRAINT deletion_obligation_check5 CHECK (((postgres_retirement_wal_file IS NULL) OR ((target_kind = 'postgres_relation'::text) AND (postgres_retirement_wal_file ~ '^[0-9A-F]{24}$'::text)))),
    CONSTRAINT deletion_obligation_obligation_ref_check CHECK ((((get_byte(uuid_send(obligation_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(obligation_ref), 8) >> 6) = 2))),
    CONSTRAINT deletion_obligation_result_digest_check CHECK (((result_digest IS NULL) OR (octet_length(result_digest) = 32))),
    CONSTRAINT deletion_obligation_state_check CHECK ((state = ANY (ARRAY['pending'::text, 'running'::text, 'succeeded'::text, 'failed'::text]))),
    CONSTRAINT deletion_obligation_target_kind_check CHECK ((target_kind = ANY (ARRAY['publication_cas'::text, 'source_cas'::text, 'canonical_content'::text, 'evidence_content'::text, 'qdrant_collection'::text, 'postgres_relation'::text, 'postgres_wal'::text, 'identifier_alias'::text, 'snapshot_staging'::text, 'cache'::text, 'grounded_answer'::text, 'backup_snapshot'::text, 'build_workspace'::text, 'writer_credential'::text, 'task_workspace'::text, 'content_log'::text]))),
    CONSTRAINT deletion_obligation_trigger_object_kind_check CHECK ((trigger_object_kind = ANY (ARRAY['cas_publication'::text, 'space'::text, 'source_version'::text, 'knowledge_version'::text, 'build_attempt'::text, 'evaluation_run'::text, 'answer'::text, 'backup_set'::text, 'operation'::text, 'recovery_check'::text, 'source_lineage'::text])))
);

ALTER TABLE ONLY kb_control.deletion_obligation FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_control.deletion_obligation OWNER TO kb_control_owner;

--
-- Name: knowledge_version; Type: TABLE; Schema: kb_control; Owner: kb_control_owner
--

CREATE TABLE kb_control.knowledge_version (
    space_ref uuid NOT NULL,
    knowledge_version_ref uuid NOT NULL,
    source_snapshot_ref text NOT NULL,
    built_access_revision bigint NOT NULL,
    build_input_digest bytea NOT NULL,
    state text NOT NULL,
    state_revision bigint NOT NULL,
    accepted_attempt_ref uuid,
    collection_ref text,
    created_operation_ref uuid NOT NULL,
    created_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    activated_at timestamp(6) with time zone,
    deactivated_at timestamp(6) with time zone,
    deleted_at timestamp(6) with time zone,
    CONSTRAINT knowledge_version_build_input_digest_check CHECK ((octet_length(build_input_digest) = 32)),
    CONSTRAINT knowledge_version_built_access_revision_check CHECK ((built_access_revision > 0)),
    CONSTRAINT knowledge_version_check CHECK (((state <> ALL (ARRAY['ready'::text, 'active'::text, 'inactive'::text])) OR (accepted_attempt_ref IS NOT NULL AND collection_ref IS NOT NULL))),
    CONSTRAINT knowledge_version_knowledge_version_ref_check CHECK ((((get_byte(uuid_send(knowledge_version_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(knowledge_version_ref), 8) >> 6) = 2))),
    CONSTRAINT knowledge_version_state_check CHECK ((state = ANY (ARRAY['building'::text, 'ready'::text, 'failed'::text, 'active'::text, 'inactive'::text, 'deleted'::text]))),
    CONSTRAINT knowledge_version_state_revision_check CHECK ((state_revision > 0))
);

ALTER TABLE ONLY kb_control.knowledge_version FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_control.knowledge_version OWNER TO kb_control_owner;

--
-- Name: operation; Type: TABLE; Schema: kb_control; Owner: kb_control_owner
--

CREATE TABLE kb_control.operation (
    operation_ref uuid NOT NULL,
    space_ref uuid,
    command_type text NOT NULL,
    request_digest bytea NOT NULL,
    import_manifest_digest bytea,
    caller_uid bigint NOT NULL,
    state text NOT NULL,
    result_digest bytea,
    failure_code text,
    accepted_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    completed_at timestamp(6) with time zone,
    build_request_canonical_bytes bytea,
    build_governance_snapshot jsonb,
    accepted_authority jsonb CHECK (accepted_authority IS NULL OR jsonb_typeof(accepted_authority)='object'),
    import_retry_previous_operation_ref uuid,
    import_diagnostics jsonb DEFAULT '[]'::jsonb NOT NULL,
    CONSTRAINT operation_import_diagnostics_check CHECK (
        jsonb_typeof(import_diagnostics)='array' AND jsonb_array_length(import_diagnostics)<=16
        AND octet_length(import_diagnostics::text)<=65536
        AND (import_diagnostics='[]'::jsonb OR
             (command_type='import_package.accept.v1' AND state IN ('failed_retryable','failed_terminal')))),
    CONSTRAINT operation_build_governance_check CHECK (build_governance_snapshot IS NULL OR
        (command_type='knowledge_version.build.v1' AND jsonb_typeof(build_governance_snapshot)='object')),
    CONSTRAINT operation_build_request_bytes_check CHECK (((build_request_canonical_bytes IS NULL) OR ((command_type = 'knowledge_version.build.v1'::text) AND ((octet_length(build_request_canonical_bytes) >= 1) AND (octet_length(build_request_canonical_bytes) <= 65536)) AND (sha256(build_request_canonical_bytes) = request_digest)))),
    CONSTRAINT operation_caller_uid_check CHECK (((caller_uid >= 0) AND (caller_uid <= '4294967294'::bigint))),
    CONSTRAINT operation_check CHECK (((command_type = ANY (ARRAY['backup.create.v1'::text, 'backup.verify.v1'::text, 'restore.initialize.v1'::text, 'restore.verify.v1'::text])) = (space_ref IS NULL))),
    CONSTRAINT operation_check1 CHECK (((state = ANY (ARRAY['succeeded'::text, 'failed_retryable'::text, 'failed_terminal'::text])) = (completed_at IS NOT NULL))),
    CONSTRAINT operation_check2 CHECK (((state = ANY (ARRAY['succeeded'::text, 'failed_retryable'::text, 'failed_terminal'::text])) = (result_digest IS NOT NULL))),
    CONSTRAINT operation_check3 CHECK (((state = ANY (ARRAY['failed_retryable'::text, 'failed_terminal'::text])) = (failure_code IS NOT NULL))),
    CONSTRAINT operation_command_type_check CHECK ((command_type = ANY (ARRAY['backup.create.v1'::text, 'backup.verify.v1'::text, 'build_attempt.cancel.v1'::text, 'evaluation_dataset.prepare.v1'::text, 'space.publication.v1'::text, 'import_package.accept.v1'::text, 'knowledge_version.activate.v1'::text, 'knowledge_version.build.v1'::text, 'knowledge_version.evaluate.v1'::text, 'knowledge_version.deactivate.v1'::text, 'knowledge_version.delete.v1'::text, 'material_access.assign.v1'::text, 'source_access.assign.v1'::text, 'restore.initialize.v1'::text, 'restore.verify.v1'::text, 'source.revoke.v1'::text, 'source.recycle.v1'::text, 'source.restore.v1'::text, 'source.rights.confirm.v1'::text, 'space.usage_rule.set.v1'::text, 'space.close.v1'::text, 'space.register.v1'::text, 'source.rights_expire.internal.v1'::text]))),
    CONSTRAINT operation_failure_code_check CHECK (((failure_code IS NULL) OR (failure_code ~ '^[a-z][a-z0-9_]{0,127}$'::text))),
    CONSTRAINT operation_import_manifest_digest_check CHECK ((((command_type = 'import_package.accept.v1'::text) AND (import_manifest_digest IS NOT NULL) AND (octet_length(import_manifest_digest) = 32)) OR ((command_type <> 'import_package.accept.v1'::text) AND (import_manifest_digest IS NULL)))),
    CONSTRAINT operation_import_retry_previous_check CHECK (((import_retry_previous_operation_ref IS NULL) OR ((command_type = 'import_package.accept.v1'::text) AND (import_retry_previous_operation_ref <> operation_ref) AND ((get_byte(uuid_send(import_retry_previous_operation_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(import_retry_previous_operation_ref), 8) >> 6) = 2)))),
    CONSTRAINT operation_operation_ref_check CHECK ((((get_byte(uuid_send(operation_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(operation_ref), 8) >> 6) = 2))),
    CONSTRAINT operation_request_digest_check CHECK ((octet_length(request_digest) = 32)),
    CONSTRAINT operation_result_digest_check CHECK (((result_digest IS NULL) OR (octet_length(result_digest) = 32))),
    CONSTRAINT operation_state_check CHECK ((state = ANY (ARRAY['accepted'::text, 'running'::text, 'succeeded'::text, 'failed_retryable'::text, 'failed_terminal'::text, 'result_unknown'::text])))
);

ALTER TABLE ONLY kb_control.operation FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_control.operation OWNER TO kb_control_owner;

--
-- Name: space_registry; Type: TABLE; Schema: kb_control; Owner: kb_control_owner
--

CREATE TABLE kb_control.space_registry (
    space_ref uuid NOT NULL,
    audience_kind text NOT NULL,
    organization_context_ref text,
    use_context text NOT NULL,
    state text NOT NULL,
    access_revision bigint NOT NULL,
    pending_access_revision bigint,
    pending_access_change_digest bytea,
    pending_access_operation_ref uuid,
    active_knowledge_version_ref uuid,
    predecessor_space_ref uuid,
    usage_rule_revision bigint DEFAULT 0 NOT NULL,
    usage_rule jsonb,
    created_operation_ref uuid NOT NULL,
    created_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    closed_at timestamp(6) with time zone,
    CONSTRAINT space_registry_access_revision_check CHECK ((access_revision > 0)),
    CONSTRAINT space_registry_usage_rule_check CHECK (usage_rule_revision>=0 AND
        (usage_rule IS NULL OR (jsonb_typeof(usage_rule)='object' AND usage_rule_revision>0))),
    CONSTRAINT space_registry_audience_kind_check CHECK ((audience_kind = ANY (ARRAY['organization_private'::text, 'platform_public'::text]))),
    CONSTRAINT space_registry_check CHECK ((((audience_kind = 'organization_private'::text) AND (organization_context_ref IS NOT NULL)) OR ((audience_kind = 'platform_public'::text) AND (organization_context_ref IS NULL)))),
    CONSTRAINT space_registry_check1 CHECK ((((pending_access_revision IS NULL) AND (pending_access_change_digest IS NULL) AND (pending_access_operation_ref IS NULL)) OR ((pending_access_revision = (access_revision + 1)) AND (pending_access_change_digest IS NOT NULL) AND (pending_access_operation_ref IS NOT NULL)))),
    CONSTRAINT space_registry_check2 CHECK (((state = 'closed'::text) = (closed_at IS NOT NULL))),
    CONSTRAINT space_registry_pending_access_change_digest_check CHECK (((pending_access_change_digest IS NULL) OR (octet_length(pending_access_change_digest) = 32))),
    CONSTRAINT space_registry_space_ref_check CHECK ((((get_byte(uuid_send(space_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(space_ref), 8) >> 6) = 2))),
    CONSTRAINT space_registry_state_check CHECK ((state = ANY (ARRAY['active'::text, 'closing'::text, 'closed'::text]))),
    -- 工作台的数据库准入边界，与知识用途合同的支持集合一致。
    -- 资料导入及重授权在各受控事务中比较此行用途，不另设业务用途默认值。
    CONSTRAINT space_registry_use_context_check CHECK ((use_context = 'general_assistance'::text))
);

ALTER TABLE ONLY kb_control.space_registry FORCE ROW LEVEL SECURITY;


ALTER TABLE kb_control.space_registry OWNER TO kb_control_owner;

--
-- Name: query_space_access_v1; Type: VIEW; Schema: kb_control; Owner: kb_control_owner
--

CREATE VIEW kb_control.query_space_access_v1 WITH (security_barrier='true') AS
 SELECT registry.space_ref,
    'space'::text AS record_kind,
    (registry.space_ref)::text AS record_ref,
    jsonb_build_object('space_ref', registry.space_ref, 'audience_kind', registry.audience_kind, 'organization_context_ref', registry.organization_context_ref, 'use_context', registry.use_context, 'state', registry.state, 'access_revision', registry.access_revision, 'pending_access_revision', registry.pending_access_revision, 'pending_access_change_digest_hex', encode(registry.pending_access_change_digest, 'hex'::text), 'pending_access_operation_ref', registry.pending_access_operation_ref, 'active_knowledge_version_ref', registry.active_knowledge_version_ref, 'closed_at', registry.closed_at) AS record
   FROM kb_control.space_registry registry
  WHERE (registry.space_ref =
        (SELECT CASE
            WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
            ELSE NULL::uuid
        END))
UNION ALL
 SELECT version.space_ref,
    'knowledge_version'::text AS record_kind,
    (version.knowledge_version_ref)::text AS record_ref,
    jsonb_build_object('knowledge_version_ref', version.knowledge_version_ref, 'source_snapshot_ref', version.source_snapshot_ref, 'built_access_revision', version.built_access_revision, 'build_input_digest_hex', encode(version.build_input_digest, 'hex'::text), 'state', version.state, 'state_revision', version.state_revision, 'accepted_attempt_ref', version.accepted_attempt_ref, 'collection_ref', version.collection_ref, 'created_operation_ref', version.created_operation_ref, 'created_at', version.created_at, 'activated_at', version.activated_at, 'deactivated_at', version.deactivated_at, 'deleted_at', version.deleted_at,
        'vector_profile_digest', 'sha256:' || encode(attempt.vector_profile_digest, 'hex')) AS record
   FROM kb_control.knowledge_version version
   LEFT JOIN kb_control.build_attempt attempt
     ON attempt.space_ref = version.space_ref
    AND attempt.knowledge_version_ref = version.knowledge_version_ref
    AND attempt.attempt_ref = version.accepted_attempt_ref
    AND attempt.collection_ref = version.collection_ref
    AND attempt.state = 'succeeded'
  WHERE (version.space_ref =
        (SELECT CASE
            WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
            ELSE NULL::uuid
        END))
UNION ALL
 SELECT policy.space_ref,
    'acl_policy'::text AS record_kind,
    (((policy.acl_policy_ref)::text || ':'::text) || (policy.policy_version)::text) AS record_ref,
    jsonb_build_object('schema_version', policy.schema_version, 'acl_policy_ref', policy.acl_policy_ref, 'policy_version', policy.policy_version, 'policy_kind', policy.policy_kind, 'allow_user_account_refs', policy.allow_user_account_refs, 'allow_department_refs', policy.allow_department_refs, 'allow_position_refs', policy.allow_position_refs, 'deny_user_account_refs', policy.deny_user_account_refs, 'deny_department_refs', policy.deny_department_refs, 'deny_position_refs', policy.deny_position_refs, 'required_scope_refs', policy.required_scope_refs, 'effective_at', policy.effective_at, 'expires_at', policy.expires_at, 'canonical_digest_hex', encode(policy.canonical_digest, 'hex'::text)) AS record
   FROM kb_control.acl_policy policy
  WHERE (policy.space_ref =
        (SELECT CASE
            WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
            ELSE NULL::uuid
        END))
UNION ALL
 SELECT change.space_ref,
    'access_tombstone'::text AS record_kind,
    (change.access_revision)::text AS record_ref,
    jsonb_build_object('access_revision', change.access_revision, 'change_ref', change.change_ref, 'change_type', change.change_type, 'object_kind', change.object_kind, 'object_ref', change.object_ref, 'details', change.details, 'operation_ref', change.operation_ref, 'changed_at', change.changed_at, 'change_digest_hex', encode(change.change_digest, 'hex'::text)) AS record
   FROM kb_control.access_change change
  WHERE ((change.space_ref =
        (SELECT CASE
            WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
            ELSE NULL::uuid
        END)) AND (change.change_type = ANY (ARRAY['material_policy_assigned'::text, 'source_policy_assigned'::text, 'source_revoked'::text, 'source_rights_expired'::text, 'space_closing'::text, 'space_closed'::text])));


ALTER VIEW kb_control.query_space_access_v1 OWNER TO kb_control_owner;

--
-- Name: recovery_check; Type: TABLE; Schema: kb_control; Owner: kb_control_owner
--

CREATE TABLE kb_control.recovery_check (
    recovery_check_ref uuid NOT NULL,
    backup_set_ref uuid NOT NULL,
    isolated_target_ref text NOT NULL,
    applied_space_inventory_canonical_bytes bytea NOT NULL,
    applied_space_inventory_digest bytea NOT NULL,
    required_data_complete boolean NOT NULL,
    state text NOT NULL,
    result_digest bytea NOT NULL,
    created_operation_ref uuid NOT NULL,
    created_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    CONSTRAINT recovery_check_applied_space_inventory_digest_check CHECK ((octet_length(applied_space_inventory_digest) = 32)),
    CONSTRAINT recovery_check_check CHECK ((((state = 'verified'::text) AND required_data_complete) OR ((state = ANY (ARRAY['verification_only'::text, 'failed'::text])) AND (NOT required_data_complete)))),
    CONSTRAINT recovery_check_recovery_check_ref_check CHECK ((((get_byte(uuid_send(recovery_check_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(recovery_check_ref), 8) >> 6) = 2))),
    CONSTRAINT recovery_check_result_digest_check CHECK ((octet_length(result_digest) = 32)),
    CONSTRAINT recovery_check_state_check CHECK ((state = ANY (ARRAY['verification_only'::text, 'verified'::text, 'failed'::text])))
);


ALTER TABLE kb_control.recovery_check OWNER TO kb_control_owner;


SET LOCAL ROLE kb_catalog_owner;
--

SET LOCAL ROLE kb_control_owner;
-- 新发布只登记本轮实际生成的集合；结清后仍保留原身份和对象单调代次。
CREATE TABLE kb_control.cas_publication (
    publication_ref uuid NOT NULL,
    space_ref uuid NOT NULL,
    operation_ref uuid NOT NULL,
    producer_kind text NOT NULL CHECK (producer_kind IN ('import','build')),
    producer_ref uuid NOT NULL,
    producer_claim_ref uuid NOT NULL,
    collection_digest bytea NOT NULL CHECK (octet_length(collection_digest)=32),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    settled_at timestamptz,
    settlement_basis text CHECK (settlement_basis IN ('adopted','producer_absent')),
    reclaim_prepared_at timestamptz,
    producer_absence_digest bytea CHECK (producer_absence_digest IS NULL OR octet_length(producer_absence_digest)=32),
    CHECK ((reclaim_prepared_at IS NULL)=(producer_absence_digest IS NULL)),
    CHECK (reclaim_prepared_at IS NULL OR settled_at IS NOT NULL),
    settlement_digest bytea CHECK (settlement_digest IS NULL OR octet_length(settlement_digest)=32),
    CHECK ((settled_at IS NULL AND settlement_basis IS NULL AND settlement_digest IS NULL)
        OR (settled_at IS NOT NULL AND settlement_basis IS NOT NULL AND settlement_digest IS NOT NULL)),
    CHECK (get_byte(uuid_send(publication_ref),6)>>4=7 AND get_byte(uuid_send(publication_ref),8)>>6=2)
);
ALTER TABLE kb_control.cas_publication OWNER TO kb_control_owner;
ALTER TABLE kb_control.cas_publication FORCE ROW LEVEL SECURITY;

CREATE TABLE kb_control.cas_object_lifecycle (
    space_ref uuid NOT NULL,
    object_digest bytea NOT NULL CHECK (octet_length(object_digest)=32),
    size_bytes bigint NOT NULL CHECK (size_bytes>=0),
    generation bigint NOT NULL DEFAULT 0 CHECK (generation>=0),
    reclaim_outbox_ref uuid,
    reclaim_token uuid,
    CHECK ((reclaim_outbox_ref IS NULL)=(reclaim_token IS NULL)),
    CHECK (reclaim_token IS NULL OR
        (get_byte(uuid_send(reclaim_token),6)>>4=7 AND get_byte(uuid_send(reclaim_token),8)>>6=2))
);
ALTER TABLE kb_control.cas_object_lifecycle OWNER TO kb_control_owner;
ALTER TABLE kb_control.cas_object_lifecycle FORCE ROW LEVEL SECURITY;

CREATE TABLE kb_control.cas_publication_object (
    publication_ref uuid NOT NULL,
    space_ref uuid NOT NULL,
    object_digest bytea NOT NULL CHECK (octet_length(object_digest)=32),
    size_bytes bigint NOT NULL CHECK (size_bytes>=0)
);
ALTER TABLE kb_control.cas_publication_object OWNER TO kb_control_owner;
ALTER TABLE kb_control.cas_publication_object FORCE ROW LEVEL SECURITY;

SET LOCAL ROLE kb_catalog_owner;
CREATE INDEX material_analysis_node_order ON kb_catalog.material
    (space_ref,source_version_ref,canonical_document_ref,
     ((metadata#>>'{parent_locator,node_ordinal}')::bigint),material_ref);
SET LOCAL ROLE kb_control_owner;


-- 文档目录投影独立于检索记录，展示字段不参与封存点的关联摘要。
-- 解析器身份取已登记的原声明，不从其他记录推断或补写解析结果。
SET LOCAL ROLE kb_catalog_owner;
CREATE VIEW kb_catalog.query_document_directory_v1 WITH (security_barrier='true') AS
SELECT version.space_ref, 'source_version'::text AS record_kind,
       version.source_version_ref::text AS record_ref,
       jsonb_build_object(
           'source_ref',version.source_ref,'source_version_ref',version.source_version_ref,
           'current_source_version_ref',source.current_source_version_ref,'access_state',source.access_state,
           'source_object_ref',object.source_object_ref,'original_filename',object.original_filename,
           'object_digest_hex',encode(object.object_digest,'hex'),
           'canonical_document_ref',document.canonical_document_ref,
           'document_parse_result_ref',parsed.document_parse_result_ref,
           'citation_source_label',manifest.value->>'citation_source_label',
           'citation_version_label',manifest.value->>'citation_version_label',
           'business_effective_at',version.business_as_of,
           'business_timezone',manifest.value->>'business_timezone',
           'directory_acl_policy_ref',object.directory_acl_policy_ref,
           'directory_acl_policy_version',object.directory_acl_policy_version,
           'parse_state',parsed.state,'structure_counts',parsed.structure_counts,
           'termination_code',parsed.termination_code,
           'locator_rebuild_failure_count',parsed.locator_rebuild_failure_count,
           'parser_identity',parsed.parser_identity,
           'parser_identity_digest_hex',encode(parsed.parser_identity_digest,'hex'),
           'media_type',object.media_type
       ) AS record
  FROM kb_catalog.source_version version
  JOIN kb_catalog.source source ON (source.space_ref,source.source_ref)=(version.space_ref,version.source_ref)
  JOIN kb_catalog.source_object object
    ON (object.space_ref,object.source_version_ref)=(version.space_ref,version.source_version_ref)
  JOIN kb_catalog.import_package package
    ON (package.space_ref,package.import_package_ref)=(version.space_ref,version.import_package_ref)
  JOIN LATERAL jsonb_array_elements(convert_from(package.manifest_canonical_bytes,'UTF8')::jsonb->'objects')
       AS manifest(value) ON manifest.value->>'source_object_ref'=object.source_object_ref::text
  LEFT JOIN kb_catalog.document_parse_result parsed
    ON (parsed.space_ref,parsed.source_object_ref)=(object.space_ref,object.source_object_ref)
  LEFT JOIN kb_catalog.canonical_document document
    ON (document.space_ref,document.document_parse_result_ref)=(parsed.space_ref,parsed.document_parse_result_ref)
 WHERE version.space_ref=CASE
       WHEN current_setting('kb_control.space_ref',true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'
       THEN current_setting('kb_control.space_ref',true)::uuid ELSE NULL::uuid END;
ALTER VIEW kb_catalog.query_document_directory_v1 OWNER TO kb_catalog_owner;
