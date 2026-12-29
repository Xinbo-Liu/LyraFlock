<!-- GENERATED: scripts.docs.sync_database_descriptions; DO NOT EDIT -->

# PostgreSQL 知识目录与控制对象说明

使用 `show --store postgres <完整身份>` 查询下列对象。连接实例的参数和权限见
[现场检查和同步](README.md#现场检查和同步)。

说明摘要：`sha256:0d466b0db9d60688619fa7bfc92bdf432e38884e825403d6d8074e9e3f5db81e`。已登记对象：1337。

展开表下的安装定义可查看字段类型、可空性、默认值、约束和索引。未限定名称使用本域命名空间。摘录仅用于查阅，不能单独执行。

## 数据库

### `knowledge_base`

知识库项目专用 PostgreSQL 数据库；目录与控制模块使用不同所有者，迁移安装空库或核对当前完整结构，已有目录漂移拒绝。说明使用原生 COMMENT，结构身份由发布绑定、DDL 制品及完整目录校验承担。

定义与读写实现：[init_roles.sql](../../deploy/knowledge_base/postgres/init_roles.sql)；[migrations.py](../../src/knowledge_base/adapters/postgres/migrations.py)。

## 角色

### `kb_backup_reader`

物理备份复制登录身份；承担 PostgreSQL 备份读取，不能替代查询或迁移角色。本角色仅在字典解释，不写共享角色 COMMENT。

定义与读写实现：[init_roles.sql](../../deploy/knowledge_base/postgres/init_roles.sql)；[manifest.json](../../src/knowledge_base/adapters/postgres/baseline/manifest.json)。

### `kb_catalog_owner`

目录 schema 及其对象的不可登录所有者；受控目录函数以此角色执行。由 migrator 显式 SET ROLE 管理，不向应用暴露登录凭据。

定义与读写实现：[init_roles.sql](../../deploy/knowledge_base/postgres/init_roles.sql)；[manifest.json](../../src/knowledge_base/adapters/postgres/baseline/manifest.json)。

### `kb_control_owner`

控制 schema 及知识数据库的不可登录所有者；负责控制事务和固定 SECURITY DEFINER 函数。权限边界由完整目录校验，不因说明同步扩大。

定义与读写实现：[init_roles.sql](../../deploy/knowledge_base/postgres/init_roles.sql)；[manifest.json](../../src/knowledge_base/adapters/postgres/baseline/manifest.json)。

### `kb_control_service`

知识控制服务登录身份；只获固定控制函数及必要维护能力，驱动操作、外部任务和治理。不能作为任意 SQL 管理员。

定义与读写实现：[init_roles.sql](../../deploy/knowledge_base/postgres/init_roles.sql)；[manifest.json](../../src/knowledge_base/adapters/postgres/baseline/manifest.json)。

### `kb_import_build_service`

导入与构建任务登录身份；只获领取、阶段推进、CAS 发布及结果提交等批准入口，不能跨尝试自由修改目录。

定义与读写实现：[init_roles.sql](../../deploy/knowledge_base/postgres/init_roles.sql)；[manifest.json](../../src/knowledge_base/adapters/postgres/baseline/manifest.json)。

### `kb_migrator`

显式安装和维护身份；可 SET ROLE 到两类 owner，以事务锁安装空库或核对精确结构并同步说明。无超级用户或创建角色能力，不用于普通业务请求。

定义与读写实现：[init_roles.sql](../../deploy/knowledge_base/postgres/init_roles.sql)；[manifest.json](../../src/knowledge_base/adapters/postgres/baseline/manifest.json)。

### `kb_query_reader`

查询服务登录身份；通过固定查询与重授权入口读取允许投影，不持有迁移或业务写权限。

定义与读写实现：[init_roles.sql](../../deploy/knowledge_base/postgres/init_roles.sql)；[manifest.json](../../src/knowledge_base/adapters/postgres/baseline/manifest.json)。

## 命名空间

### `kb_catalog`

知识资料目录：保存来源、解析、材料、证据及检索清单的权威关联；原始和规范内容字节位于受管内容存储，目录写入由受控函数完成。

定义与读写实现：[00_session_and_schemas.sql](../../src/knowledge_base/adapters/postgres/baseline/00_session_and_schemas.sql)。

### `kb_control`

知识控制面：保存空间访问、幂等操作、外部任务、构建、备份恢复、CAS 生命周期及评测事实；跨目录采用在数据库事务内协调。本注释只说明职责，不承载机器版本标记。

定义与读写实现：[00_session_and_schemas.sql](../../src/knowledge_base/adapters/postgres/baseline/00_session_and_schemas.sql)。

## 表

### `kb_catalog.canonical_document`

解析后规范文档的目录身份。将原来源对象、解析结果、规范内容对象及结构清单摘要关联，正文仍在内容存储；导入提交事务核验后登记。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_catalog.canonical_document
    ADD CONSTRAINT canonical_document_pkey PRIMARY KEY (space_ref, canonical_document_ref);
ALTER TABLE ONLY kb_catalog.canonical_document
    ADD CONSTRAINT canonical_document_space_ref_source_version_ref_canonical_d_key UNIQUE (space_ref, source_version_ref, canonical_digest);
CREATE INDEX canonical_document_cas_reference_lookup ON kb_catalog.canonical_document(space_ref,content_object_ref);
ALTER TABLE ONLY kb_catalog.canonical_document
    ADD CONSTRAINT canonical_document_space_ref_document_parse_result_ref_fkey FOREIGN KEY (space_ref, document_parse_result_ref) REFERENCES kb_catalog.document_parse_result(space_ref, document_parse_result_ref);
ALTER TABLE ONLY kb_catalog.canonical_document
    ADD CONSTRAINT canonical_document_space_ref_source_version_ref_fkey FOREIGN KEY (space_ref, source_version_ref) REFERENCES kb_catalog.source_version(space_ref, source_version_ref);
ALTER TABLE kb_catalog.canonical_document ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_catalog.canonical_document USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
```

</details>

### `kb_catalog.document_parse_result`

每个来源对象的解析事实，包含固定解析器身份、输入输出清单、状态和资源使用。已知限制与不可核验结果分别表达，不能以“有正文”推断解析完整。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_catalog.document_parse_result
    ADD CONSTRAINT document_parse_result_pkey PRIMARY KEY (space_ref, document_parse_result_ref);
ALTER TABLE ONLY kb_catalog.document_parse_result
    ADD CONSTRAINT document_parse_result_space_ref_source_object_ref_fkey FOREIGN KEY (space_ref, source_object_ref) REFERENCES kb_catalog.source_object(space_ref, source_object_ref);
ALTER TABLE kb_catalog.document_parse_result ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_catalog.document_parse_result USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
```

</details>

### `kb_catalog.evidence_unit`

知识版本某次构建的检索证据单元目录。绑定材料、内容字节与分词范围、稳定定位、必要关联及向量写入摘要，用于独立核验与读取授权。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_catalog.evidence_unit
    ADD CONSTRAINT evidence_unit_attempt_material_ordinal_unique UNIQUE (space_ref, knowledge_version_ref, attempt_ref, material_ref, unit_ordinal);
ALTER TABLE ONLY kb_catalog.evidence_unit
    ADD CONSTRAINT evidence_unit_pkey PRIMARY KEY (space_ref, evidence_unit_ref);
ALTER TABLE ONLY kb_catalog.evidence_unit
    ADD CONSTRAINT evidence_unit_space_ref_knowledge_version_ref_attempt_ref__key1 UNIQUE (space_ref, knowledge_version_ref, attempt_ref, material_ref, stable_locator_ref);
ALTER TABLE ONLY kb_catalog.evidence_unit
    ADD CONSTRAINT evidence_unit_space_ref_knowledge_version_ref_attempt_ref_m_key UNIQUE (space_ref, knowledge_version_ref, attempt_ref, material_ref, evidence_unit_ref);
ALTER TABLE ONLY kb_catalog.evidence_unit
    ADD CONSTRAINT evidence_unit_space_ref_unit_identity_digest_key UNIQUE (space_ref, unit_identity_digest);
CREATE INDEX evidence_unit_version_inventory ON kb_catalog.evidence_unit USING btree (space_ref, knowledge_version_ref, attempt_ref, evidence_unit_ref);
CREATE INDEX evidence_unit_cas_reference_lookup ON kb_catalog.evidence_unit(space_ref,content_digest);
ALTER TABLE ONLY kb_catalog.evidence_unit
    ADD CONSTRAINT evidence_unit_space_ref_attempt_ref_knowledge_version_ref_fkey FOREIGN KEY (space_ref, attempt_ref, knowledge_version_ref) REFERENCES kb_control.build_attempt(space_ref, attempt_ref, knowledge_version_ref);
ALTER TABLE ONLY kb_catalog.evidence_unit
    ADD CONSTRAINT evidence_unit_space_ref_knowledge_version_ref_attempt_ref__fkey FOREIGN KEY (space_ref, knowledge_version_ref, attempt_ref, material_ref, parent_unit_ref) REFERENCES kb_catalog.evidence_unit(space_ref, knowledge_version_ref, attempt_ref, material_ref, evidence_unit_ref);
ALTER TABLE ONLY kb_catalog.evidence_unit
    ADD CONSTRAINT evidence_unit_space_ref_material_ref_fkey FOREIGN KEY (space_ref, material_ref) REFERENCES kb_catalog.material(space_ref, material_ref);
ALTER TABLE kb_catalog.evidence_unit ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_catalog.evidence_unit USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
```

</details>

### `kb_catalog.file_evidence_member`

每次构建冻结的文件成员。来源版本与原封存尝试在同一空间内固定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE kb_catalog.file_evidence_member
    ADD FOREIGN KEY (space_ref,attempt_ref,knowledge_version_ref)
        REFERENCES kb_control.build_attempt(space_ref,attempt_ref,knowledge_version_ref),
    ADD FOREIGN KEY (space_ref,origin_attempt_ref,origin_version_ref)
        REFERENCES kb_control.build_attempt(space_ref,attempt_ref,knowledge_version_ref),
    ADD FOREIGN KEY (space_ref,source_version_ref) REFERENCES kb_catalog.source_version(space_ref,source_version_ref);
```

</details>

### `kb_catalog.file_point_receipt`

仅记录复用同一分段后属于本发布的向量写入摘要。核对与回退共用既有发布清单。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE kb_catalog.file_point_receipt
    ADD FOREIGN KEY (space_ref,knowledge_version_ref,attempt_ref,source_version_ref)
        REFERENCES kb_catalog.file_evidence_member(space_ref,knowledge_version_ref,attempt_ref,source_version_ref) ON DELETE CASCADE,
    ADD FOREIGN KEY (space_ref,origin_point_ref) REFERENCES kb_catalog.evidence_unit(space_ref,evidence_unit_ref);
```

</details>

### `kb_catalog.freshness_snapshot`

在显式评估时刻形成的来源当前性快照，绑定来源版本全集、替代关系、策略及有效截止；过期快照不能冒充当前性证明。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_catalog.freshness_snapshot
    ADD CONSTRAINT freshness_snapshot_pkey PRIMARY KEY (space_ref, freshness_snapshot_ref);
ALTER TABLE ONLY kb_catalog.freshness_snapshot
    ADD CONSTRAINT freshness_snapshot_space_ref_snapshot_digest_key UNIQUE (space_ref, snapshot_digest);
ALTER TABLE ONLY kb_catalog.freshness_snapshot
    ADD CONSTRAINT freshness_snapshot_space_ref_knowledge_version_ref_fkey FOREIGN KEY (space_ref, knowledge_version_ref) REFERENCES kb_control.knowledge_version(space_ref, knowledge_version_ref);
ALTER TABLE kb_catalog.freshness_snapshot ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_catalog.freshness_snapshot USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
```

</details>

### `kb_catalog.identifier_alias`

来源或材料的规范标识别名，用于在授权范围内解析文档号、设备编号等显式标识。仍需核验来源和材料的访问权限。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_catalog.identifier_alias
    ADD CONSTRAINT identifier_alias_pkey PRIMARY KEY (space_ref, alias_ref);
ALTER TABLE ONLY kb_catalog.identifier_alias
    ADD CONSTRAINT identifier_alias_space_ref_identifier_type_normalized_value_key UNIQUE (space_ref, identifier_type, normalized_value, material_ref);
CREATE INDEX identifier_alias_lookup ON kb_catalog.identifier_alias USING btree (space_ref, identifier_type, normalized_value);
ALTER TABLE ONLY kb_catalog.identifier_alias
    ADD CONSTRAINT identifier_alias_space_ref_material_ref_fkey FOREIGN KEY (space_ref, material_ref) REFERENCES kb_catalog.material(space_ref, material_ref);
ALTER TABLE ONLY kb_catalog.identifier_alias
    ADD CONSTRAINT identifier_alias_space_ref_source_version_ref_fkey FOREIGN KEY (space_ref, source_version_ref) REFERENCES kb_catalog.source_version(space_ref, source_version_ref);
ALTER TABLE kb_catalog.identifier_alias ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_catalog.identifier_alias USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
```

</details>

### `kb_catalog.import_package`

不可变导入包及处理生命周期目录。规范清单身份、对象数量、大小、领取修订、阶段和失败事实共同约束受理与重试，只有完整提交才进入 accepted。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_catalog.import_package
    ADD CONSTRAINT import_package_pkey PRIMARY KEY (space_ref, import_package_ref);
ALTER TABLE ONLY kb_catalog.import_package
    ADD CONSTRAINT import_package_space_ref_manifest_digest_key UNIQUE (space_ref, manifest_digest);
CREATE UNIQUE INDEX import_package_processing_operation_unique ON kb_catalog.import_package USING btree (processing_operation_ref) WHERE (state = 'processing'::text);
CREATE UNIQUE INDEX import_package_processing_claim_unique ON kb_catalog.import_package USING btree (processing_claim_ref) WHERE (state = 'processing'::text);
CREATE UNIQUE INDEX import_package_terminal_operation_unique ON kb_catalog.import_package USING btree (terminal_operation_ref) WHERE (terminal_operation_ref IS NOT NULL);
ALTER TABLE ONLY kb_catalog.import_package
    ADD CONSTRAINT import_package_space_ref_processing_operation_ref_fkey FOREIGN KEY (space_ref, processing_operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref);
ALTER TABLE ONLY kb_catalog.import_package
    ADD CONSTRAINT import_package_space_ref_terminal_operation_ref_fkey FOREIGN KEY (space_ref, terminal_operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref);
ALTER TABLE kb_catalog.import_package ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_catalog.import_package USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
CREATE TRIGGER import_processing_stage_history AFTER INSERT OR UPDATE ON kb_catalog.import_package
    FOR EACH ROW EXECUTE FUNCTION kb_control.record_import_processing_stage_v1();
```

</details>

### `kb_catalog.malware_scan_result`

原始或规范内容的恶意内容扫描事实。记录实际输入摘要、扫描器身份、阶段和结果，error、timeout、unknown 均不能当作 clean。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_catalog.malware_scan_result
    ADD CONSTRAINT malware_scan_result_pkey PRIMARY KEY (space_ref, malware_scan_result_ref);
ALTER TABLE ONLY kb_catalog.malware_scan_result
    ADD CONSTRAINT malware_scan_result_space_ref_source_object_ref_fkey FOREIGN KEY (space_ref, source_object_ref) REFERENCES kb_catalog.source_object(space_ref, source_object_ref);
ALTER TABLE kb_catalog.malware_scan_result ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_catalog.malware_scan_result USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
```

</details>

### `kb_catalog.material`

规范文档中具有稳定定位和业务属性的材料目录。绑定来源版本、内容摘要、派生依据及定位，用于访问策略、分析分页和证据单元构建。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
CREATE INDEX material_analysis_node_order ON kb_catalog.material
    (space_ref,source_version_ref,canonical_document_ref,
     ((metadata#>>'{parent_locator,node_ordinal}')::bigint),material_ref);
ALTER TABLE ONLY kb_catalog.material
    ADD CONSTRAINT material_pkey PRIMARY KEY (space_ref, material_ref);
ALTER TABLE ONLY kb_catalog.material
    ADD CONSTRAINT material_space_ref_canonical_document_ref_stable_locator_re_key UNIQUE (space_ref, canonical_document_ref, stable_locator_ref);
ALTER TABLE ONLY kb_catalog.material
    ADD CONSTRAINT material_space_ref_derivation_digest_key UNIQUE (space_ref, derivation_digest);
CREATE INDEX material_cas_reference_lookup ON kb_catalog.material(space_ref,content_digest);
ALTER TABLE ONLY kb_catalog.material
    ADD CONSTRAINT material_space_ref_canonical_document_ref_fkey FOREIGN KEY (space_ref, canonical_document_ref) REFERENCES kb_catalog.canonical_document(space_ref, canonical_document_ref);
ALTER TABLE ONLY kb_catalog.material
    ADD CONSTRAINT material_space_ref_source_version_ref_fkey FOREIGN KEY (space_ref, source_version_ref) REFERENCES kb_catalog.source_version(space_ref, source_version_ref);
ALTER TABLE kb_catalog.material ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_catalog.material USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
```

</details>

### `kb_catalog.material_acl_binding`

材料与指定版本 ACL 策略的绑定，保存生效访问修订；策略赋值与访问变化同事务采用，不能独立修改为未经发布的权限。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_catalog.material_acl_binding
    ADD CONSTRAINT material_acl_binding_pkey PRIMARY KEY (space_ref, material_ref);
ALTER TABLE ONLY kb_catalog.material_acl_binding
    ADD CONSTRAINT material_acl_binding_space_ref_acl_policy_ref_acl_policy_v_fkey FOREIGN KEY (space_ref, acl_policy_ref, acl_policy_version) REFERENCES kb_control.acl_policy(space_ref, acl_policy_ref, policy_version);
ALTER TABLE ONLY kb_catalog.material_acl_binding
    ADD CONSTRAINT material_acl_binding_space_ref_material_ref_fkey FOREIGN KEY (space_ref, material_ref) REFERENCES kb_catalog.material(space_ref, material_ref);
ALTER TABLE ONLY kb_catalog.material_acl_binding
    ADD CONSTRAINT material_acl_binding_space_ref_updated_operation_ref_fkey FOREIGN KEY (space_ref, updated_operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref);
ALTER TABLE kb_catalog.material_acl_binding ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_catalog.material_acl_binding USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
```

</details>

### `kb_catalog.retrieval_manifest`

一次成功构建的完整检索清单。绑定证据数量、Qdrant 点清单、模式和收尾记录摘要，并明确保存不可检索片段清单，供发布前独立核验。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_catalog.retrieval_manifest
    ADD CONSTRAINT retrieval_manifest_pkey PRIMARY KEY (space_ref, retrieval_manifest_ref);
ALTER TABLE ONLY kb_catalog.retrieval_manifest
    ADD CONSTRAINT retrieval_manifest_space_ref_attempt_ref_key UNIQUE (space_ref, attempt_ref);
ALTER TABLE ONLY kb_catalog.retrieval_manifest
    ADD CONSTRAINT retrieval_manifest_space_ref_manifest_digest_key UNIQUE (space_ref, manifest_digest);
ALTER TABLE ONLY kb_catalog.retrieval_manifest
    ADD CONSTRAINT retrieval_manifest_space_ref_attempt_ref_knowledge_version_fkey FOREIGN KEY (space_ref, attempt_ref, knowledge_version_ref) REFERENCES kb_control.build_attempt(space_ref, attempt_ref, knowledge_version_ref);
ALTER TABLE ONLY kb_catalog.retrieval_manifest
    ADD CONSTRAINT retrieval_manifest_space_ref_knowledge_version_ref_fkey FOREIGN KEY (space_ref, knowledge_version_ref) REFERENCES kb_control.knowledge_version(space_ref, knowledge_version_ref);
ALTER TABLE kb_catalog.retrieval_manifest ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_catalog.retrieval_manifest USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
```

</details>

### `kb_catalog.source`

知识空间中的来源身份、展示标签及访问生命周期。软回收、撤销和永久清理由不同状态与操作事实约束，回收时固定三十天期限。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_catalog.source
    ADD CONSTRAINT source_pkey PRIMARY KEY (space_ref, source_ref);
ALTER TABLE ONLY kb_catalog.source
    ADD CONSTRAINT source_current_version_same_source_fk FOREIGN KEY (space_ref, source_ref, current_source_version_ref) REFERENCES kb_catalog.source_version(space_ref, source_ref, source_version_ref) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY kb_catalog.source
    ADD CONSTRAINT source_space_ref_created_operation_ref_fkey FOREIGN KEY (space_ref, created_operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref);
ALTER TABLE ONLY kb_catalog.source
    ADD CONSTRAINT source_assigned_policy_fkey FOREIGN KEY (space_ref,assigned_acl_policy_ref,assigned_acl_policy_version)
    REFERENCES kb_control.acl_policy(space_ref,acl_policy_ref,policy_version);
ALTER TABLE ONLY kb_catalog.source
    ADD CONSTRAINT source_recycle_operation_fk FOREIGN KEY (space_ref, recycle_operation_ref)
        REFERENCES kb_control.operation(space_ref, operation_ref);
CREATE INDEX source_recycle_due_idx ON kb_catalog.source (purge_after, space_ref, source_ref)
    WHERE access_state = 'recycled';
ALTER TABLE kb_catalog.source ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_catalog.source USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
```

</details>

### `kb_catalog.source_object`

导入来源版本所含原始文件目录。登记相对路径、原文件名、内容对象、字节大小与摘要，原始字节保存在受管内容存储。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_catalog.source_object
    ADD CONSTRAINT source_object_pkey PRIMARY KEY (space_ref, source_object_ref);
ALTER TABLE ONLY kb_catalog.source_object
    ADD CONSTRAINT source_object_space_ref_source_version_ref_relative_path_key UNIQUE (space_ref, source_version_ref, relative_path);
CREATE INDEX source_object_cas_reference_lookup ON kb_catalog.source_object(space_ref,content_object_ref);
ALTER TABLE ONLY kb_catalog.source_object
    ADD CONSTRAINT source_object_space_ref_source_version_ref_fkey FOREIGN KEY (space_ref, source_version_ref) REFERENCES kb_catalog.source_version(space_ref, source_version_ref);
ALTER TABLE ONLY kb_catalog.source_object
    ADD CONSTRAINT source_object_directory_policy_fkey
    FOREIGN KEY (space_ref, directory_acl_policy_ref, directory_acl_policy_version)
    REFERENCES kb_control.acl_policy(space_ref, acl_policy_ref, policy_version);
ALTER TABLE kb_catalog.source_object ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_catalog.source_object USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
CREATE INDEX source_object_content_lookup ON kb_catalog.source_object (space_ref, object_digest, source_version_ref);
```

</details>

### `kb_catalog.source_version`

来源某一不可变版本及其血缘、适用性和权利事实。权利依据、使用声明、确认操作和有效期必须完整绑定，不能把目录存在视为可检索授权。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_catalog.source_version
    ADD CONSTRAINT source_version_pkey PRIMARY KEY (space_ref, source_version_ref);
ALTER TABLE ONLY kb_catalog.source_version
    ADD CONSTRAINT source_version_space_ref_source_ref_source_version_ref_key UNIQUE (space_ref, source_ref, source_version_ref);
ALTER TABLE ONLY kb_catalog.source_version
    ADD CONSTRAINT source_version_space_ref_source_ref_version_label_key UNIQUE (space_ref, source_ref, version_label);
ALTER TABLE ONLY kb_catalog.source_version
    ADD CONSTRAINT source_version_space_ref_source_version_digest_key UNIQUE (space_ref, source_version_digest);
ALTER TABLE ONLY kb_catalog.source_version
    ADD CONSTRAINT source_version_rights_confirmation_fkey FOREIGN KEY (space_ref, rights_confirmation_operation_ref)
        REFERENCES kb_control.operation(space_ref, operation_ref);
ALTER TABLE ONLY kb_catalog.source_version
    ADD CONSTRAINT source_version_space_ref_import_package_ref_fkey FOREIGN KEY (space_ref, import_package_ref) REFERENCES kb_catalog.import_package(space_ref, import_package_ref);
ALTER TABLE ONLY kb_catalog.source_version
    ADD CONSTRAINT source_version_space_ref_source_ref_fkey FOREIGN KEY (space_ref, source_ref) REFERENCES kb_catalog.source(space_ref, source_ref) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE kb_catalog.source_version ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_catalog.source_version USING (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_catalog_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
```

</details>

### `kb_control.access_change`

知识空间访问修订的不可变变化记录。保存完整规范原字节及其摘要，远端发布和恢复回放使用原字节，不能从 JSONB 重建。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_control.access_change
    ADD CONSTRAINT access_change_change_digest_key UNIQUE (change_digest);
ALTER TABLE ONLY kb_control.access_change
    ADD CONSTRAINT access_change_change_ref_key UNIQUE (change_ref);
ALTER TABLE ONLY kb_control.access_change
    ADD CONSTRAINT access_change_pkey PRIMARY KEY (space_ref, access_revision);
ALTER TABLE ONLY kb_control.access_change
    ADD CONSTRAINT access_change_space_ref_fkey FOREIGN KEY (space_ref) REFERENCES kb_control.space_registry(space_ref);
ALTER TABLE ONLY kb_control.access_change
    ADD CONSTRAINT access_change_space_ref_operation_ref_fkey FOREIGN KEY (space_ref, operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref);
ALTER TABLE kb_control.access_change ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_control.access_change USING (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
```

</details>

### `kb_control.acl_policy`

按空间、策略引用和版本保存的材料访问策略。允许、拒绝主体与 scope 条件组成规范身份，生效及到期窗口由查询时刻核验。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_control.acl_policy
    ADD CONSTRAINT acl_policy_pkey PRIMARY KEY (space_ref, acl_policy_ref, policy_version);
ALTER TABLE ONLY kb_control.acl_policy
    ADD CONSTRAINT acl_policy_space_ref_canonical_digest_key UNIQUE (space_ref, canonical_digest);
ALTER TABLE ONLY kb_control.acl_policy
    ADD CONSTRAINT acl_policy_space_ref_fkey FOREIGN KEY (space_ref) REFERENCES kb_control.space_registry(space_ref);
ALTER TABLE kb_control.acl_policy ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_control.acl_policy USING (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
```

</details>

### `kb_control.backup_set`

每行保存一份受控备份的成员清单与外部快照引用；complete、verified 要求成员引用齐备，verified 还要求验证时刻。应用管理入口不受理备份创建、校验或恢复命令。既有记录无论处于哪种状态，仍由 stage_access_change_v1 和 access_change_publication_required_v1 作为访问变化需要异地发布的依据；删除治理据此核验远端副本。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)；[operations.py · KnowledgeControlService](../../src/knowledge_base/application/control/operations.py#L41)；[control.py · ACTIVE_ADMINISTRATIVE_COMMANDS_V1](../../src/knowledge_base/domain/governance/control.py#L89)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_control.backup_set
    ADD CONSTRAINT backup_set_created_operation_ref_key UNIQUE (created_operation_ref);
ALTER TABLE ONLY kb_control.backup_set
    ADD CONSTRAINT backup_set_pkey PRIMARY KEY (backup_set_ref);
ALTER TABLE ONLY kb_control.backup_set
    ADD CONSTRAINT backup_set_created_operation_ref_fkey FOREIGN KEY (created_operation_ref) REFERENCES kb_control.operation(operation_ref);
```

</details>

### `kb_control.build_attempt`

知识版本构建的一次领取、写凭据和集合生命周期。数据库保证单一活动构建；工作器启动身份、期限、收尾清单及失败事实必须匹配。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE kb_control.build_attempt (
    space_ref uuid NOT NULL,
    attempt_ref uuid NOT NULL,
    knowledge_version_ref uuid NOT NULL,
    state text NOT NULL,
    collection_ref text NOT NULL,
    writer_credential_ref uuid NOT NULL,
    credential_expires_at timestamp(6) with time zone NOT NULL,
    worker_start_ref uuid,
    heartbeat_boottime_ns bigint,
    retrieval_manifest_ref uuid,
    failure_code text,
    created_operation_ref uuid NOT NULL,
    started_at timestamp(6) with time zone DEFAULT clock_timestamp() NOT NULL,
    finished_at timestamp(6) with time zone,
    vector_profile_digest bytea,
    reuse_base jsonb,
    reuse_summary jsonb NOT NULL DEFAULT '{"reused":0,"recomputed":0,"reasons":{}}'::jsonb,
    CONSTRAINT build_attempt_vector_profile_check CHECK (
        vector_profile_digest IS NULL OR octet_length(vector_profile_digest)=32),
    CONSTRAINT build_attempt_reuse_base_check CHECK (
        reuse_base IS NULL OR (vector_profile_digest IS NOT NULL AND jsonb_typeof(reuse_base)='object'
            AND reuse_base->>'collection_ref'='kb_'||replace(space_ref::text,'-','')||'_'
                ||replace(reuse_base->>'attempt_ref','-',''))),
    CONSTRAINT build_attempt_attempt_ref_check CHECK ((((get_byte(uuid_send(attempt_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(attempt_ref), 8) >> 6) = 2))),
    CONSTRAINT build_attempt_check CHECK ((collection_ref = ((('kb_'::text || replace((space_ref)::text, '-'::text, ''::text)) || '_'::text) || replace((attempt_ref)::text, '-'::text, ''::text)))),
    CONSTRAINT build_attempt_check1 CHECK ((credential_expires_at = (started_at + '24:00:00'::interval))),
    CONSTRAINT build_attempt_check2 CHECK (((worker_start_ref IS NULL) = (heartbeat_boottime_ns IS NULL))),
    CONSTRAINT build_attempt_check3 CHECK (((state = ANY (ARRAY['running'::text, 'revoking'::text])) = (finished_at IS NULL))),
    CONSTRAINT build_attempt_check4 CHECK (((state = ANY (ARRAY['failed'::text, 'canceled'::text, 'orphaned'::text])) = (failure_code IS NOT NULL))),
    CONSTRAINT build_attempt_check5 CHECK (((state <> 'succeeded'::text) OR (failure_code IS NULL))),
    CONSTRAINT build_attempt_check6 CHECK (((state = 'succeeded'::text) = (retrieval_manifest_ref IS NOT NULL))),
    CONSTRAINT build_attempt_heartbeat_boottime_ns_check CHECK (((heartbeat_boottime_ns IS NULL) OR (heartbeat_boottime_ns >= 0))),
    CONSTRAINT build_attempt_state_check CHECK ((state = ANY (ARRAY['running'::text, 'revoking'::text, 'succeeded'::text, 'failed'::text, 'canceled'::text, 'orphaned'::text]))),
    CONSTRAINT build_attempt_worker_start_ref_check CHECK (((worker_start_ref IS NULL) OR (((get_byte(uuid_send(worker_start_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(worker_start_ref), 8) >> 6) = 2)))),
    CONSTRAINT build_attempt_writer_credential_ref_check CHECK ((((get_byte(uuid_send(writer_credential_ref), 6) >> 4) = 7) AND ((get_byte(uuid_send(writer_credential_ref), 8) >> 6) = 2)))
);
ALTER TABLE ONLY kb_control.build_attempt FORCE ROW LEVEL SECURITY;
ALTER TABLE kb_control.build_attempt OWNER TO kb_control_owner;
ALTER TABLE ONLY kb_control.build_attempt
    ADD CONSTRAINT build_attempt_collection_ref_key UNIQUE (collection_ref);
ALTER TABLE ONLY kb_control.build_attempt
    ADD CONSTRAINT build_attempt_pkey PRIMARY KEY (space_ref, attempt_ref);
ALTER TABLE ONLY kb_control.build_attempt
    ADD CONSTRAINT build_attempt_space_ref_attempt_ref_knowledge_version_ref_key UNIQUE (space_ref, attempt_ref, knowledge_version_ref);
ALTER TABLE ONLY kb_control.build_attempt
    ADD CONSTRAINT build_attempt_writer_credential_ref_key UNIQUE (writer_credential_ref);
CREATE UNIQUE INDEX uq_kb_control_build_attempt_single_active ON kb_control.build_attempt USING btree ((1)) WHERE (state = ANY (ARRAY['running'::text, 'revoking'::text]));
ALTER TABLE ONLY kb_control.build_attempt
    ADD CONSTRAINT build_attempt_retrieval_manifest_same_space_fk FOREIGN KEY (space_ref, retrieval_manifest_ref) REFERENCES kb_catalog.retrieval_manifest(space_ref, retrieval_manifest_ref) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY kb_control.build_attempt
    ADD CONSTRAINT build_attempt_space_ref_created_operation_ref_fkey FOREIGN KEY (space_ref, created_operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref);
ALTER TABLE ONLY kb_control.build_attempt
    ADD CONSTRAINT build_attempt_space_ref_knowledge_version_ref_fkey FOREIGN KEY (space_ref, knowledge_version_ref) REFERENCES kb_control.knowledge_version(space_ref, knowledge_version_ref);
ALTER TABLE kb_control.build_attempt ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_control.build_attempt USING (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
CREATE TRIGGER build_processing_stage_history AFTER INSERT OR UPDATE ON kb_control.build_attempt
    FOR EACH ROW EXECUTE FUNCTION kb_control.record_build_processing_stage_v1();
```

</details>

### `kb_control.cas_object_lifecycle`

按空间及内容摘要保存的 CAS 生命周期槽。发布写者与删除任务通过代次、回收任务和令牌互斥，防止旧删除结果作用于重新发布内容。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE kb_control.cas_object_lifecycle ADD CONSTRAINT cas_object_lifecycle_pkey PRIMARY KEY(space_ref,object_digest);
ALTER TABLE kb_control.cas_object_lifecycle ADD CONSTRAINT cas_object_lifecycle_size_identity UNIQUE(space_ref,object_digest,size_bytes);
CREATE INDEX cas_object_lifecycle_reclaim_lookup ON kb_control.cas_object_lifecycle(reclaim_outbox_ref) WHERE reclaim_outbox_ref IS NOT NULL;
ALTER TABLE kb_control.cas_object_lifecycle ADD CONSTRAINT cas_object_lifecycle_space_fkey
    FOREIGN KEY(space_ref) REFERENCES kb_control.space_registry(space_ref);
ALTER TABLE kb_control.cas_object_lifecycle ADD CONSTRAINT cas_object_lifecycle_outbox_fkey
    FOREIGN KEY(space_ref,reclaim_outbox_ref) REFERENCES kb_control.outbox(space_ref,outbox_ref);
ALTER TABLE kb_control.cas_object_lifecycle ENABLE ROW LEVEL SECURITY;
CREATE POLICY control_owner_only ON kb_control.cas_object_lifecycle TO kb_control_owner USING(true) WITH CHECK(true);
```

</details>

### `kb_control.cas_publication`

导入或构建在目录采用前登记的不可变 CAS 发布头。未结算发布保护成员，采用与目录引用同事务；生产者缺席回收另有明确证据。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE kb_control.cas_publication ADD CONSTRAINT cas_publication_pkey PRIMARY KEY(publication_ref);
ALTER TABLE kb_control.cas_publication ADD CONSTRAINT cas_publication_space_identity UNIQUE(publication_ref,space_ref);
CREATE INDEX cas_publication_unsettled ON kb_control.cas_publication(publication_ref) WHERE reclaim_prepared_at IS NULL;
CREATE TRIGGER cas_publication_identity_immutable BEFORE UPDATE OR DELETE ON kb_control.cas_publication
    FOR EACH ROW EXECUTE FUNCTION kb_control.preserve_cas_publication_identity_v1();
ALTER TABLE kb_control.cas_publication ADD CONSTRAINT cas_publication_operation_fkey
    FOREIGN KEY(space_ref,operation_ref) REFERENCES kb_control.operation(space_ref,operation_ref);
ALTER TABLE kb_control.cas_publication ENABLE ROW LEVEL SECURITY;
CREATE POLICY control_owner_only ON kb_control.cas_publication TO kb_control_owner USING(true) WITH CHECK(true);
```

</details>

### `kb_control.cas_publication_object`

CAS 发布的不可变内容成员集合。记录每项内容摘要与字节大小，关联同空间发布头及生命周期槽；不保存正文或文件路径。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE kb_control.cas_publication_object (
    publication_ref uuid NOT NULL,
    space_ref uuid NOT NULL,
    object_digest bytea NOT NULL CHECK (octet_length(object_digest)=32),
    size_bytes bigint NOT NULL CHECK (size_bytes>=0)
);
ALTER TABLE kb_control.cas_publication_object OWNER TO kb_control_owner;
ALTER TABLE kb_control.cas_publication_object FORCE ROW LEVEL SECURITY;
ALTER TABLE kb_control.cas_publication_object ADD CONSTRAINT cas_publication_object_pkey PRIMARY KEY(publication_ref,object_digest);
CREATE INDEX cas_publication_object_protection ON kb_control.cas_publication_object(space_ref,object_digest,publication_ref);
CREATE TRIGGER cas_publication_object_immutable BEFORE UPDATE OR DELETE ON kb_control.cas_publication_object
    FOR EACH ROW EXECUTE FUNCTION kb_control.preserve_cas_publication_identity_v1();
ALTER TABLE kb_control.cas_publication_object ADD CONSTRAINT cas_publication_object_publication_fkey
    FOREIGN KEY(publication_ref,space_ref) REFERENCES kb_control.cas_publication(publication_ref,space_ref);
ALTER TABLE kb_control.cas_publication_object ADD CONSTRAINT cas_publication_object_lifecycle_fkey
    FOREIGN KEY(space_ref,object_digest,size_bytes) REFERENCES kb_control.cas_object_lifecycle(space_ref,object_digest,size_bytes);
ALTER TABLE kb_control.cas_publication_object ENABLE ROW LEVEL SECURITY;
CREATE POLICY control_owner_only ON kb_control.cas_publication_object TO kb_control_owner USING(true) WITH CHECK(true);
```

</details>

### `kb_control.deletion_obligation`

由受控触发对象产生的具体删除义务。固定目标类别、截止、执行状态及成功结果摘要；PostgreSQL 物理退休证据不可改写，失败不冒充已删除。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_control.deletion_obligation
    ADD CONSTRAINT deletion_obligation_outbox_ref_key UNIQUE (outbox_ref);
ALTER TABLE ONLY kb_control.deletion_obligation
    ADD CONSTRAINT deletion_obligation_pkey PRIMARY KEY (obligation_ref);
ALTER TABLE ONLY kb_control.deletion_obligation
    ADD CONSTRAINT deletion_obligation_space_ref_obligation_ref_key UNIQUE (space_ref, obligation_ref);
CREATE UNIQUE INDEX deletion_one_open_target_unique ON kb_control.deletion_obligation USING btree (space_ref, trigger_object_kind, trigger_object_ref, target_kind, target_ref) NULLS NOT DISTINCT WHERE (state = ANY (ARRAY['pending'::text, 'running'::text, 'failed'::text]));
CREATE UNIQUE INDEX deletion_one_postgres_relation_action_per_trigger ON kb_control.deletion_obligation USING btree (space_ref, trigger_object_kind, trigger_object_ref) NULLS NOT DISTINCT WHERE (target_kind = 'postgres_relation'::text);
CREATE INDEX deletion_operation_status_lookup_v1 ON kb_control.deletion_obligation USING btree (created_operation_ref, due_at) INCLUDE (state);
CREATE TRIGGER preserve_postgres_retirement_identity_v1 BEFORE INSERT OR UPDATE ON kb_control.deletion_obligation FOR EACH ROW EXECUTE FUNCTION kb_control.preserve_postgres_retirement_identity_v1();
ALTER TABLE ONLY kb_control.deletion_obligation
    ADD CONSTRAINT deletion_obligation_outbox_ref_fkey FOREIGN KEY (outbox_ref) REFERENCES kb_control.outbox(outbox_ref);
ALTER TABLE ONLY kb_control.deletion_obligation
    ADD CONSTRAINT deletion_obligation_space_ref_created_operation_ref_fkey FOREIGN KEY (space_ref, created_operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref);
ALTER TABLE kb_control.deletion_obligation ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_control.deletion_obligation USING (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
```

</details>

### `kb_control.evaluation_content`

按空间和原字节摘要去重的评测规范内容。定义对象及单轴观察共用内容存储，但写入口分别限制容量；内容必须经实际关联和当前权限核验后读取。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
```

</details>

### `kb_control.evaluation_dataset`

评测数据集的当前已确认定义和草稿头。修订以定义摘要定位，准备只推进草稿，人工确认后才推进可采用定义。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE kb_control.evaluation_dataset ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.evaluation_dataset FORCE ROW LEVEL SECURITY;
CREATE POLICY evaluation_dataset_owner ON kb_control.evaluation_dataset TO kb_control_owner USING (true) WITH CHECK (true);
```

</details>

### `kb_control.evaluation_definition`

某数据集一版不可变规范定义及前驱、发布基线和人工确认事实。并发编辑通过原头比较拒绝覆盖，完整对象到齐与确认分开表达。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE kb_control.evaluation_definition ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.evaluation_definition FORCE ROW LEVEL SECURITY;
CREATE POLICY evaluation_definition_owner ON kb_control.evaluation_definition TO kb_control_owner USING (true) WITH CHECK (true);
```

</details>

### `kb_control.evaluation_definition_object`

评测定义预登记的样本、证据原子、资格及对应清单引用。内容分批保存但必须匹配原摘要、大小和来源关系；退休后不继续授权读取。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
CREATE INDEX evaluation_object_sources ON kb_control.evaluation_definition_object USING gin(source_version_refs);
CREATE INDEX evaluation_object_origins ON kb_control.evaluation_definition_object USING gin(source_refs);
CREATE INDEX evaluation_object_content ON kb_control.evaluation_definition_object(space_ref,content_digest)
    WHERE retired_at IS NULL;
ALTER TABLE kb_control.evaluation_definition_object ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.evaluation_definition_object FORCE ROW LEVEL SECURITY;
CREATE POLICY evaluation_object_owner ON kb_control.evaluation_definition_object TO kb_control_owner USING (true) WITH CHECK (true);
```

</details>

### `kb_control.evaluation_human_review`

对精确评测目标的人工复核修订。请求引用保证幂等，目标摘要和修订保证结果采用不会误用另一观察的意见。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE kb_control.evaluation_human_review ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.evaluation_human_review FORCE ROW LEVEL SECURITY;
CREATE POLICY evaluation_review_owner ON kb_control.evaluation_human_review TO kb_control_owner USING (true) WITH CHECK (true);
```

</details>

### `kb_control.evaluation_preparation`

评测拟稿操作的不可变请求及已生成定义绑定。操作状态复用 operation，避免第二套准备状态机与控制面脱节。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE kb_control.evaluation_preparation (
    operation_ref uuid PRIMARY KEY REFERENCES kb_control.operation(operation_ref),
    space_ref uuid NOT NULL REFERENCES kb_control.space_registry(space_ref),
    dataset_ref uuid NOT NULL,
    request_canonical_bytes bytea NOT NULL CHECK (octet_length(request_canonical_bytes) BETWEEN 1 AND 65536),
    prepared_definition_digest bytea,
    prepared_result_canonical_bytes bytea CHECK (octet_length(prepared_result_canonical_bytes) BETWEEN 1 AND 1024),
    CHECK ((prepared_definition_digest IS NULL)=(prepared_result_canonical_bytes IS NULL)),
    FOREIGN KEY (space_ref,dataset_ref,prepared_definition_digest)
        REFERENCES kb_control.evaluation_definition(space_ref,dataset_ref,definition_digest)
);
ALTER TABLE kb_control.evaluation_preparation ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.evaluation_preparation FORCE ROW LEVEL SECURITY;
CREATE POLICY evaluation_preparation_owner ON kb_control.evaluation_preparation
    TO kb_control_owner USING (true) WITH CHECK (true);
```

</details>

### `kb_control.evaluation_run`

一次评测运行的原始目标、策略、任务领取和执行事实。观察完成与最终结果采用分别登记，恢复不重新解释输入或重置预算。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
CREATE INDEX evaluation_run_finished ON kb_control.evaluation_run(execution_finished_at,run_ref)
    WHERE execution_finished_at IS NOT NULL;
ALTER TABLE kb_control.evaluation_run ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.evaluation_run FORCE ROW LEVEL SECURITY;
CREATE POLICY evaluation_run_owner ON kb_control.evaluation_run TO kb_control_owner USING (true) WITH CHECK (true);
```

</details>

### `kb_control.evaluation_run_axis`

评测运行内每个样本各轴的观察目录，绑定规范内容摘要、来源、材料及人工复核目标；用于分页、当前核权和治理退休。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
CREATE INDEX evaluation_axis_sources ON kb_control.evaluation_run_axis USING gin(source_version_refs);
CREATE INDEX evaluation_axis_origins ON kb_control.evaluation_run_axis USING gin(source_refs);
CREATE INDEX evaluation_axis_content ON kb_control.evaluation_run_axis(space_ref,content_digest) WHERE retired_at IS NULL;
CREATE INDEX evaluation_axis_review ON kb_control.evaluation_run_axis(space_ref,review_target_digest) WHERE retired_at IS NULL;
ALTER TABLE kb_control.evaluation_run_axis ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.evaluation_run_axis FORCE ROW LEVEL SECURITY;
CREATE POLICY evaluation_axis_owner ON kb_control.evaluation_run_axis TO kb_control_owner USING (true) WITH CHECK (true);
```

</details>

### `kb_control.import_cleanup_wait`

保存导入与同内容清理的当前依赖，供队列、发布登记和处理进度共用。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE kb_control.import_cleanup_wait (
    operation_ref uuid PRIMARY KEY REFERENCES kb_control.operation(operation_ref) ON DELETE CASCADE,
    object_digests text[] NOT NULL
);
ALTER TABLE kb_control.import_cleanup_wait ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.import_cleanup_wait FORCE ROW LEVEL SECURITY;
CREATE POLICY import_cleanup_wait_owner ON kb_control.import_cleanup_wait TO kb_control_owner USING (true) WITH CHECK (true);
```

</details>

### `kb_control.knowledge_version`

知识空间中的构建版本与发布状态。已就绪、活动或停用版本必须绑定已采用构建尝试及实际集合，状态修订防止并发覆盖。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_control.knowledge_version
    ADD CONSTRAINT knowledge_version_pkey PRIMARY KEY (space_ref, knowledge_version_ref);
ALTER TABLE ONLY kb_control.knowledge_version
    ADD CONSTRAINT knowledge_version_accepted_attempt_same_space_fk FOREIGN KEY (space_ref, accepted_attempt_ref, knowledge_version_ref) REFERENCES kb_control.build_attempt(space_ref, attempt_ref, knowledge_version_ref) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY kb_control.knowledge_version
    ADD CONSTRAINT knowledge_version_space_ref_created_operation_ref_fkey FOREIGN KEY (space_ref, created_operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref);
ALTER TABLE ONLY kb_control.knowledge_version
    ADD CONSTRAINT knowledge_version_space_ref_fkey FOREIGN KEY (space_ref) REFERENCES kb_control.space_registry(space_ref);
ALTER TABLE kb_control.knowledge_version ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_control.knowledge_version USING (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
```

</details>

### `kb_control.operation`

受信管理命令的全局幂等操作记录。规范请求摘要、命令、空间、调用者及结果事实共同绑定；外部副作用通过 outbox 执行，未知结果保留独立状态。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_control.operation
    ADD CONSTRAINT operation_operation_ref_request_digest_key UNIQUE (operation_ref, request_digest);
ALTER TABLE ONLY kb_control.operation
    ADD CONSTRAINT operation_pkey PRIMARY KEY (operation_ref);
ALTER TABLE ONLY kb_control.operation
    ADD CONSTRAINT operation_space_ref_operation_ref_key UNIQUE (space_ref, operation_ref);
CREATE INDEX operation_space_unfinished_lookup_v1 ON kb_control.operation (space_ref,operation_ref)
    WHERE state IN ('accepted','running','result_unknown');
CREATE INDEX operation_import_retry_previous_lookup_v1
    ON kb_control.operation (space_ref,import_retry_previous_operation_ref)
    WHERE import_retry_previous_operation_ref IS NOT NULL;
CREATE TRIGGER operation_import_retry_identity_immutable BEFORE UPDATE OF import_retry_previous_operation_ref ON kb_control.operation FOR EACH ROW EXECUTE FUNCTION kb_control.require_import_retry_identity_immutable_v1();
CREATE TRIGGER preserve_build_request_identity_v1 BEFORE INSERT OR UPDATE ON kb_control.operation FOR EACH ROW EXECUTE FUNCTION kb_control.preserve_build_request_identity_v1();
ALTER TABLE ONLY kb_control.operation
    ADD CONSTRAINT operation_import_retry_previous_fk FOREIGN KEY (space_ref, import_retry_previous_operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref) ON DELETE RESTRICT;
ALTER TABLE ONLY kb_control.operation
    ADD CONSTRAINT operation_space_fk FOREIGN KEY (space_ref) REFERENCES kb_control.space_registry(space_ref) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE kb_control.operation ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_control.operation USING (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
```

</details>

### `kb_control.outbox`

与业务受理同事务建立的一次性外部任务。领取遵守任务依赖和尝试身份，副作用须经独立观察后完成；JSON 参数不保存秘密，访问发布另保存规范原字节。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_control.outbox
    ADD CONSTRAINT outbox_pkey PRIMARY KEY (outbox_ref);
ALTER TABLE ONLY kb_control.outbox
    ADD CONSTRAINT outbox_space_ref_outbox_ref_key UNIQUE (space_ref, outbox_ref);
CREATE UNIQUE INDEX outbox_backup_stage_once_per_operation ON kb_control.outbox USING btree (operation_ref, task_type) WHERE (task_type = ANY (ARRAY['kb-postgres-backup-once'::text, 'kb-qdrant-snapshot-once'::text, 'kb-backup-once'::text, 'kb-backup-retention-once'::text]));
CREATE UNIQUE INDEX outbox_deletion_obligation_once ON kb_control.outbox USING btree (((payload ->> 'obligation_ref'::text))) WHERE (task_type = 'kb-deletion-once'::text);
CREATE INDEX outbox_operation_status_lookup_v1 ON kb_control.outbox USING btree (operation_ref, outbox_ref);
CREATE INDEX outbox_space_unfinished_lookup_v1 ON kb_control.outbox (space_ref,operation_ref,next_attempt_at)
    INCLUDE(state) WHERE state<>'succeeded';
CREATE UNIQUE INDEX outbox_release_evaluation_once_per_operation ON kb_control.outbox USING btree (operation_ref, task_type) WHERE (task_type = 'kb-release-evaluation-once'::text);
CREATE UNIQUE INDEX outbox_restore_stage_once_per_operation ON kb_control.outbox USING btree (operation_ref, task_type) WHERE (task_type = ANY (ARRAY['kb-restic-restore-once'::text, 'kb-postgres-restore-verify-once'::text, 'kb-qdrant-restore-verify-once'::text, 'kb-recovery-verify-once'::text]));
CREATE UNIQUE INDEX outbox_scheduled_backup_verify_trigger_slot_backup_set ON kb_control.outbox USING btree (((payload #>> '{server_context,trigger_code}'::text[])), ((payload #>> '{server_context,schedule_slot_utc}'::text[])), ((payload #>> '{server_context,backup_set_ref}'::text[]))) WHERE ((task_type = 'kb-restic-restore-once'::text) AND ((payload #>> '{server_context,trigger_code}'::text[]) = 'weekly_latest_complete_backup_verification'::text) AND ((payload #>> '{server_context,schedule_slot_utc}'::text[]) IS NOT NULL) AND ((payload #>> '{server_context,backup_set_ref}'::text[]) IS NOT NULL));
ALTER TABLE ONLY kb_control.outbox
    ADD CONSTRAINT outbox_operation_ref_fkey FOREIGN KEY (operation_ref) REFERENCES kb_control.operation(operation_ref);
ALTER TABLE ONLY kb_control.outbox
    ADD CONSTRAINT outbox_space_ref_operation_ref_fkey FOREIGN KEY (space_ref, operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE kb_control.outbox ENABLE ROW LEVEL SECURITY;
CREATE POLICY space_isolation_v1 ON kb_control.outbox USING (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
```

</details>

### `kb_control.processing_stage`

真实导入和构建阶段历史；在对应业务事务边界写入，心跳不代替阶段完成，不存正文或秘密。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
```

</details>

### `kb_control.publication_action`

人工发布动作幂等账本；绑定原修订、请求、当前操作者，不能替换后台原发起人。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE kb_control.publication_action ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.publication_action FORCE ROW LEVEL SECURITY;
CREATE POLICY publication_action_owner ON kb_control.publication_action TO kb_control_owner USING (true) WITH CHECK (true);
```

</details>

### `kb_control.publication_confirmation`

历次发布确认的不可变快照及责任来源。人工重新确认增加修订，保留此前的范围和依据。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE kb_control.publication_confirmation (
    publication_ref uuid NOT NULL REFERENCES kb_control.space_publication(publication_ref),
    revision integer NOT NULL CHECK (revision>0),
    snapshot jsonb NOT NULL,
    actor jsonb NOT NULL,
    confirmed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(publication_ref,revision)
);
ALTER TABLE kb_control.publication_confirmation ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.publication_confirmation FORCE ROW LEVEL SECURITY;
CREATE POLICY publication_confirmation_owner ON kb_control.publication_confirmation TO kb_control_owner USING (true) WITH CHECK (true);
```

</details>

### `kb_control.publication_confirmation_exception`

每次发布确认固定的版本例外副本；后续草稿编辑不能改变已确认条款。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE kb_control.publication_confirmation_exception ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.publication_confirmation_exception FORCE ROW LEVEL SECURITY;
CREATE POLICY publication_confirmation_exception_owner ON kb_control.publication_confirmation_exception TO kb_control_owner
    USING (true) WITH CHECK (true);
```

</details>

### `kb_control.publication_draft`

按知识空间、身份源、账户和组织保存的版本选择草稿；保存不受理使用确认或构建。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE kb_control.publication_draft ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.publication_draft FORCE ROW LEVEL SECURITY;
CREATE POLICY publication_draft_owner ON kb_control.publication_draft TO kb_control_owner USING (true) WITH CHECK (true);
```

</details>

### `kb_control.publication_draft_exception`

按空间、操作者和来源版本分别保存使用例外，与草稿修订原子更新。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE kb_control.publication_draft_exception ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.publication_draft_exception FORCE ROW LEVEL SECURITY;
CREATE POLICY publication_draft_exception_owner ON kb_control.publication_draft_exception TO kb_control_owner
    USING (true) WITH CHECK (true);
```

</details>

### `kb_control.publication_policy`

按空间追加的二次确认策略历史；已受理发布使用首次确认时的策略。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
CREATE TABLE kb_control.publication_policy (
    space_ref uuid NOT NULL REFERENCES kb_control.space_registry(space_ref),
    revision bigint NOT NULL CHECK (revision>0),
    require_second_confirmation boolean NOT NULL,
    actor jsonb NOT NULL,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(space_ref,revision)
);
ALTER TABLE kb_control.publication_policy ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.publication_policy FORCE ROW LEVEL SECURITY;
CREATE POLICY publication_policy_owner ON kb_control.publication_policy TO kb_control_owner USING (true) WITH CHECK (true);
```

</details>

### `kb_control.publication_step`

发布步骤与原控制操作的固定关联；受理前保存规范请求及摘要，崩溃后复用原身份。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE kb_control.publication_step ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.publication_step FORCE ROW LEVEL SECURITY;
CREATE POLICY publication_step_owner ON kb_control.publication_step TO kb_control_owner USING (true) WITH CHECK (true);
```

</details>

### `kb_control.recovery_check`

受控恢复验证的结果记录，绑定备份集合、实际应用的空间清单和结果摘要。verification_only 不表示所需业务数据完整，只有 verified 才满足完整性条件。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_control.recovery_check
    ADD CONSTRAINT recovery_check_pkey PRIMARY KEY (recovery_check_ref);
ALTER TABLE ONLY kb_control.recovery_check
    ADD CONSTRAINT recovery_check_backup_set_ref_fkey FOREIGN KEY (backup_set_ref) REFERENCES kb_control.backup_set(backup_set_ref);
ALTER TABLE ONLY kb_control.recovery_check
    ADD CONSTRAINT recovery_check_created_operation_ref_fkey FOREIGN KEY (created_operation_ref) REFERENCES kb_control.operation(operation_ref);
```

</details>

### `kb_control.space_publication`

整空间发布流程，持久保存固定范围、执行阶段、软停止、候选、修订及领取租约。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE kb_control.space_publication ENABLE ROW LEVEL SECURITY;
ALTER TABLE kb_control.space_publication FORCE ROW LEVEL SECURITY;
CREATE POLICY space_publication_owner ON kb_control.space_publication TO kb_control_owner USING (true) WITH CHECK (true);
```

</details>

### `kb_control.space_registry`

知识空间的唯一受众、组织与场景映射及当前访问修订。待决访问变化与现行状态分开保存，关闭状态、活动版本和用途规则由受控命令推进。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

<details>
<summary>查看安装定义与关联约束</summary>

```sql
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
ALTER TABLE ONLY kb_control.space_registry
    ADD CONSTRAINT space_registry_created_operation_ref_key UNIQUE (created_operation_ref);
ALTER TABLE ONLY kb_control.space_registry
    ADD CONSTRAINT space_registry_pkey PRIMARY KEY (space_ref);
CREATE UNIQUE INDEX space_active_private_mapping_unique ON kb_control.space_registry USING btree (organization_context_ref, use_context) WHERE ((audience_kind = 'organization_private'::text) AND (state = ANY (ARRAY['active'::text, 'closing'::text])));
CREATE UNIQUE INDEX space_active_public_mapping_unique ON kb_control.space_registry USING btree (use_context) WHERE ((audience_kind = 'platform_public'::text) AND (state = ANY (ARRAY['active'::text, 'closing'::text])));
ALTER TABLE ONLY kb_control.space_registry
    ADD CONSTRAINT space_active_version_same_space_fk FOREIGN KEY (space_ref, active_knowledge_version_ref) REFERENCES kb_control.knowledge_version(space_ref, knowledge_version_ref) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY kb_control.space_registry
    ADD CONSTRAINT space_created_operation_same_space_fk FOREIGN KEY (space_ref, created_operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY kb_control.space_registry
    ADD CONSTRAINT space_predecessor_fk FOREIGN KEY (predecessor_space_ref) REFERENCES kb_control.space_registry(space_ref);
CREATE POLICY space_isolation_v1 ON kb_control.space_registry USING (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END)))) WITH CHECK (((CURRENT_USER = 'kb_control_owner'::name) OR (space_ref =
(SELECT CASE
    WHEN (current_setting('kb_control.space_ref'::text, true) ~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'::text) THEN (current_setting('kb_control.space_ref'::text, true))::uuid
    ELSE NULL::uuid
END))));
ALTER TABLE kb_control.space_registry ENABLE ROW LEVEL SECURITY;
```

</details>

## 字段

### `kb_catalog.backup_source_members_v1.record`

所属 record_kind 的固定 JSON 元数据投影，由当前底层关系生成；不是原始规范字节，也不包含外部内容文件正文。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.backup_source_members_v1.record_kind`

固定联合视图中本条记录的业务类别；决定 record 的字段投影，不接受调用者自由指定类别。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.backup_source_members_v1.record_ref`

本条业务记录在所属类别中的文本引用；复合身份按视图定义组成，须与空间及 record_kind 联合解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.backup_source_members_v1.space_ref`

本投影记录所属知识空间；由底层关系提供，并受当前事务空间上下文过滤。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.canonical_document.canonical_digest`

规范文档身份对象去掉自身 canonical_document_digest 后的规范 JSON 字节 SHA-256，保存为 32 字节；覆盖文档引用、模式、文本摘要及字节数、定位图、解析结果、安全结果、原始来源和结构摘要。文本正文的摘要另存于 content_object_ref。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[docling_candidate.py](../../src/knowledge_base/adapters/document_processing/docling_candidate.py)；[11_catalog_import_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/11_catalog_import_completion.sql)。

### `kb_catalog.canonical_document.canonical_document_ref`

规范文档引用；UUIDv7。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.canonical_document.content_object_ref`

内容对象引用；同空间对象存储。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.canonical_document.created_at`

创建时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.canonical_document.document_parse_result_ref`

解析结果引用；同空间复合外键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.canonical_document.size_bytes`

规范正文 UTF-8 字节数，取自导入结果的 canonical_text_bytes，必须大于 0；构建提交用它核验该文档证据单元的结束字节位置没有越界。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[11_catalog_import_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/11_catalog_import_completion.sql)。

### `kb_catalog.canonical_document.source_version_ref`

来源版本引用；同空间复合外键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.canonical_document.space_ref`

空间引用；与文档引用组成主键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.canonical_document.structural_inventory_digest`

CanonicalStructureV1 规范 JSON 字节的 32 字节 SHA-256；内容包括 source_units 和 nodes，用于绑定完整结构盘点，不仅是结构计数。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[docling_candidate.py](../../src/knowledge_base/adapters/document_processing/docling_candidate.py)；[11_catalog_import_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/11_catalog_import_completion.sql)。

### `kb_catalog.document_parse_result.created_at`

创建时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.document_parse_result.document_parse_result_ref`

解析结果引用；UUIDv7。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.document_parse_result.input_inventory_digest`

解析输入清单规范 JSON 的 32 字节 SHA-256；绑定 container_inventory_digest、input_digest、media_type、probe_inventory_digest 和 source_object_ref。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[docling_candidate.py](../../src/knowledge_base/adapters/document_processing/docling_candidate.py)；[11_catalog_import_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/11_catalog_import_completion.sql)。

### `kb_catalog.document_parse_result.locator_rebuild_failure_count`

定位符重建失败数；非负。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.document_parse_result.output_inventory_digest`

解析输出清单规范 JSON 的 32 字节 SHA-256；绑定 material_candidates 和 member_inventory 中规范文本、结构、定位图的内容身份；没有输出清单时允许为空。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[docling_candidate.py](../../src/knowledge_base/adapters/document_processing/docling_candidate.py)；[11_catalog_import_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/11_catalog_import_completion.sql)。

### `kb_catalog.document_parse_result.parser_identity`

解析结果提供的解析器 JSON 声明。导入完成入口要求且仅接受 artifact_digest、coverage_contract 两个字段，分别为规范 SHA-256 文本和 text_and_media/v2。数据库字段允许 NULL；目录查询保留缺失状态，不以当前运行配置推断解析器身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[docling_candidate.py](../../src/knowledge_base/adapters/document_processing/docling_candidate.py)；[11_catalog_import_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/11_catalog_import_completion.sql)。

### `kb_catalog.document_parse_result.parser_identity_digest`

导入完成时对 parser_identity 的 PostgreSQL JSONB 文本表示转 UTF-8 后计算的 32 字节 SHA-256；绑定完整解析器声明，不等同于声明内单个 artifact_digest。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[docling_candidate.py](../../src/knowledge_base/adapters/document_processing/docling_candidate.py)；[11_catalog_import_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/11_catalog_import_completion.sql)。

### `kb_catalog.document_parse_result.resource_usage`

解析器完成输出后记录的资源 JSON：cpu_time_ms、elapsed_ms 以毫秒计，output_bytes、peak_rss_bytes、peak_temp_bytes 以字节计；写入前校验非负整数及输出大小一致性。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[docling_candidate.py](../../src/knowledge_base/adapters/document_processing/docling_candidate.py)；[11_catalog_import_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/11_catalog_import_completion.sql)。

### `kb_catalog.document_parse_result.source_object_ref`

来源对象引用；同空间复合外键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.document_parse_result.space_ref`

空间引用；与结果引用组成主键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.document_parse_result.state`

解析状态；complete/complete_with_known_limitations/incomplete/unverifiable。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.document_parse_result.structure_counts`

导入完成时从解析结果提取的结构覆盖 JSON，固定包含 page_counts、part_counts、block_counts、table_counts、media_counts 五组计数；供结构完整性与定位重建审查使用。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[docling_candidate.py](../../src/knowledge_base/adapters/document_processing/docling_candidate.py)；[11_catalog_import_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/11_catalog_import_completion.sql)。

### `kb_catalog.document_parse_result.termination_code`

结束原因码；固定列表。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.attempt_ref`

构建尝试引用；与空间、知识版本共同绑定本次构建尝试。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.content_digest`

证据单元正文原始 UTF-8 字节的 32 字节 SHA-256；content_object_ref 为其 sha256: 十六进制表示，正文发布及回读必须核验同一字节身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[vector_index_attempt.py](../../src/knowledge_base/application/build/vector_index_attempt.py)；[qdrant_build_writer.py](../../src/knowledge_base/adapters/build/qdrant_build_writer.py)；[build_inventory.py](../../src/knowledge_base/domain/build/build_inventory.py)。

### `kb_catalog.evidence_unit.content_object_ref`

正文对象引用；同空间对象存储。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.created_at`

创建时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.end_byte_exclusive`

结束字节位置；大于起点，绑定该证据的原文范围。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.end_token_exclusive`

结束令牌位置；大于起点；与起点之差等于 token_count。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.evidence_unit_ref`

证据单元引用；UUIDv7。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.knowledge_version_ref`

知识版本引用；同空间复合外键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.material_ref`

材料引用；同空间复合外键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.parent_stable_locator_ref`

父稳定定位符；非空且无控制字符；定位原规范材料中的父范围。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.parent_unit_ref`

父单元引用；同空间、知识版本、尝试及材料复合外键，不得成环。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.point_write_digest`

qdrant_evidence_point_write_v2 固定二进制投影的 32 字节 SHA-256；包含点/材料/来源 UUID、单元/稠密输入/词法输入/关系摘要、稠密 float32 字节与词法模型选项摘要。集合说明 metadata 不参与计算。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[vector_index_attempt.py](../../src/knowledge_base/application/build/vector_index_attempt.py)；[qdrant_build_writer.py](../../src/knowledge_base/adapters/build/qdrant_build_writer.py)；[build_inventory.py](../../src/knowledge_base/domain/build/build_inventory.py)。

### `kb_catalog.evidence_unit.required_relations_digest`

SHA-256 固定域分隔字节、单元 build_input_digest 与 material_ref UUID 字节的组合，保存为 32 字节；绑定本单元的构建及材料关系，由两路点投影共同核验。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[vector_index_attempt.py](../../src/knowledge_base/application/build/vector_index_attempt.py)；[qdrant_build_writer.py](../../src/knowledge_base/adapters/build/qdrant_build_writer.py)；[build_inventory.py](../../src/knowledge_base/domain/build/build_inventory.py)。

### `kb_catalog.evidence_unit.retrieval_input_digest`

当前双路检索共用的完整输入文本 UTF-8 字节 SHA-256，保存为 32 字节；表格使用投影检索文本，表格片段使用片段检索文本，其余使用单元正文；不包含查询前缀、模型参数或向量值。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[vector_index_attempt.py](../../src/knowledge_base/application/build/vector_index_attempt.py)；[qdrant_build_writer.py](../../src/knowledge_base/adapters/build/qdrant_build_writer.py)；[build_inventory.py](../../src/knowledge_base/domain/build/build_inventory.py)。

### `kb_catalog.evidence_unit.space_ref`

空间引用；与证据单元引用组成主键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.stable_locator_ref`

稳定定位符引用；在同空间、知识版本、尝试及材料内唯一。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.start_byte`

起始字节位置；非负，原文 UTF-8 字节窗口左闭右开。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.start_token`

起始令牌位置；非负，窗口左闭右开。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.token_count`

令牌数量；正数且不超过分块上限。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.unit_identity_digest`

knowledge_evidence_unit_identity_v3 固定二进制投影的 32 字节 SHA-256；绑定版本、尝试、材料、父单元、序号、类别及定位、token/字节范围、正文引用及摘要、必需关系摘要和 token 数；同空间唯一。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[vector_index_attempt.py](../../src/knowledge_base/application/build/vector_index_attempt.py)；[qdrant_build_writer.py](../../src/knowledge_base/adapters/build/qdrant_build_writer.py)；[build_inventory.py](../../src/knowledge_base/domain/build/build_inventory.py)。

### `kb_catalog.evidence_unit.unit_kind`

单元种类；运行时固定列表。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.unit_ordinal`

单元顺序；非负；表示本次构建中的单元位置。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_evidence_member.attempt_ref`

本成员所属的候选构建。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_evidence_member.build_input_digest`

本次构建固定的完整输入摘要，用于派生本发布的证据关系。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_evidence_member.file_review_digest`

冻结的单文件来源治理投影按 PostgreSQL JSONB 文本 UTF-8 字节计算的 SHA-256。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_evidence_member.knowledge_version_ref`

本成员所属的发布版本。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_evidence_member.origin_attempt_ref`

实际保存此文件物理点与分段的尝试。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_evidence_member.origin_version_ref`

实际保存此文件证据包的首次封存版本。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_evidence_member.source_version_ref`

冻结采用的来源版本。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_evidence_member.space_ref`

文件证据包所属的知识空间。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_point_receipt.attempt_ref`

本次发布的构建尝试。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_point_receipt.knowledge_version_ref`

本次发布版本。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_point_receipt.origin_point_ref`

被复制的原文件证据单元引用。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_point_receipt.point_write_digest`

原样复制向量并绑定本发布引用后的实写点摘要。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_point_receipt.source_version_ref`

已采用的来源版本。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_point_receipt.space_ref`

回执所属知识空间。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.freshness_snapshot.access_revision`

访问修订号；与快照形成时的空间值一致。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.freshness_snapshot.evaluated_at`

判断时间；数据库 UTC。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.freshness_snapshot.freshness_policy_digest`

固定 FRESHNESS_POLICY_V1 规则规范 JSON 的 32 字节 SHA-256；解释本快照采用的时效判定政策，规则变化不能沿用旧摘要。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[source_freshness.py](../../src/knowledge_base/domain/query/source_freshness.py)。

### `kb_catalog.freshness_snapshot.freshness_snapshot_ref`

资料时效快照引用；UUIDv7。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.freshness_snapshot.knowledge_version_ref`

知识版本引用；同空间复合外键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.freshness_snapshot.snapshot_digest`

完整资料时效快照规范 JSON 的 32 字节 SHA-256；绑定空间、知识版本、快照引用、access_revision、来源全集及条目、取代关系、规则摘要、evaluated_at 与 valid_through。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[source_freshness.py](../../src/knowledge_base/domain/query/source_freshness.py)。

### `kb_catalog.freshness_snapshot.source_items`

按来源及版本排序的 JSON 数组；每项保存 source_ref、source_version_ref、access_state、currentness、conflict_group_ref、business_effective_at、business_timezone、rights_effective_at、rights_expires_at，用于按快照解释资料现行性与授权时限。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[source_freshness.py](../../src/knowledge_base/domain/query/source_freshness.py)。

### `kb_catalog.freshness_snapshot.source_version_universe_digest`

带 schema_version、space_ref、knowledge_version_ref 的来源全集规范 JSON SHA-256；source_versions 按来源及版本排序，覆盖版本全部来源而非只覆盖本次命中的片段。保存为 32 字节。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[source_freshness.py](../../src/knowledge_base/domain/query/source_freshness.py)。

### `kb_catalog.freshness_snapshot.space_ref`

空间引用；与快照引用组成主键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.freshness_snapshot.supersession_digest`

来源状态与取代声明规范 JSON 的 32 字节 SHA-256；包含空间/知识版本、各来源当前版本/currentness/access_state/conflict_group_ref，以及排序后的 lineage_declarations。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[source_freshness.py](../../src/knowledge_base/domain/query/source_freshness.py)。

### `kb_catalog.freshness_snapshot.valid_through`

已选来源中最早的有限权利截止；全部长期有效时为空。有限截止约束构建提交和版本启用；启用后逐项核对来源及 ACL。时刻由业务事务写入，按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.identifier_alias.alias_ref`

别名引用；UUIDv7。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.identifier_alias.created_at`

创建时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.identifier_alias.extraction_rule_ref`

提取规则引用；固定规则。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.identifier_alias.identifier_type`

标识符类型；运行时固定列表。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.identifier_alias.material_ref`

材料引用；同空间复合外键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.identifier_alias.normalized_value`

规范化值；非空、无控制字符。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.identifier_alias.source_version_ref`

来源版本引用；同空间复合外键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.identifier_alias.space_ref`

空间引用；与别名引用组成主键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.import_package.created_at`

创建时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.finished_at`

完成时间；仅结束状态非空。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.import_package_ref`

导入包引用；UUIDv7。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.manifest_canonical_bytes`

清单规范字节；RFC 8785 完整清单原字节。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.manifest_digest`

清单摘要；对规范字节求 SHA-256；同空间唯一。保存为 32 字节 SHA-256；写入与回读受所属命令的绑定校验。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.object_count`

对象数量；1 至 1000。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.processing_claim_expires_at`

处理占用截止时间；仅 processing 非空；数据库 UTC。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.processing_claim_ref`

处理占用引用；仅 processing 非空；UUIDv7。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.processing_last_heartbeat_at`

最近心跳时间；仅 processing 非空；数据库 UTC。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.processing_operation_ref`

当前处理操作引用；仅 processing 非空；同空间操作外键。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.processing_revision`

处理修订号；正整数；每次领取、心跳、阶段或状态变化都递增一。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.processing_stage`

导入正在执行的处理步骤，覆盖身份核验、原件扫描、解析、内容扫描和目录提交。仅 state 为 processing 时非空，结束处理后清空；允许值与推进顺序分别由同表 processing_stage 约束和 advance_import_package_processing 定义。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)；[import_catalog.py · PostgresImportCatalog](../../src/knowledge_base/adapters/postgres/import_catalog.py#L61)。

### `kb_catalog.import_package.producer_identity_source`

生产者认证来源；workbench；与清单完全一致。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.producer_ref`

生产者引用；来自清单。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.space_ref`

空间引用；与导入包引用组成主键。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.state`

处理状态；processing/accepted/rejected/failed_retryable/failed_terminal/canceled。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.terminal_failure_codes`

结束失败代码；processing 为空；accepted 为空数组；其余结束状态为非空排序去重数组。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.terminal_operation_ref`

结束操作引用；仅结束状态非空；指向结束本次处理的同空间操作。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.total_size_bytes`

总字节数；对象字节数之和不超过 8 GiB，即 8589934592 字节。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.malware_scan_result.input_digest`

本次扫描输入原始字节的 32 字节 SHA-256；raw 阶段绑定原文件，canonical 阶段绑定规范文本。导入完成时必须与对应源对象或规范文本身份一致。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[content_task_broker.py](../../src/knowledge_base/adapters/execution/content_task_broker.py)；[11_catalog_import_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/11_catalog_import_completion.sql)。

### `kb_catalog.malware_scan_result.malware_scan_result_ref`

扫描结果引用；UUIDv7。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.malware_scan_result.result_code`

结果代码；非 clean 时必填。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.malware_scan_result.scan_stage`

扫描阶段；raw/canonical。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.malware_scan_result.scanned_at`

扫描时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.malware_scan_result.scanner_identity_digest`

导入完成时保存扫描回执的 malware_signature_operation_identity_digest，转换为 32 字节；这是已验证的本次病毒特征操作身份，不能误解为回执中单独的 scanner_identity_digest。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[content_task_broker.py](../../src/knowledge_base/adapters/execution/content_task_broker.py)；[11_catalog_import_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/11_catalog_import_completion.sql)。

### `kb_catalog.malware_scan_result.source_object_ref`

来源对象引用；同空间复合外键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.malware_scan_result.space_ref`

空间引用；与结果引用组成主键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.malware_scan_result.state`

扫描状态；clean/detected/error/timeout/unknown。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.material.canonical_document_ref`

规范文档引用；同空间复合外键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.material.content_digest`

材料候选所指规范文档范围正文的 32 字节 SHA-256，由实际材料提取结果给出；不是包含治理元数据的整个材料对象摘要。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[docling_candidate.py](../../src/knowledge_base/adapters/document_processing/docling_candidate.py)；[11_catalog_import_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/11_catalog_import_completion.sql)。

### `kb_catalog.material.created_at`

创建时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.material.derivation_digest`

材料身份对象去掉自身 material_digest 后的规范 JSON 字节 SHA-256，保存为 32 字节；覆盖 ACL 引用、业务时间及时区、规范文档、分类、正文摘要、材料类别/引用、父定位和来源版本。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[docling_candidate.py](../../src/knowledge_base/adapters/document_processing/docling_candidate.py)；[11_catalog_import_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/11_catalog_import_completion.sql)。

### `kb_catalog.material.material_kind`

材料种类；运行时固定列表。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.material.material_ref`

材料引用；UUIDv7。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.material.metadata`

由导入结果构造的固定 JSON 投影：parent_locator、classification_ref、business_effective_at、business_timezone；保留材料结构定位、密级与业务时间，禁止作为自由字段扩展容器。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[docling_candidate.py](../../src/knowledge_base/adapters/document_processing/docling_candidate.py)；[11_catalog_import_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/11_catalog_import_completion.sql)。

### `kb_catalog.material.source_version_ref`

来源版本引用；同空间复合外键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.material.space_ref`

空间引用；与材料引用组成主键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.material.stable_locator_ref`

稳定定位符引用；同文档唯一且可重建。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.material_acl_binding.acl_policy_ref`

访问规则引用；同空间复合外键。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.material_acl_binding.acl_policy_version`

访问规则版本；与规则引用一起指向同空间不可修改规则。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.material_acl_binding.effective_access_revision`

生效访问修订号；对应访问变更记录。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.material_acl_binding.material_ref`

材料引用；同空间复合外键。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.material_acl_binding.space_ref`

空间引用；与材料引用组成主键。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.material_acl_binding.updated_at`

更新时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.material_acl_binding.updated_operation_ref`

更新操作引用；同空间操作外键。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.published_file_evidence_v1.attempt_ref`

采用该文件的发布构建尝试，投影 file_evidence_member.attempt_ref；与知识版本和空间共同限定这次发布，可不同于保存原分段的构建尝试。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.content_digest`

投影原 evidence_unit.content_digest，即分段正文 UTF-8 原字节的 32 字节 SHA-256；正文回读与 content_object_ref 核验同一字节身份，文件复用不重算正文。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.content_object_ref`

投影原 evidence_unit.content_object_ref，定位同空间内容存储中的分段正文；值为 content_digest 的 sha256: 小写十六进制表示。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.created_at`

投影原 evidence_unit.created_at，表示分段登记的数据库时刻；再次采用文件时保持原值，不表示当前发布或文件成员的创建时刻。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.end_byte_exclusive`

投影原 evidence_unit.end_byte_exclusive，表示分段在规范正文 UTF-8 字节中的右开终点；大于 start_byte，重新采用文件时保持原范围。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.end_token_exclusive`

投影原 evidence_unit.end_token_exclusive，表示原分段 token 窗口的右开终点；大于 start_token，两者之差等于 token_count。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.evidence_unit_ref`

本发布中的公开证据身份。成员采用本构建分段时保留原 evidence_unit.evidence_unit_ref；采用其他构建的文件时，由当前 attempt_ref、材料、单元序号和定位符派生 UUIDv7。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.knowledge_version_ref`

包含该文件的发布版本，直接投影 file_evidence_member.knowledge_version_ref；原分段所属版本由文件成员的 origin_version_ref 记录。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.material_ref`

投影原 evidence_unit.material_ref，表示分段所属材料；材料通过 source_version_ref 与已采用的文件成员关联。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.origin_point_ref`

投影原 evidence_unit.evidence_unit_ref，用于定位实际保存的分段及其复制点回执；公开 evidence_unit_ref 可随发布构建重新派生。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.parent_stable_locator_ref`

投影原 evidence_unit.parent_stable_locator_ref，定位规范材料中的父范围；值非空且不含控制字符，重新采用文件时保持原值。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.parent_unit_ref`

本发布内的父证据身份，可为空。成员采用本构建分段时保留原 evidence_unit.parent_unit_ref；采用其他构建的文件时，按当前尝试及原父单元的材料、序号和定位符重新派生。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.point_write_digest`

本发布集合中点写入的 32 字节 SHA-256，采用 qdrant_evidence_point_write_v2，绑定点、材料、来源身份及单元、稠密输入、词法输入、关系摘要、稠密 float32 字节和词法模型选项摘要。成员采用本构建分段时取原 evidence_unit.point_write_digest；复用文件时取 file_point_receipt.point_write_digest，尚无匹配回执时为空。集合说明 metadata 不参与摘要。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.required_relations_digest`

本发布的材料关联身份，保存为 32 字节。成员采用本构建分段时取原 evidence_unit.required_relations_digest；复用文件时，对固定域分隔字节、file_evidence_member.build_input_digest 和原 material_ref 的 UUID 字节计算 SHA-256。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.retrieval_input_digest`

投影原 evidence_unit.retrieval_input_digest，即双路检索共用输入文本 UTF-8 字节的 32 字节 SHA-256；表格及表格片段使用各自检索文本，其余使用单元正文。查询前缀、模型参数和向量值不参与摘要，重新采用文件时保持原值。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.source_version_ref`

直接投影 file_evidence_member.source_version_ref，表示该发布采用的文件来源版本；材料与原分段按此来源版本关联。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.space_ref`

投影 file_evidence_member.space_ref，表示成员所属知识空间；成员、材料和原证据的连接均限定同一空间。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.stable_locator_ref`

投影原 evidence_unit.stable_locator_ref，表示规范材料中的稳定定位；再次采用文件时保持原定位，并用它派生本发布的公开证据身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.start_byte`

投影原 evidence_unit.start_byte，表示分段在规范正文 UTF-8 字节中的非负起点；与 end_byte_exclusive 组成左闭右开区间。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.start_token`

投影原 evidence_unit.start_token，表示原分段 token 窗口的非负起点；与 end_token_exclusive 组成左闭右开区间。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.token_count`

投影原 evidence_unit.token_count，保留原分段的正整数 token 数，等于 end_token_exclusive 与 start_token 之差；构建写入按分块契约核验上限。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.unit_identity_digest`

本发布的 32 字节单元身份摘要。成员采用本构建分段时取原 evidence_unit.unit_identity_digest；复用文件时按 knowledge_evidence_unit_identity_v3 重算，绑定发布版本、尝试、材料、父单元、序号、类别、定位、token 与字节范围、正文引用及摘要、关系摘要和 token 数。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.unit_kind`

投影原 evidence_unit.unit_kind，按证据单元契约解释片段类别；再次采用文件时保持原类别。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1.unit_ordinal`

投影原 evidence_unit.unit_ordinal，表示原构建中同一材料内的非负单元序号；重新采用时保留原序号，并用它派生本发布的公开证据身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.query_document_directory_v1.record`

所属 record_kind 的固定 JSON 元数据投影，由当前底层关系生成；不是原始规范字节，也不包含外部内容文件正文。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[evaluation_analysis.py](../../src/knowledge_base/adapters/postgres/evaluation_analysis.py)。

### `kb_catalog.query_document_directory_v1.record_kind`

固定联合视图中本条记录的业务类别；决定 record 的字段投影，不接受调用者自由指定类别。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[evaluation_analysis.py](../../src/knowledge_base/adapters/postgres/evaluation_analysis.py)。

### `kb_catalog.query_document_directory_v1.record_ref`

本条业务记录在所属类别中的文本引用；复合身份按视图定义组成，须与空间及 record_kind 联合解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[evaluation_analysis.py](../../src/knowledge_base/adapters/postgres/evaluation_analysis.py)。

### `kb_catalog.query_document_directory_v1.space_ref`

本投影记录所属知识空间；由底层关系提供，并受当前事务空间上下文过滤。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[evaluation_analysis.py](../../src/knowledge_base/adapters/postgres/evaluation_analysis.py)。

### `kb_catalog.query_evidence_metadata_v1.record`

所属 record_kind 的固定 JSON 元数据投影，由当前底层关系生成；不是原始规范字节，也不包含外部内容文件正文。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[preview.py](../../src/knowledge_base/adapters/postgres/preview.py)。

### `kb_catalog.query_evidence_metadata_v1.record_kind`

固定联合视图中本条记录的业务类别；决定 record 的字段投影，不接受调用者自由指定类别。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[preview.py](../../src/knowledge_base/adapters/postgres/preview.py)。

### `kb_catalog.query_evidence_metadata_v1.record_ref`

本条业务记录在所属类别中的文本引用；复合身份按视图定义组成，须与空间及 record_kind 联合解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[preview.py](../../src/knowledge_base/adapters/postgres/preview.py)。

### `kb_catalog.query_evidence_metadata_v1.space_ref`

本投影记录所属知识空间；由底层关系提供，并受当前事务空间上下文过滤。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[preview.py](../../src/knowledge_base/adapters/postgres/preview.py)。

### `kb_catalog.query_file_evidence_v1.attempt_ref`

生成公开单元身份的发布尝试。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[query.py](../../src/knowledge_base/adapters/postgres/query.py)；[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_catalog.query_file_evidence_v1.evidence_unit_ref`

此发布代际内用于定位原证据的单元身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[query.py](../../src/knowledge_base/adapters/postgres/query.py)；[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_catalog.query_file_evidence_v1.knowledge_version_ref`

包含该证据的发布版本，与尝试和空间共同限定原文读取。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[query.py](../../src/knowledge_base/adapters/postgres/query.py)；[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_catalog.query_file_evidence_v1.material_ref`

该证据片段所属的规范材料。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[query.py](../../src/knowledge_base/adapters/postgres/query.py)；[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_catalog.query_file_evidence_v1.record`

公开证据的完整摘要、来源与字节定位，供查询和历史授权原样核对。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[query.py](../../src/knowledge_base/adapters/postgres/query.py)；[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_catalog.query_file_evidence_v1.record_kind`

当前记录的固定种类 evidence_unit。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[query.py](../../src/knowledge_base/adapters/postgres/query.py)；[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_catalog.query_file_evidence_v1.record_ref`

公开证据单元身份的文本表示，与既有目录交换格式一致。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[query.py](../../src/knowledge_base/adapters/postgres/query.py)；[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_catalog.query_file_evidence_v1.space_ref`

当前事务已经选择的知识空间。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[query.py](../../src/knowledge_base/adapters/postgres/query.py)；[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_catalog.query_retrieval_metadata_v1.record`

所属 record_kind 的固定 JSON 元数据投影，由当前底层关系生成；不是原始规范字节，也不包含外部内容文件正文。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[evaluation_analysis.py](../../src/knowledge_base/adapters/postgres/evaluation_analysis.py)。

### `kb_catalog.query_retrieval_metadata_v1.record_kind`

固定联合视图中本条记录的业务类别；决定 record 的字段投影，不接受调用者自由指定类别。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[evaluation_analysis.py](../../src/knowledge_base/adapters/postgres/evaluation_analysis.py)。

### `kb_catalog.query_retrieval_metadata_v1.record_ref`

本条业务记录在所属类别中的文本引用；复合身份按视图定义组成，须与空间及 record_kind 联合解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[evaluation_analysis.py](../../src/knowledge_base/adapters/postgres/evaluation_analysis.py)。

### `kb_catalog.query_retrieval_metadata_v1.space_ref`

本投影记录所属知识空间；由底层关系提供，并受当前事务空间上下文过滤。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[evaluation_analysis.py](../../src/knowledge_base/adapters/postgres/evaluation_analysis.py)。

### `kb_catalog.retrieval_manifest.attempt_ref`

构建尝试引用；同空间复合外键；唯一。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.retrieval_manifest.collection_ref`

检索集合引用；必须等于构建尝试集合。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.retrieval_manifest.collection_schema_digest`

集合实际配置经固定投影规范化后的 32 字节 SHA-256；覆盖命名向量、稀疏向量及 payload 索引等冻结结构，集合说明 metadata 不参与结构或内容身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[finalization.py](../../src/knowledge_base/application/build/finalization.py)；[build_inventory.py](../../src/knowledge_base/domain/build/build_inventory.py)；[collection_schema.py](../../src/knowledge_base/adapters/qdrant/collection_schema.py)。

### `kb_catalog.retrieval_manifest.created_at`

创建时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.retrieval_manifest.evidence_unit_count`

证据单元数量；正数，必须等于 point_count 且映射完整。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.retrieval_manifest.index_finalization_record_digest`

索引最终化记录规范 JSON 的 32 字节 SHA-256；绑定预期点数/写入清单、PostgreSQL 证据清单、Qdrant 实际点数/清单及临时资源归零、写凭据失效负探测两项完成事实。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[finalization.py](../../src/knowledge_base/application/build/finalization.py)；[build_inventory.py](../../src/knowledge_base/domain/build/build_inventory.py)；[collection_schema.py](../../src/knowledge_base/adapters/qdrant/collection_schema.py)。

### `kb_catalog.retrieval_manifest.knowledge_version_ref`

知识版本引用；同空间复合外键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.retrieval_manifest.manifest_digest`

检索清单规范 JSON 的 32 字节 SHA-256；覆盖模式版本、空间/清单/尝试/知识版本、集合、点数和证据数、两类清单摘要、集合结构、最终化记录及不可检索片段声明；同空间唯一。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[finalization.py](../../src/knowledge_base/application/build/finalization.py)；[build_inventory.py](../../src/knowledge_base/domain/build/build_inventory.py)；[collection_schema.py](../../src/knowledge_base/adapters/qdrant/collection_schema.py)。

### `kb_catalog.retrieval_manifest.non_retrievable_segments`

本尝试经控制面原字节分词复核的完整规范降级清单；没有降级内容时仍保存明确的空清单。清单解释不可检索片段的范围及原因，不能用缺失字段表示“没有降级”。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.retrieval_manifest.point_count`

索引点数量；正数。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.retrieval_manifest.point_evidence_inventory_digest`

knowledge_qdrant_point_evidence_inventory_v3 域及集合名摘要初始化的链式 SHA-256；按点 UUID 字节排序累计点/材料/来源 UUID 和单元/稠密输入/词法输入/关系摘要，最后加入 8 字节网络序计数。保存为 32 字节，用于 PG 与 Qdrant 交叉回读。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[finalization.py](../../src/knowledge_base/application/build/finalization.py)；[build_inventory.py](../../src/knowledge_base/domain/build/build_inventory.py)；[collection_schema.py](../../src/knowledge_base/adapters/qdrant/collection_schema.py)。

### `kb_catalog.retrieval_manifest.qdrant_record_inventory_digest`

knowledge_qdrant_point_write_inventory_v2 域及集合名摘要初始化的链式 SHA-256；按点 UUID 字节排序累计点 UUID 与 point_write_digest，最后加入 8 字节网络序计数。保存为 32 字节，绑定实际向量写入清单。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[finalization.py](../../src/knowledge_base/application/build/finalization.py)；[build_inventory.py](../../src/knowledge_base/domain/build/build_inventory.py)；[collection_schema.py](../../src/knowledge_base/adapters/qdrant/collection_schema.py)。

### `kb_catalog.retrieval_manifest.retrieval_manifest_ref`

检索清单引用；UUIDv7。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.retrieval_manifest.space_ref`

空间引用；与清单引用组成主键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source.access_state`

访问状态；readable/recycled/revoked；回收可受控恢复，永久撤权不可逆。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.assigned_acl_policy_ref`

资料所有者显式分配的当前 ACL 策略引用；后续版本继承该绑定，空值表示仍沿各导入对象策略。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.assigned_acl_policy_version`

显式资料 ACL 的策略版本，与策略引用成对保存；不以旧构建中的权限结论替代当前绑定。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.classification`

分类；治理固定列表。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.created_at`

创建时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.created_operation_ref`

创建操作引用；同空间操作外键。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.current_source_version_ref`

当前版本引用；同空间复合外键。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.owner_identity_source`

首份已接受导入包的认证来源；资料更新保留原归属，工作台上传账本不决定所有权。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.owner_ref`

首份已接受导入包的生产者账号引用；与认证来源共同确定不可变资料归属。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.purge_after`

永久清理时间；非空时等于 recycled_at 加 30 日；到期后不得恢复回收来源。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.recycle_operation_ref`

回收操作引用；绑定原回收操作；回收状态必填，撤权后可保留原回收事实。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.recycled_at`

回收时间；与回收期限、操作引用同时为空或同时非空。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.source_label`

来源标签；非空业务显示名称；不具有同空间唯一约束，身份以 source_ref 为准。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.source_ref`

来源引用；UUIDv7。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.space_ref`

空间引用；与来源引用组成主键。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source_object.content_object_ref`

内容对象引用；同空间对象存储；摘要一致。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_object.created_at`

创建时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_object.directory_acl_policy_ref`

原件及整份目录的当前 ACL 引用；整份可见性还必须满足该版本全部材料的当前策略。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_object.directory_acl_policy_version`

原件目录 ACL 版本；整份资料分享同时更新历史版本的目录与材料绑定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_object.media_type`

媒体类型；当前允许列表。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_object.object_digest`

原始来源文件完整字节的 32 字节 SHA-256；导入时与清单 sha256 和 CAS 内容引用一致，读取文件时复算，不包含数据库对象说明。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_object.original_filename`

原始文件名；可为空（如非上传导入）；用于显示，不从机器路径推断；非空时长度 1–255 且非全空白，不含控制字符、斜线或反斜线；不作为读取路径。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_object.relative_path`

相对路径；POSIX 规范路径；同版本唯一。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_object.size_bytes`

字节数；正数；不超过单文件上限。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_object.source_object_ref`

来源对象引用；UUIDv7。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_object.source_version_ref`

来源版本引用；同空间复合外键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_object.space_ref`

空间引用；与对象引用组成主键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.business_as_of`

业务时间；UTC 或 null；逐字映射清单对象的 business_effective_at，仅为资料事实，不决定可构建性或读取许可。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.created_at`

创建时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.import_package_ref`

导入包引用；同空间复合外键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.rights_basis_record`

权利依据记录；与权利引用及声明记录成组保存；非空对象绑定同一依据，使用期限与版本声明一致。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.rights_basis_ref`

权利依据引用；UUIDv7；待确认时为空，确认后与本行权利依据记录绑定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.rights_confirmation_operation_ref`

权利确认操作引用；后续权利确认的同空间操作；与确认记录同时为空或同时非空。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.rights_confirmation_record`

权利确认记录；绑定同空间、来源及来源版本；不能改写原导入包清单。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.rights_declaration_record`

权利声明记录；与权利依据同组；空间、来源版本与声明引用须一致。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.rights_declaration_ref`

权利声明引用；UUIDv7；待确认时为空，确认后与本行权利声明记录绑定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.rights_expires_at`

权利到期时间；待确认时为空；有限授权为 UTC 截止，到期即不可读；组织资料明确长期有效时为空，并以完整使用确认记录与待确认状态区分。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.source_lineage_ref`

来源关系引用；UUIDv7；在本导入包规范清单内唯一解析。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.source_ref`

来源引用；同空间复合外键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.source_version_digest`

SHA-256(UTF-8 域 kb_source_version_v1 + source_version_ref 的 UUID 字节 + 导入包 manifest_digest)，保存为 32 字节；绑定该来源版本与已采用清单，同空间唯一。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[11_catalog_import_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/11_catalog_import_completion.sql)。

### `kb_catalog.source_version.source_version_ref`

来源版本引用；UUIDv7。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.space_ref`

空间引用；与来源版本引用组成主键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.version_label`

版本标签；同来源唯一。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.access_change.access_revision`

访问修订号；必须等于前一值加一。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.adopted_at`

变化采用时间；数据库默认当前时间；标记实际采用时刻，不进入对外规范记录字节。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.change_canonical_bytes`

规范记录字节；RFC 8785 记录的原字节，与各列逐字段一致。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.change_digest`

访问变更摘要；对规范记录字节求 SHA-256，全局唯一。保存为 32 字节 SHA-256；写入与回读受所属命令的绑定校验。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.change_ref`

变更引用；全局唯一；UUIDv7。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.change_type`

访问变更事件类别，由采用命令写入；包括空间创建/关闭、导入采用、材料或整份来源策略分配、来源撤回/回收/恢复及权利确认/过期。具体合法值由表 CHECK 闭集限定，消费者按类别解释 details。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.changed_at`

变更时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.details`

变更详情；固定结构；不得包含正文或秘密。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.object_kind`

对象类型；space/source/material/acl_policy。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.object_ref`

对象引用；与对象类型对应。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.operation_ref`

操作引用；同空间复合外键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.schema_version`

模式版本；固定为 1。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.space_ref`

空间引用；与访问修订号组成主键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.acl_policy.acl_policy_ref`

访问规则引用；UUIDv7。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.allow_department_refs`

允许部门引用；完整身份对象数组；按来源和引用排序去重。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.allow_position_refs`

允许岗位引用；完整身份对象数组；按来源和引用排序去重。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.allow_user_account_refs`

允许成员引用；完整身份对象数组；按来源和引用排序去重。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.canonical_digest`

ACL 策略完整规范 JSON 去掉自身 canonical_digest 字段后计算的 32 字节 SHA-256；包含空间、策略引用/版本/类型、生效失效时间、allow/deny 和 required_scope_refs；导入完成分支核验原规范字节与完整策略。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.deny_department_refs`

拒绝部门引用；完整身份对象数组；按来源和引用排序去重。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.deny_position_refs`

拒绝岗位引用；完整身份对象数组；按来源和引用排序去重。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.deny_user_account_refs`

拒绝成员引用；完整身份对象数组；按来源和引用排序去重。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.effective_at`

生效时间；UTC。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.expires_at`

失效时间；非空时必须晚于生效时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.policy_kind`

规则种类；space_authenticated/restricted。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.policy_version`

规则版本；正整数；同一规则引用只能递增。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.required_scope_refs`

必需权限范围引用；可为空数组；按 UTF-8 字节升序且无重复。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.schema_version`

模式版本；固定为 1。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.space_ref`

空间引用；与规则引用、规则版本组成主键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.artifact_inventory_canonical_bytes`

制品清单规范字节；ArtifactInventoryV1 的原始规范字节。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.artifact_inventory_digest`

制品清单摘要；对制品清单规范字节求 SHA-256。保存为 32 字节 SHA-256；写入与回读受所属命令的绑定校验。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.artifact_inventory_repository_ref`

制品清单仓库引用；complete/verified 必填；必须回读同一规范字节。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.backup_set_ref`

备份集合引用；全局主键；UUIDv7。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.content_pin_deadline`

内容保护截止时间；不晚于创建后 4 小时和成员最早删除期限。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.created_at`

创建时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.created_operation_ref`

创建操作引用；外键到 space_ref 为空的全局备份操作。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.postgres_backup_ref`

数据库备份引用；complete/verified 必填；完整数据库和 WAL 范围。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.repository_snapshot_ref`

仓库快照引用；complete/verified 必填；独立 SFTP 中的整实例快照。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.schema_version`

模式版本；固定为 1。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.source_inventory_canonical_bytes`

来源清单规范字节；SourceInventoryV1 的原始规范字节。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.source_inventory_digest`

来源清单摘要；对来源清单规范字节求 SHA-256。保存为 32 字节 SHA-256；写入与回读受所属命令的绑定校验。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.source_inventory_repository_ref`

来源清单仓库引用；complete/verified 必填；必须回读同一规范字节。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.space_inventory_canonical_bytes`

空间清单规范字节；RFC 8785；覆盖全部空间和访问修订号。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.space_inventory_digest`

空间清单摘要；对空间清单规范字节求 SHA-256。保存为 32 字节 SHA-256；写入与回读受所属命令的绑定校验。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.state`

备份状态；creating/complete/verified/failed。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.verified_at`

验证时间；verified 必填。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.build_attempt.attempt_ref`

构建尝试引用；UUIDv7。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.collection_ref`

独立检索集合引用；全局唯一；只供本尝试写入。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.created_operation_ref`

创建操作引用；同空间操作外键。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.credential_expires_at`

凭据截止时间；固定等于 started_at + 24 小时。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.failure_code`

失败原因码；失败、取消或作废时必填。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.finished_at`

结束时间；running/revoking 时为空；其他状态必填。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.heartbeat_boottime_ns`

最近心跳单调时间；与工作进程引用成对可空；续租间隔不得小于 30 秒，只在同一次宿主启动内比较。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.knowledge_version_ref`

该构建尝试处理的知识版本，与 space_ref 共同关联 knowledge_version；一个版本可以有多次尝试，最终采用哪次由版本的 accepted_attempt_ref 记录。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)；[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.build_attempt.retrieval_manifest_ref`

检索清单引用；成功时必填；同空间复合外键。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.reuse_base`

受理时固定的同空间成功版本、尝试和集合引用；不持有旧授权结论，不阻止基准删除。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.reuse_summary`

随证据批次和 CAS 采用原子累计的复用、重算数量及有界原因；重复批次整体回滚。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.space_ref`

空间引用；与尝试引用组成主键。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.started_at`

开始时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.state`

尝试状态；running/revoking/succeeded/failed/canceled/orphaned。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.vector_profile_digest`

本次构建用于比较文件索引配置的 32 字节身份，覆盖解析、分段、模型和检索配置。身份只取决于文件索引的实际计算输入。字段为空时完整计算。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)；[build_reuse.py](../../src/knowledge_base/domain/build/build_reuse.py)。

### `kb_control.build_attempt.worker_start_ref`

工作进程启动引用；UUIDv7；首次领取时与心跳同时写入，禁止接管其他工作进程。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.writer_credential_ref`

写入凭据引用；全局唯一；不保存秘密值。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.cas_object_lifecycle.generation`

内容对象回收与重新发布的非负生命周期代次，从 0 开始；旧回收结果不能作用于新代次。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_object_lifecycle.object_digest`

内容对象原始字节的 32 字节 SHA-256，与空间共同定位生命周期槽；不是发布对象集合摘要。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_object_lifecycle.reclaim_outbox_ref`

当前占用回收槽的外部删除任务引用；未被领取时为空，必须与 reclaim_token 同时为空或非空。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_object_lifecycle.reclaim_token`

当前回收槽的 UUIDv7 领取令牌；与任务和代次共同防止迟到结果关闭新槽，未领取时为空。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_object_lifecycle.size_bytes`

该内容对象原始字节长度，非负整数，单位字节；重新发布同一摘要必须核对已登记大小。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_object_lifecycle.space_ref`

内容生命周期槽所属知识空间，来自生产者及目录绑定；相同内容摘要在不同空间分别治理。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.collection_digest`

按摘要排序、去重并核对每个 digest 与 size_bytes 后的 CAS 成员数组规范字节 SHA-256，保存为 32 字节；不是任一单个文件摘要。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.created_at`

发布登记成功时的数据库 UTC 时刻；不能单凭年龄决定对象可回收。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.operation_ref`

触发发布的受理操作引用；登记时必须仍为对应导入或构建命令的 running 操作。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.producer_absence_digest`

回收准备采用的生产者缺席证明的 32 字节摘要；与 reclaim_prepared_at 同时为空或非空，写入后不可改写。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.producer_claim_ref`

生产者本次有效领取身份：导入使用 processing_claim_ref，构建使用 worker_start_ref；登记与采用必须对应同一领取。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.producer_kind`

生产者类别，只支持 import 和 build；决定 producer_ref、领取身份与缺席证明的核验分支。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.producer_ref`

导入包或构建尝试引用，由 producer_kind 解释；不能跨类型或空间换绑。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.publication_ref`

一次内容发布登记的 UUIDv7 引用；导入发布使用领取引用，构建发布使用受控输入确定的身份，成员集合登记后不可改变。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.reclaim_prepared_at`

已核对生产者缺席并准备回收的数据库时刻；为空表示未完成此准备，非空要求发布已经结算。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.settled_at`

本发布被目录原事务采用或以生产者缺席证据结算的数据库时刻；未结算时为空，未结算发布持续保护其成员。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.settlement_basis`

结算依据：adopted 表示被目录提交采用，producer_absent 表示生产者已确认缺席；未结算时为空，首次设置后不可更改。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.settlement_digest`

结算所依据事实的 32 字节摘要；由采用提交或生产者缺席路径写入，与结算时间和依据同时非空，不能事后替换。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.space_ref`

本发布所属知识空间；生产者、操作及全部成员必须属于同一空间。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication_object.object_digest`

已登记成员原始内容字节的 32 字节 SHA-256；同一发布不重复登记同一摘要。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication_object.publication_ref`

所属不可变 CAS 发布引用；成员明细必须关联同空间发布头，不能在登记后增改为另一集合。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication_object.size_bytes`

成员原始内容长度，单位字节，可为 0；采用时与实际目录内容范围及生命周期槽核对。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication_object.space_ref`

成员所属知识空间；与发布头和对象生命周期槽保持同空间关联。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.completed_at`

完成时间；成功时必填。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.created_at`

创建时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.created_operation_ref`

创建操作引用；同空间操作外键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.due_at`

最晚完成时间；在线目标按原命令受理时间或权利到期时间加 24 小时。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.obligation_ref`

删除任务引用；全局主键；UUIDv7。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.outbox_ref`

发件箱任务引用；关联本删除义务对应的发件箱任务。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.postgres_retirement_wal_file`

关系退役 WAL 边界；仅 postgres_relation 可填写；24 位大写十六进制 WAL 文件名，供退休与回收核对。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.result_digest`

删除结果摘要；完成时必填。保存为 32 字节 SHA-256；写入与回读受所属命令的绑定校验。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.space_ref`

空间引用；全局备份、操作和恢复检查可为空；其余必填。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.state`

任务状态；pending/running/succeeded/failed。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.target_kind`

待清除的存储、临时资源或衍生结果类别，决定 target_ref 的解释。领取和执行入口核对类别、目标引用及业务来源；允许值由同表 deletion_obligation_target_kind_check 约束限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[deletion.py · deletion_profile_leaf_v1](../../src/knowledge_base/domain/governance/deletion.py#L54)。

### `kb_control.deletion_obligation.target_ref`

删除位置引用；不得包含秘密。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.trigger_object_kind`

触发删除义务的业务对象类别，与 trigger_object_ref 共同定位清理来源，用于核对治理操作或构建的生效范围。允许值由同表 deletion_obligation_trigger_object_kind_check 约束限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)。

### `kb_control.deletion_obligation.trigger_object_ref`

触发对象引用；对应对象的稳定引用。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.evaluation_content.canonical_bytes`

评测样本、证据原子、资格记录、对应清单及单轴观察等规范 JSON 的 UTF-8 原字节，由受控写入口保存并复算 content_digest。表允许 1 字节至 32 MiB 的多步轴观察，定义对象写入口仍独立限制 1 MiB；读取须关联未退休对象并重新核权，不能仅凭摘要读取。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_content.content_digest`

canonical_bytes 原始规范字节的 32 字节 SHA-256；数据库约束复算，与空间组成主键，不是整个数据集或运行摘要。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_content.space_ref`

评测内容所属知识空间，引用空间登记；相同摘要跨空间分别存储和授权。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_dataset.current_definition_digest`

当前已人工确认的定义摘要；尚无已确认版本时为空，不能直接用草稿摘要替代。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_dataset.current_draft_digest`

当前拟稿或编辑中的定义摘要；无草稿时为空，至少草稿头或已确认头之一存在。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_dataset.dataset_ref`

数据集稳定 UUIDv7 引用；定义内容修订由摘要区分，不为每次草稿另建数据集身份。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_dataset.space_ref`

评测数据集所属知识空间；草稿及已发布头均须指向同空间、同数据集定义。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.base_published_digest`

建立此草稿时的已发布定义摘要；尚无发布版时为空，人工确认时据此检测已发布头是否变化。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.confirmed_by`

人工确认定义的主体引用；未发布时为空，不能把创建者自动当作确认者。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.confirmed_by_identity_source`

人工确认者的受信身份来源；草稿为空，与 confirmed_by 及 published_at 配对。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.created_at`

定义登记时的数据库时刻；重复读取或重试不重置。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.created_by`

创建定义的受信主体引用；按固定安全字符及长度校验，不从自由说明文本推断。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.created_by_identity_source`

创建定义的受信身份来源，只支持 workbench；与创建主体共同保存原始归属。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.dataset_ref`

定义所属数据集 UUIDv7 引用；与空间及定义摘要共同定位一版不可变定义。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.definition_canonical_bytes`

完整评测数据集定义的规范 UTF-8 原字节，容量 1 字节至 1 MiB；记录对象清单及其内容身份，不能从 JSONB 或当前目录重建旧定义。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.definition_digest`

definition_canonical_bytes 的 32 字节 SHA-256；相同摘要的重复请求还须核对原字节、前驱和创建身份。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.predecessor_digest`

准备本定义时采用的前驱草稿或已发布定义摘要；首版为空，必须匹配当前头以防止并发编辑覆盖。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.published_at`

定义完成全部对象核验并经人工确认的数据库时刻；草稿为空，必须与确认主体及来源同时有值。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.space_ref`

定义所属知识空间；准备和确认均核对空间状态及组织关系。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.content_digest`

对象规范内容字节的 32 字节 SHA-256；引用同空间 evaluation_content，实际写入要复算摘要及大小。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.dataset_ref`

对象所属数据集引用；对象引用只在指定定义修订内解释。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.definition_digest`

对象清单所属定义摘要；分批写入的内容必须与此版本预登记身份一致。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.material_refs`

对象依赖的材料 UUID 数组；每项必须属于已选择来源版本，可为空数组但不得含 NULL。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.object_kind`

定义对象类别：sample、evidence_atom、qualification 或 counterpart_manifest；决定内容 DTO 的解释和核验方式。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.object_ref`

该定义内对象的 UUIDv7 引用；与类别一起参与定位，不能用另一对象内容替换。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.retired_at`

对象因治理或删除不再允许内容读取时写入的退休时刻；为空表示未退休，保留记录不代表继续授权。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.size_bytes`

对象规范内容字节数，范围 1 至 1 MiB；来自已核验定义清单，分批保存原字节时再次核对。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.source_refs`

从已核验来源版本目录推导的非空来源 UUID 数组；用于来源撤权或删除时定位受影响对象，不能由外部自报替代。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.source_version_refs`

对象依赖的非空来源版本 UUID 数组；由规范定义解析并验证可读、权利及来源关系，不能含 NULL 成员。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.space_ref`

定义对象所属空间；与定义和内容通过同空间复合身份关联。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_human_review.request_ref`

本次人工复核提交的 UUIDv7 请求引用；同一空间内唯一，重复请求必须复用原提交事实。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_human_review.review_canonical_bytes`

完整人工复核记录的规范 UTF-8 字节，容量 1 字节至 16 KiB；与请求、目标和修订绑定保存。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_human_review.revision`

同一空间和目标下从 1 开始的人工复核修订号；写入比较预期修订，旧提交不能覆盖新复核。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_human_review.space_ref`

人工复核所属知识空间；读取和更新须核验同一空间当前访问条件。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_human_review.target_digest`

复核目标规范身份的 32 字节摘要；绑定实际观察目标，不能把对旧观察的复核直接用于新内容。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_preparation.dataset_ref`

本次拟稿目标数据集引用；与最终绑定的定义保持同一数据集。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)。

### `kb_control.evaluation_preparation.operation_ref`

评测拟稿受理操作引用，同时为主键；准备状态复用 operation，不另建一套状态机。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)。

### `kb_control.evaluation_preparation.prepared_definition_digest`

本操作已生成并绑定的定义摘要；尚未完成绑定时为空，必须与准备结果原字节同时为空或非空。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)。

### `kb_control.evaluation_preparation.prepared_result_canonical_bytes`

已绑定拟稿定义的简要结果规范字节，容量 1 字节至 1 KiB；不是完整样本内容，未绑定定义时为空。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)。

### `kb_control.evaluation_preparation.request_canonical_bytes`

已受理拟稿请求的规范 UTF-8 原字节，容量 1 字节至 64 KiB；领取和重试使用原身份，不从新输入重建。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)。

### `kb_control.evaluation_preparation.space_ref`

拟稿所属知识空间；受理请求、数据集和最终定义必须一致。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)。

### `kb_control.evaluation_run.authority_source`

评测运行仅接受已登记的装配来源和工作台账号。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.claim_attempt_count`

登记运行时采用的外部任务领取次数，正整数；恢复及结果登记须仍对应这一尝试。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.created_at`

评测运行登记的数据库时刻；重复执行结果回读不改变该值。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.created_by`

发起运行的受信主体引用；登记原调用者，后续读取及采用仍需当前权限核验。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.created_by_identity_source`

发起运行的受信身份来源，受 authority_source 的对应关系约束。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.dataset_ref`

运行采用的数据集引用；与定义摘要共同固定评测样本集合。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.definition_digest`

运行开始时锁定的已采用定义摘要；后续编辑草稿不会静默改变既有运行输入。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.execution_finished_at`

观察执行已经收口的数据库时刻；尚在执行时为空，与最终结果被人工采用的时间分别记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.execution_receipt_canonical_bytes`

执行完成及任务身份回执的规范字节，最多 16 KiB；未形成回执时为空，不能单靠此字段自报成功。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.failure_code`

执行收口时的稳定安全失败码；没有失败时可为空，不保存原始堆栈或模型敏感响应。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.policy_canonical_bytes`

本运行执行策略的规范 UTF-8 原字节，容量 1 字节至 64 KiB；恢复沿用原策略和预算，不重新读可变配置。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.resource_canonical_bytes`

执行资源使用事实的规范字节，最多 1 KiB；尚未形成执行收尾事实时为空，不是调度配置真源。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.result_canonical_bytes`

经核验并明确采用的最终评测结果规范字节，最多 1 MiB；执行结束不自动填入，未采用时为空。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.result_recorded_at`

最终结果被采用的数据库时刻；与结果字节、采用主体及来源同时为空或非空。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.result_recorded_by`

明确采用最终结果的主体引用；与采用时间和结果字节配套保存。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.result_recorded_by_identity_source`

采用最终结果的受信身份来源；未采用结果时为空，不默认沿用创建者。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.run_ref`

本次评测运行引用，关联执行该评测的 outbox 任务；同一任务尝试的原输入和结果不能换绑。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.space_ref`

运行所属知识空间；数据集定义、目标、来源及结果统一在此范围解释。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.target_canonical_bytes`

本运行评测目标的规范 UTF-8 原字节，容量 1 字节至 16 KiB；固定空间、知识版本及目标范围。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.adopted_review_revision`

最终采用结果所绑定的人工复核正整数修订；尚未采用或不适用复核时为空，不自动跟随最新修订改变旧结果。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.axis_code`

评测轴类别：query_plan、retrieval_authorization_sufficiency、generation_with_gold_evidence 或 end_to_end，分别记录不同阶段观察。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.content_digest`

完整单轴观察规范字节的 32 字节 SHA-256，关联同空间 evaluation_content；不是仅对得分或摘要文字计算。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.material_refs`

本观察涉及的材料 UUID 数组，可为空数组，不得含 NULL；用于读取授权及治理删除关联。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.recorded_at`

单轴观察保存时的数据库时刻，保留原执行事实。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.retired_at`

本观察因来源治理或删除退休的时刻；为空表示未退休，退休内容不再作为可读观察采用。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.review_target_digest`

需要人工复核的本轴目标身份摘要；不适用人工复核时可为空，复核修订必须绑定该目标。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.run_ref`

单轴观察所属评测运行引用；与空间关联运行头，不能跨运行拼接观察。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.sample_ref`

本轴对应评测样本引用；与运行和 axis_code 共同定位单次观察。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.source_refs`

本观察关联的非空来源 UUID 数组；从权威来源关系核验，不能用点 payload 自述代替。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.source_version_refs`

本观察实际依赖的非空来源版本 UUID 数组；用于当前核权与删除影响定位，不得含 NULL。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.space_ref`

单轴观察所属知识空间；来源、材料和内容在同一空间核验。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.import_cleanup_wait.object_digests`

原文件或解析结果中与本空间清理对象相同的摘要。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.import_cleanup_wait.operation_ref`

等待清理的原导入操作引用，操作退出后清除等待关系。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.knowledge_version.accepted_attempt_ref`

该知识版本采用的构建尝试，可为空；ready、active、inactive 状态要求此引用和 collection_ref 均有值。与 space_ref、knowledge_version_ref 一起限定同空间、同版本的尝试。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)；[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.knowledge_version.activated_at`

启用时间；当前或曾启用版本填写。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.knowledge_version.build_input_digest`

构建输入摘要；覆盖来源、解析、分块、模型、规则和本次评审身份。保存为 32 字节 SHA-256；写入与回读受所属命令的绑定校验。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.knowledge_version.built_access_revision`

构建时访问修订号；创建版本时的空间访问修订号。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.knowledge_version.collection_ref`

检索集合引用；成功后等于已采用尝试的集合。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.knowledge_version.created_at`

创建时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.knowledge_version.created_operation_ref`

创建操作引用；同空间操作外键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.knowledge_version.deactivated_at`

停用时间；inactive 填写。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.knowledge_version.deleted_at`

删除完成时间；deleted 填写。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.knowledge_version.knowledge_version_ref`

知识版本引用；UUIDv7。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.knowledge_version.source_snapshot_ref`

来源快照引用；同空间唯一的不可变输入清单。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.knowledge_version.space_ref`

空间引用；与版本引用组成主键。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.knowledge_version.state`

版本状态；building/ready/failed/active/inactive/deleted。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.knowledge_version.state_revision`

状态修订号；每次状态变化递增一。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.accepted_at`

接收时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.accepted_authority`

操作受理时的权限依据。人工操作保存已认证主体及角色上限，规则发布及其受限子操作保存空间、规则修订和原上传引用。受信宿主维护可为空。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[78_rule_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/78_rule_publication.sql)。

### `kb_control.operation.build_governance_snapshot`

构建治理快照；仅构建命令可保存；冻结受理时选定来源与关系，执行时独立复核。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.build_request_canonical_bytes`

仅 knowledge_version.build.v1 保存经受信入口核验的完整六字段 RFC 8785 规范请求原字节，SHA-256 必须等于 request_digest，写入后不可修改；其他命令为空，独立构建读取者从原字节复核身份和完整评审。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.caller_uid`

调用者 UID；各受信入口确定；CHECK (caller_uid BETWEEN 0 AND 4294967294)。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.command_type`

命令类型；固定命令列表。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.completed_at`

完成时间；结束状态填写。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.failure_code`

失败原因码；失败时填写。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.import_diagnostics`

原导入操作的有界失败诊断，最多16项；保存分类或解析阶段、清单相对文件、包内部件、对象类型与稳定原因码，不含正文、异常堆栈、宿主路径或凭据。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[diagnostics.py](../../src/knowledge_base/domain/import_processing/diagnostics.py)。

### `kb_control.operation.import_manifest_digest`

导入清单摘要；仅 import_package.accept.v1 非空且为 32 字节；其他命令为空。保存为 32 字节 SHA-256；写入与回读受所属命令的绑定校验。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.import_retry_previous_operation_ref`

仅导入重试绑定同空间、同清单的前一次 failed_retryable 操作；由受理事务从锁定包行取得并核验失败证据，不能等于本操作，绑定后不可修改。其他命令或首次导入为空，被引用旧失败操作禁止直接删除。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.operation_ref`

操作引用；主键；UUIDv7。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.request_digest`

请求摘要；与操作引用共同确定幂等意图。保存为 32 字节 SHA-256；写入与回读受所属命令的绑定校验。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.result_digest`

命令采用结果的 32 字节身份，由相应完成分支构造；不同命令可绑定外部结果或请求及终态，尚未形成采用结果时可为空。须按 command_id 对应实现解释，不能当作任意结果展示文本的摘要。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.space_ref`

操作所属知识空间。仅 backup.create.v1、backup.verify.v1、restore.initialize.v1、restore.verify.v1 四种全局命令必须为空，其余命令必填；space.register.v1 在事务开始时生成空间引用，与空间行通过可延迟外键在同一事务建立。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.state`

操作状态；accepted/running/succeeded/failed_retryable/failed_terminal/result_unknown。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.outbox.attempt_count`

尝试次数；从 0 递增。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.completed_at`

完成时间；结束状态填写。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.created_at`

创建时间；与业务状态同事务写入。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.external_result_digest`

外部结果摘要；对账成功后填写。保存为 32 字节 SHA-256；写入与回读受所属命令的绑定校验。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.next_attempt_at`

外部任务下次允许重试的 UTC 时刻；仅 state=failed 时允许非空。为空不表示任务成功，结果未知须沿对账流程处理。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.operation_ref`

操作引用；外键到全局操作主键；有空间时两行的 space_ref 必须相同。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.outbox_ref`

外部任务引用；全局主键；UUIDv7。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.payload`

任务参数；结构由任务类型固定。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.payload_canonical_bytes`

规范载荷字节；发布访问变更时必填，其他任务为空。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.payload_digest`

payload_canonical_bytes 原始规范字节的 32 字节 SHA-256；二者同时为空或非空。访问变更任务用它绑定待发布事件，不能改用 JSONB 文本重新计算。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.space_ref`

空间引用；全局备份和恢复任务为空；其余必填。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.state`

任务状态；pending/running/succeeded/failed/result_unknown。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.task_type`

任务类型；固定内部任务列表。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.processing_stage.attempt_ref`

实际处理尝试身份；同一尝试的不同阶段共享此引用。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.processing_stage.completed_at`

实际结束时刻；未结束为空，不能用最近心跳补造完成时间。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.processing_stage.failure_code`

受控诊断码；不保存异常正文或宿主秘密。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.processing_stage.heartbeat_at`

当前执行尝试的最近心跳时刻；与业务推进、完成分开解释。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.processing_stage.kind`

实际阶段类别：import 表示导入，build 表示构建。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.processing_stage.operation_ref`

原业务操作引用；固定身份用于状态读取和对账，不能由当前浏览器替换。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.processing_stage.stage`

真实业务边界的阶段代码，导入为扫描解析阶段，构建为计算或清理核验。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.processing_stage.stage_ref`

单条阶段历史的 UUIDv7 身份，供该操作的阶段分页。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.processing_stage.started_at`

实际进入本阶段的数据库时刻。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.processing_stage.state`

阶段结果：运行、成功、失败、结果未知或已取消；不等同于整个操作成功。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.publication_action.action`

人工确认、重新确认、重试或停止动作；动作资格由当前流程阶段核验。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_action.actor`

服务端核验的操作者身份快照，不接受客户端自报账户或角色。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_action.command_ref`

人工动作幂等身份；相同身份须对应完全一致的原请求与操作者。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_action.created_at`

本条持久记录首次创建的数据库时刻。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_action.draft_revision`

本次人工重新确认采用的草稿修订；非重新确认动作不得携带。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_action.expected_revision`

人工动作看到的父流程修订，用于拒绝过期写入。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_action.publication_ref`

父发布引用，关联同空间的 space.publication.v1 操作。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_action.snapshot_digest`

本次重新确认预检的规范 JSON SHA-256 文本摘要。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_confirmation.actor`

本次确认的责任来源。人工确认保存服务端核实的账户身份，规则发布首次确认保存受限空间规则及原上传引用。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)；[78_rule_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/78_rule_publication.sql)。

### `kb_control.publication_confirmation.confirmed_at`

本次固定发布范围的真实确认时刻。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_confirmation.publication_ref`

父发布引用，关联同空间的 space.publication.v1 操作。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_confirmation.revision`

每次确认范围的修订；重新确认时递增并保留此前快照。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_confirmation.snapshot`

服务端固定的版本、权限、权利、规则、冲突、活动版本与策略快照，不包含正文。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_confirmation_exception.confirmation_revision`

所属人工确认修订；重确认产生新的独立条款集合。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_confirmation_exception.publication_ref`

所属发布流程引用；与确认修订共同绑定不可变的条款副本。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_confirmation_exception.source_version_ref`

例外所属来源版本，必须属于本次确认范围。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_confirmation_exception.terms`

本次确认时复制的使用例外条款，后续草稿修改不改变该副本。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_confirmation_exception.terms_digest`

由条款规范字节生成的 SHA-256，必须与确认快照中的摘要一致。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft.actor_ref`

草稿所属的实际账户引用；不同管理员不共享未确认草稿。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft.identity_source`

草稿账户的受信身份源，与账户、组织和空间组成归属键。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft.organization_ref`

草稿账户组织，阻止账户跨组织后读取旧草稿。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft.revision`

单调递增修订；与身份联合核验并发写入，不能用更新时间替代。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft.selection`

全部采用或指定采用的选择及冲突决定；单版本例外由独立记录保存。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft.space_ref`

知识空间引用；所有状态、候选和授权必须限定于此空间。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft.updated_at`

该操作者草稿最近成功保存的数据库时刻。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft_exception.actor_ref`

草稿操作者账户引用。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft_exception.identity_source`

草稿操作者的受信身份源。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft_exception.organization_ref`

草稿操作者的组织上下文。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft_exception.source_version_ref`

例外所属来源版本，保存时不提交使用条件确认。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft_exception.space_ref`

草稿所属知识空间，与身份共同限定例外归属。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft_exception.terms`

当前操作者为该版本填写的使用例外条款；按版本独立保存。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft_exception.terms_digest`

由当前条款规范字节生成的 SHA-256，用于固定发布确认范围。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_policy.actor`

服务端核验的操作者身份快照，不接受客户端自报账户或角色。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_policy.changed_at`

管理员修改本空间策略的数据库时刻。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_policy.require_second_confirmation`

构建候选就绪后是否再等待人工确认；缺省策略关闭，首次发布确认固定取值。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_policy.revision`

空间策略的单调递增修订；保存时核对预期修订。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_policy.space_ref`

知识空间引用；所有状态、候选和授权必须限定于此空间。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.attempt`

同一步骤的正整数尝试号；明确失败后才建立关联的新尝试。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.confirmation_revision`

本步骤或流程采用的确认范围修订；旧修订未受理步骤不能在新范围继续受理。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.created_at`

本条持久记录首次创建的数据库时刻。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.kind`

固定子步骤类别：usage、build 或 activate；不能委托其他命令。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.operation_ref`

受理前固定的子操作引用；用于受理后读取状态和对账。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.ordinal`

发布内有界步骤顺序，从零开始；同一步骤重试沿用顺序号并增加尝试号。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.publication_ref`

父发布引用，关联同空间的 space.publication.v1 操作。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.request_canonical_bytes`

原有子操作的完整规范请求字节，受理前持久化，保持 64 KiB 上限。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.request_digest`

原规范请求的 32 字节 SHA-256，数据库核对其与字节完全一致。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.step_ref`

发布步骤记录的 UUIDv7 身份，与业务子操作身份分开。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.query_space_access_v1.record`

所属 record_kind 的固定 JSON 元数据投影，由当前底层关系生成；不是原始规范字节，也不包含外部内容文件正文。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[preview.py](../../src/knowledge_base/adapters/postgres/preview.py)。

### `kb_control.query_space_access_v1.record_kind`

固定联合视图中本条记录的业务类别；决定 record 的字段投影，不接受调用者自由指定类别。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[preview.py](../../src/knowledge_base/adapters/postgres/preview.py)。

### `kb_control.query_space_access_v1.record_ref`

本条业务记录在所属类别中的文本引用；复合身份按视图定义组成，须与空间及 record_kind 联合解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[preview.py](../../src/knowledge_base/adapters/postgres/preview.py)。

### `kb_control.query_space_access_v1.space_ref`

本投影记录所属知识空间；由底层关系提供，并受当前事务空间上下文过滤。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[preview.py](../../src/knowledge_base/adapters/postgres/preview.py)。

### `kb_control.recovery_check.applied_space_inventory_canonical_bytes`

已应用空间清单规范字节；记录每个空间已应用的最新访问修订号。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.recovery_check.applied_space_inventory_digest`

已应用空间清单摘要；对上述规范字节求 SHA-256。保存为 32 字节 SHA-256；写入与回读受所属命令的绑定校验。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.recovery_check.backup_set_ref`

备份集合引用；外键到整实例备份集合。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.recovery_check.created_at`

创建时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.recovery_check.created_operation_ref`

创建操作引用；外键到 space_ref 为空的全局恢复操作。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.recovery_check.isolated_target_ref`

隔离目标引用；只能是已绑定的空白隔离环境。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.recovery_check.recovery_check_ref`

恢复检查引用；全局主键；UUIDv7。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.recovery_check.required_data_complete`

必需资料检查结果；任一成员缺失或实际解密/读回失败即为假。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.recovery_check.result_digest`

验证结果摘要；覆盖整实例逐项检查、实际解密读回和故障测试。保存为 32 字节 SHA-256；写入与回读受所属命令的绑定校验。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.recovery_check.state`

恢复验证状态；verification_only/verified/failed。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_publication.accepted_at`

整空间发布首次冻结范围的数据库时刻，适用于人工确认和空间规则发布。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.activation_confirmed`

是否已经明确完成本发布要求的二次确认；重新确认范围时重置。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.blocker`

阻断或待对账的固定原因码；服务端结合流程阶段返回可执行动作。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.candidate_version_ref`

本发布已核验构建或完全匹配的可复用候选；以同空间复合外键约束。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.completed_at`

实际结束时刻；未结束为空，不能用最近心跳补造完成时间。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.confirmation_revision`

本步骤或流程采用的确认范围修订；旧修订未受理步骤不能在新范围继续受理。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.lease_ref`

当前推进轮次的持久领取身份，写回同时核对租约及原修订。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.lease_until`

领取租约截止；超时后其他维护轮次可以沿持久步骤恢复。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.next_attempt_at`

下一次有界扫描允许推进的时刻，不表示任务完成时间。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.phase`

发布业务阶段：使用确认、同步、构建、等待确认、启用、核验、阻断、停止中、已停止或已发布。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.publication_ref`

父发布引用，关联同空间的 space.publication.v1 操作。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.retry_requested`

管理员已经请求重试明确失败步骤；受理新尝试前核对原任务及必要清理收敛。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.revision`

发布流程修订；推进和人工动作使用预期修订防止并发覆盖。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.snapshot`

服务端固定的版本、权限、权利、规则、冲突、活动版本与策略快照，不包含正文。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.space_ref`

知识空间引用；所有状态、候选和授权必须限定于此空间。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.stop_requested`

只阻止后续未受理步骤的持久标记；不撤销已受理构建或启用。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_registry.access_revision`

访问修订号；正整数，只能递增一。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.active_knowledge_version_ref`

当前启用知识版本引用；同空间复合外键；关闭时必须为空。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.audience_kind`

空间受众；organization_private/platform_public。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.closed_at`

关闭时间；仅 closed 必填。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.created_at`

创建时间；数据库时间。时刻由对应业务事务写入，数据库保存带时区时间；查询按 UTC 解释。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.created_operation_ref`

创建操作引用；唯一；外键到操作表。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.organization_context_ref`

组织上下文引用；私有必填，公共必须为空。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.pending_access_change_digest`

待发布记录摘要；与待发布修订同时为空或同时非空。保存为 32 字节 SHA-256；写入与回读受所属命令的绑定校验。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.pending_access_operation_ref`

待发布操作引用；非空时指向同空间操作。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.pending_access_revision`

待发布访问修订号；非空时必须等于当前修订号加一，并立即阻断读取。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.predecessor_space_ref`

前一已关闭空间引用；同受众、组织和场景的已关闭空间。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.space_ref`

空间引用；主键；UUIDv7。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.state`

空间状态；active/closing/closed。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.usage_rule`

空间使用规则；空表示未设置；非空必须为对象，由受控使用规则命令维护。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.usage_rule_revision`

使用规则修订号；非负，初始为 0；规则非空时必须大于 0，与访问修订分别维护。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.use_context`

使用场景；当前仅 general_assistance。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

## 视图

### `kb_catalog.backup_source_members_v1`

按当前事务知识空间投影备份所需的来源目录成员；只输出固定类别记录，供备份清单冻结，不构成普通请求的自由表读取接口。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_evidence_v1`

将 file_evidence_member 采用的发布身份与 evidence_unit 保存的原分段投影为公开证据。成员采用本构建分段时保留原身份；复用文件时重建发布内的单元、父单元和关联摘要，点写入摘要取 file_point_receipt。正文、定位与创建时刻仍来自原分段，行范围由当前事务空间或目录所有者身份限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.query_document_directory_v1`

按当前事务知识空间提供文档目录固定投影，供分析和管理读取规范文档及解析关系；不包含外部文件正文。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[evaluation_analysis.py](../../src/knowledge_base/adapters/postgres/evaluation_analysis.py)。

### `kb_catalog.query_evidence_metadata_v1`

按当前事务知识空间汇集来源、材料与证据元数据的固定投影，供授权和当前性核验；最终读取仍须核对调用者权限及版本。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[preview.py](../../src/knowledge_base/adapters/postgres/preview.py)。

### `kb_catalog.query_file_evidence_v1`

在当前事务空间按发布版本、尝试、材料与证据单元筛选，返回与知识查询共用的证据元数据。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[query.py](../../src/knowledge_base/adapters/postgres/query.py)；[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_catalog.query_retrieval_metadata_v1`

按当前事务知识空间提供构建尝试、证据和检索清单所需的固定目录投影，供检索身份核验，不直接返回向量正文。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[evaluation_analysis.py](../../src/knowledge_base/adapters/postgres/evaluation_analysis.py)。

### `kb_control.query_space_access_v1`

按当前事务空间投影空间登记、知识版本、ACL 策略及访问墓碑，供查询重授权和治理判断；未设置合法空间上下文时不返回其他空间。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)；[preview.py](../../src/knowledge_base/adapters/postgres/preview.py)。

## 函数

### `kb_catalog.advance_import_package_processing(uuid, uuid, bigint, uuid, text, timestamp with time zone, text, text[])`

在同一空间、导入包、修订和领取引用仍匹配时推进处理阶段及心跳；拒绝失效领取、错误阶段或越过截止的结果，保留终态失败证据。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.apply_source_access_state(uuid, uuid, text)`

按控制面已确定的来源访问状态更新目录投影；目录不自行决定授权，也不直接执行外部物理删除。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.assign_material_policy(uuid, uuid, uuid, bigint, bigint, uuid)`

在材料、策略版本及预期访问修订匹配时更新材料 ACL 绑定；与控制面的访问变化同事务执行，防止跨空间或旧修订覆盖。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.assign_source_policy_v1(uuid, uuid, uuid, bigint, bigint, uuid)`

按控制面已确认的访问修订更新资料显式策略和全部历史目录、材料绑定；不改变所有者。

定义与读写实现：[72_management_catalog.sql](../../src/knowledge_base/adapters/postgres/baseline/72_management_catalog.sql)。

### `kb_catalog.available_import_slots_v1()`

按本知识实例的有效处理包返回剩余导入名额，范围为零至二。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.begin_import_package_processing(uuid, uuid, bytea, bytea, bytea, uuid, timestamp with time zone, uuid)`

核验导入包清单、来源及操作者身份后建立处理领取；重试必须绑定已核对的旧失败操作，已有终态或活动处理不能被自由覆盖。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.canonical_json_v1(jsonb)`

将受支持 JSONB 值编码为确定性的规范 UTF-8 字节；对象键按规范排序，数组保持原顺序。用于数据库内摘要复核，不恢复丢失的外部原始字节。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.cas_build_attempt_has_references_v1(uuid, uuid, uuid)`

判断指定空间、知识版本和构建尝试是否仍被目录内容引用；供 CAS 回收条件检查，返回布尔事实，不删除对象。

定义与读写实现：[12_catalog_deletion_and_reads.sql](../../src/knowledge_base/adapters/postgres/baseline/12_catalog_deletion_and_reads.sql)。

### `kb_catalog.confirm_source_rights_v1(uuid, uuid, text, text, jsonb, jsonb, bigint, timestamp with time zone, text)`

按来源版本及实际使用窗口登记确认。人工确认由当前有权管理员负责，空间规则确认记录规则和原上传，内容责任归所属组织。保留原资料所有者、成员分享范围、导入清单和操作关联，管理读取仍核对当前角色与空间。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.expire_import_claim_v1()`

在导入槽锁内按数据库时钟回收过期包，并返回其原操作供控制库原子终结。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.finish_import_package_processing(jsonb)`

对完整导入提交文档核验身份、目录关联、扫描及解析事实后原子登记来源、材料和索引所需目录；失败回滚整个提交，不采用部分目录。

定义与读写实现：[11_catalog_import_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/11_catalog_import_completion.sql)。

### `kb_catalog.material_owned_by_actor_v1(uuid, uuid, jsonb)`

从材料所属来源追溯原始资料归属，比较认证来源与账号主键；不随更新操作者或分享范围改变。

定义与读写实现：[72_management_catalog.sql](../../src/knowledge_base/adapters/postgres/baseline/72_management_catalog.sql)。

### `kb_catalog.pending_source_use_versions_v1(uuid, timestamp with time zone)`

读取已接受且来源可读、尚未确认使用依据的版本，按指定时刻的来源关系排除已被替代的版本；待处理目录与构建准备共用该集合，调用入口继续核验组织、角色和资料归属。

定义与读写实现：[72_management_catalog.sql](../../src/knowledge_base/adapters/postgres/baseline/72_management_catalog.sql)。

### `kb_catalog.process_catalog_deletion_v1(text, uuid, text, text, uuid, uuid, text, text)`

按已批准的删除触发对象及目标类别处理目录记录；只作用于固定关系和绑定空间，返回实际处理事实，外部文件清理由对应任务负责。

定义与读写实现：[12_catalog_deletion_and_reads.sql](../../src/knowledge_base/adapters/postgres/baseline/12_catalog_deletion_and_reads.sql)。

### `kb_catalog.processing_subjects_v1(uuid, uuid, uuid[], uuid[])`

在给定空间聚合原操作关联的资料名称与身份，不读取正文。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_catalog.project_source_currentness_v1(uuid, timestamp with time zone, uuid[])`

核验已接受来源图，按指定时刻和计划确认集合统一计算版本现态；区分已确认谱系与待确认资格，保留祖先和业务生效时间，不写入权利或目录。

定义与读写实现：[13_catalog_currentness_projection.sql](../../src/knowledge_base/adapters/postgres/baseline/13_catalog_currentness_projection.sql)。

### `kb_catalog.publication_sources_v1(uuid, uuid[])`

由目录所有者按来源去重后批量投影版本范围与权利摘要，控制侧不获得目录整表权限。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_catalog.published_file_unit_digest_v1(uuid, uuid, uuid, bytea, kb_catalog.evidence_unit)`

按发布尝试、逻辑父引用和同一原文范围还原公开单元身份摘要。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.published_file_unit_ref_v1(uuid, uuid, bigint, text)`

由发布尝试、材料、段序及原定位还原公开证据引用。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.read_backup_import_manifest_v1(uuid, uuid)`

只读获取指定空间和导入包的备份清单成员；供备份一致性核验，不从文件系统推测遗漏清单。

定义与读写实现：[12_catalog_deletion_and_reads.sql](../../src/knowledge_base/adapters/postgres/baseline/12_catalog_deletion_and_reads.sql)。

### `kb_catalog.read_build_material_rights_v1(uuid, uuid[])`

按当前控制空间和冻结的来源版本读取材料、授权期限及策略绑定。保留缺少材料或绑定的事实，供构建控制面逐项核验。

定义与读写实现：[12_catalog_deletion_and_reads.sql](../../src/knowledge_base/adapters/postgres/baseline/12_catalog_deletion_and_reads.sql)。

### `kb_catalog.read_cas_import_producer_v1(uuid, uuid)`

只读返回 CAS 发布所需的导入包处理状态、阶段及领取绑定；供登记和回收复核生产者是否仍有效。

定义与读写实现：[12_catalog_deletion_and_reads.sql](../../src/knowledge_base/adapters/postgres/baseline/12_catalog_deletion_and_reads.sql)。

### `kb_catalog.read_cas_referenced_objects_v1(uuid, bytea[])`

批量判断给定内容摘要在空间目录中是否仍有引用；回收者必须结合生产者和删除槽条件，不把无单类引用当作全局可删除。

定义与读写实现：[12_catalog_deletion_and_reads.sql](../../src/knowledge_base/adapters/postgres/baseline/12_catalog_deletion_and_reads.sql)。

### `kb_catalog.read_deletion_content_references_v1(uuid, bytea[])`

只读返回指定空间的内容引用及来源、版本和尝试归属；可限固定摘要集合，供受控删除与 CAS 回收核验。

定义与读写实现：[12_catalog_deletion_and_reads.sql](../../src/knowledge_base/adapters/postgres/baseline/12_catalog_deletion_and_reads.sql)。

### `kb_catalog.read_import_retry_candidate_v1(uuid, bytea)`

按空间与清单摘要读取可重试导入包及原失败操作事实；读取本身不取得领取资格，受理事务仍须锁定和复核。

定义与读写实现：[12_catalog_deletion_and_reads.sql](../../src/knowledge_base/adapters/postgres/baseline/12_catalog_deletion_and_reads.sql)。

### `kb_catalog.read_management_items_v1(text, uuid, uuid, uuid, integer, text, jsonb)`

按当前服务端主体、资料归属和共享授权读取有界目录；管理员可查看管理范围内的完整资料元数据，成员按归属及分享范围查看。

定义与读写实现：[72_management_catalog.sql](../../src/knowledge_base/adapters/postgres/baseline/72_management_catalog.sql)。

### `kb_catalog.require_import_source_ownership_v1(uuid, jsonb, text, jsonb)`

核对导入生产者与服务端认证主体；更新只允许原归属人或管理范围内的管理员，原资料归属保持不变。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.require_source_use_terms_v1(jsonb)`

验证来源使用条款 JSON 的固定字段及条件；非法声明抛错，不能用缺省条款补全权利事实。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.resolve_source_currentness_v1(uuid, timestamp with time zone)`

按指定空间和评估时刻读取已确认版本及其必要前序的当前性、使用状态与谱系。

定义与读写实现：[12_catalog_deletion_and_reads.sql](../../src/knowledge_base/adapters/postgres/baseline/12_catalog_deletion_and_reads.sql)。

### `kb_catalog.rule_upload_versions_v1(uuid, bytea[])`

返回工作台独立新来源的原导入操作、版本和确认记录，核对原始清单与来源归属。

定义与读写实现：[78_rule_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/78_rule_publication.sql)。

### `kb_catalog.source_owned_by_actor_v1(uuid, uuid, jsonb)`

比较来源所有者的认证来源与账号；仅受信宿主维护的空权限保留原维护能力。

定义与读写实现：[72_management_catalog.sql](../../src/knowledge_base/adapters/postgres/baseline/72_management_catalog.sql)。

### `kb_catalog.source_policy_bindings_v1(uuid, uuid, boolean)`

收集资料目录和材料的去重 ACL 绑定，可限定当前版本；供整份分享及混合权限展示使用。

定义与读写实现：[72_management_catalog.sql](../../src/knowledge_base/adapters/postgres/baseline/72_management_catalog.sql)。

### `kb_catalog.source_restore_reason_v1(uuid, uuid, uuid, timestamp with time zone)`

按来源及当前版本身份、回收截止、导入包状态和权利窗口返回恢复拒绝原因；条件允许时返回空值，待确认使用条件不单独阻止恢复。目录预检与来源恢复写入共用。

定义与读写实现：[12_catalog_deletion_and_reads.sql](../../src/knowledge_base/adapters/postgres/baseline/12_catalog_deletion_and_reads.sql)。

### `kb_catalog.source_version_visible_v1(uuid, uuid, jsonb)`

整份来源版本须同时满足原件目录及全部材料当前 ACL，防止标题、原件或预览绕过材料级收紧。

定义与读写实现：[71_authorization_privileges.sql](../../src/knowledge_base/adapters/postgres/baseline/71_authorization_privileges.sql)。

### `kb_catalog.source_visible_v1(uuid, uuid, jsonb)`

依据当前来源版本的整份访问规则判断目录内容是否可见；正文权限统一使用当前主体的管理范围或材料 ACL。

定义与读写实现：[72_management_catalog.sql](../../src/knowledge_base/adapters/postgres/baseline/72_management_catalog.sql)。

### `kb_catalog.validate_non_retrievable_segments_v1(uuid, bytea)`

读取并复核规范降级清单的原始字节、范围和对应内容；构建发布前保证不可检索段的完整解释，空清单也必须明确表达。

定义与读写实现：[12_catalog_deletion_and_reads.sql](../../src/knowledge_base/adapters/postgres/baseline/12_catalog_deletion_and_reads.sql)。

### `kb_catalog.visual_backfill_candidate_v1(uuid, uuid, uuid)`

读取本空间仍需识别像素的当前来源及受理清单，供宿主分批补建。

定义与读写实现：[72_management_catalog.sql](../../src/knowledge_base/adapters/postgres/baseline/72_management_catalog.sql)。

### `kb_control.accept_evaluation_preparation_v1(bytea, bigint, jsonb)`

以服务端主体核对管理角色、组织、资料 ACL 和原生产者后受理评测拟稿；持久保存原权限上限，重复请求不能换绑主体。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)。

### `kb_control.access_change_baseline_ready_v1()`

检查首次访问变化基线是否已具备发布条件；只报告现有持久事实，不补建远端副本。

定义与读写实现：[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)。

### `kb_control.access_change_has_remote_copy_v1(uuid, bigint)`

判断指定空间访问修订是否已有已验证远端副本记录；不能以任务已启动或文件存在替代成功回读。

定义与读写实现：[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)。

### `kb_control.access_change_publication_required_v1()`

判断当前受管部署是否要求发布访问变化的远端记录，供受理及完成流程选择一致的持久分支。

定义与读写实现：[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.acl_policy_covers_v1(kb_control.acl_policy, kb_control.acl_policy, timestamp with time zone)`

按显式观察时刻比较同空间策略是否覆盖旧可见范围，供资料和材料 ACL 共用；权限收紧仍需执行历史结果清理。

定义与读写实现：[71_authorization_privileges.sql](../../src/knowledge_base/adapters/postgres/baseline/71_authorization_privileges.sql)。

### `kb_control.actor_policy_allows_v1(uuid, uuid, bigint, jsonb)`

先核对空间活动状态与当前组织。平台管理员可跨组织读取，组织管理员可读取本组织资料；其他主体按 ACL 的期限、拒绝和允许选择器判定。资料使用条件及生命周期由调用方继续核验。

定义与读写实现：[71_authorization_privileges.sql](../../src/knowledge_base/adapters/postgres/baseline/71_authorization_privileges.sql)。

### `kb_control.adopt_cas_publication_v1(jsonb, bytea)`

在目录提交事务中核对 CAS 发布、生产者领取及对象集合，写入采用依据摘要；发布记录与业务内容引用共同提交，拒绝换绑或重复改变已结算依据。

定义与读写实现：[31_control_cas_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/31_control_cas_publication.sql)。

### `kb_control.adopt_evaluation_result_v1(uuid, text, uuid, bytea, text, text, text[], text[], text[], timestamp with time zone)`

核验运行、当前权限、完整观察、结果字节及已采用人工复核后登记评测结果；执行成功不自动等于已采用结果。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)；[evaluation_runs.py](../../src/knowledge_base/adapters/postgres/evaluation_runs.py)。

### `kb_control.advance_import_package(uuid, uuid, bigint, uuid, text, timestamp with time zone, text, text[], jsonb)`

核验操作、空间和领取身份后推进导入；失败诊断绑定清单文件并与终态原子写入原操作，重试不覆盖历史诊断。

定义与读写实现：[20_control_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/20_control_import_entry.sql)；[import_catalog.py](../../src/knowledge_base/adapters/postgres/import_catalog.py)。

### `kb_control.application_deletion_pending_v1(uuid)`

判断指定空间是否存在应用侧删除工作尚未完成；用于阻止内容被重新引用，不执行应用文件删除。

定义与读写实现：[20_control_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/20_control_import_entry.sql)；[query_session.py](../../src/knowledge_base/adapters/postgres/query_session.py)。

### `kb_control.apply_administrative_command_v1(text, uuid, uuid, text, bytea, bigint, bigint, jsonb, jsonb, bytea, bytea, bytea, bytea, bytea, jsonb, jsonb)`

共享管理命令事务入口；以可信服务端权限核对组织、角色、归属和当前访问修订，保存原主体后沿同一操作与任务链执行。 评测的内部模型快照与原请求同事务写入待办，幂等重放保留原快照。

定义与读写实现：[21_control_administrative_commands.sql](../../src/knowledge_base/adapters/postgres/baseline/21_control_administrative_commands.sql)。

### `kb_control.authorize_evaluation_axis_v1(uuid, text, uuid, uuid, text, text, text, text[], text[], text[], timestamp with time zone)`

按当前身份、组织、scope、部门和岗位核验单轴观察访问；返回授权事实，不能以过去执行时的权限替代当前权限。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)；[evaluation_runs.py](../../src/knowledge_base/adapters/postgres/evaluation_runs.py)。

### `kb_control.authorize_evaluation_content_v1(uuid, text, uuid, bytea, text, uuid, text, text, text[], text[], text[], timestamp with time zone)`

将内容摘要绑定到指定评测对象或运行后，重新核验其来源及材料访问条件；仅有摘要不能获得内容读取权。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)；[evaluation_storage.py](../../src/knowledge_base/adapters/postgres/evaluation_storage.py)。

### `kb_control.backup_member_freeze_active_v1()`

检查备份成员冻结是否有效；供与备份快照冲突的写入路径判断是否可以继续，不自行释放冻结。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.begin_evaluation_run_v1(uuid, text, uuid, uuid, bytea, bytea, bytea, text, text, text, text[])`

核验数据集定义、目标、策略、调用来源和任务领取后登记评测运行；固定原始规范输入和尝试次数，不能用重试换绑同一运行。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)；[evaluation_runs.py](../../src/knowledge_base/adapters/postgres/evaluation_runs.py)。

### `kb_control.bind_evaluation_preparation_definition_v1(uuid, bytea, bytea)`

把运行中的拟稿操作与已生成定义摘要、简要结果规范字节绑定；核验空间和数据集一致，不能事后替换已绑定定义。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)；[evaluation_preparation.py](../../src/knowledge_base/adapters/postgres/evaluation_preparation.py)。

### `kb_control.canonical_access_change_record_v1(jsonb)`

验证访问变化记录结构并生成规范字节，供摘要和远端发布绑定；下游发布使用保存的原字节，不从 JSONB 重建。

定义与读写实现：[22_control_claims.sql](../../src/knowledge_base/adapters/postgres/baseline/22_control_claims.sql)。

### `kb_control.canonical_application_deletion_result_v1(jsonb)`

校验应用侧删除结果的固定内容并形成规范字节；结果用于对账，不把进程退出或文件存在直接解释为删除成功。

定义与读写实现：[22_control_claims.sql](../../src/knowledge_base/adapters/postgres/baseline/22_control_claims.sql)。

### `kb_control.canonical_application_interruption_v1(jsonb)`

校验应用停写和中断结果的固定投影并编码规范字节，用于与删除任务绑定及独立核验。

定义与读写实现：[22_control_claims.sql](../../src/knowledge_base/adapters/postgres/baseline/22_control_claims.sql)。

### `kb_control.cas_publication_abandoned_v1(kb_control.cas_publication)`

依据发布的生产者、领取和业务状态判断是否已被放弃；不单凭创建时间或目录缺失推断可回收。

定义与读写实现：[31_control_cas_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/31_control_cas_publication.sql)。

### `kb_control.cas_publication_deletion_context_v1(kb_control.outbox)`

从已领取的 CAS 发布回收任务构造固定删除上下文，绑定发布身份及生产者缺席证据。

定义与读写实现：[31_control_cas_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/31_control_cas_publication.sql)。

### `kb_control.cas_publication_producer_v1(kb_control.cas_publication)`

从发布记录解析导入或构建生产者的现存身份，用于保护与回收判断；不创建或恢复生产者。

定义与读写实现：[31_control_cas_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/31_control_cas_publication.sql)。

### `kb_control.cas_publication_protected_v1(uuid, bytea)`

判断指定空间内容摘要是否仍受未终结发布保护；回收必须同时排除实际目录引用及生产者占用。

定义与读写实现：[31_control_cas_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/31_control_cas_publication.sql)。

### `kb_control.cas_publication_waits_for_catalog_retirement_v1(kb_control.cas_publication)`

检查本发布组摘要的现存 CAS 引用是否属于尚未完成的关系清退；仅这些引用阻止提前结清，不把版本副本或其他摘要作为等待条件。

定义与读写实现：[31_control_cas_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/31_control_cas_publication.sql)。

### `kb_control.checkpoint_publication_v1(uuid, uuid, bigint, text, text, uuid)`

核验租约及修订后保存推进结果；结束停止须确认子操作收敛，发布成功须三方一致。

定义与读写实现：[77_publication_advancement.sql](../../src/knowledge_base/adapters/postgres/baseline/77_publication_advancement.sql)。

### `kb_control.claim_build_attempt(text, uuid, uuid, uuid, uuid, bigint, uuid)`

核验构建命令、知识版本、预期访问修订和工作器身份后领取一次构建；固定集合名与凭据期限，活动构建互斥由数据库保证。

定义与读写实现：[22_control_claims.sql](../../src/knowledge_base/adapters/postgres/baseline/22_control_claims.sql)；[build_attempts.py](../../src/knowledge_base/adapters/postgres/build_attempts.py)；[build_input.py](../../src/knowledge_base/adapters/postgres/build_input.py)。

### `kb_control.claim_cas_deletion_slot_v1(uuid, bytea, uuid)`

在内容对象生命周期槽上领取回收权，绑定删除任务、代次和随机令牌；冲突写者不能同时重新发布同一对象。

定义与读写实现：[31_control_cas_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/31_control_cas_publication.sql)。

### `kb_control.claim_evaluation_preparation_v1(uuid)`

领取已受理的评测拟稿操作并推进为运行；重复或终态领取按原状态处理，不重新生成另一请求身份。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)；[evaluation_preparation.py](../../src/knowledge_base/adapters/postgres/evaluation_preparation.py)。

### `kb_control.claim_import_package(uuid, uuid, bytea, bytea, bytea, uuid, timestamp with time zone, uuid)`

核验操作和重试绑定后领取导入包处理；在控制与目录之间保持同空间、同清单及同一次领取。

定义与读写实现：[22_control_claims.sql](../../src/knowledge_base/adapters/postgres/baseline/22_control_claims.sql)；[import_catalog.py](../../src/knowledge_base/adapters/postgres/import_catalog.py)。

### `kb_control.claim_import_preview_probe_v1()`

领取成功导入的可读性核验，用心跳隔离并发观测。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.claim_outbox_task_v1(text, text, bigint)`

按任务类型、依赖和可执行时间有界领取外部任务，使用跳过已锁行避免重复领取；递增尝试计数并保留原操作绑定。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.claim_publications_v1(uuid)`

以 SKIP LOCKED 一次领取至多一个可推进发布，并签发三十秒持久租约；维护轮次可重复领取。

定义与读写实现：[77_publication_advancement.sql](../../src/knowledge_base/adapters/postgres/baseline/77_publication_advancement.sql)。

### `kb_control.close_cas_deletion_slot_v1(uuid, uuid, bigint, integer, bytea, bytea)`

核验回收任务、代次、令牌和实际结果后关闭 CAS 删除槽；旧领取或迟到结果不能关闭新的生命周期代次。

定义与读写实现：[31_control_cas_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/31_control_cas_publication.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.commit_access_change_v1(uuid, uuid, bytea, bytea)`

核验待发布访问变化与空间待决修订后提交本地访问状态；与规范原字节和摘要绑定，拒绝冲突或跨修订采用。

定义与读写实现：[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)。

### `kb_control.commit_import_package(jsonb)`

在控制事务中核验导入完成文档，采用目录与 CAS 发布并推进操作状态；任何一步失败均回滚，不留下部分成功事实。

定义与读写实现：[24_control_import_commit.sql](../../src/knowledge_base/adapters/postgres/baseline/24_control_import_commit.sql)；[import_catalog.py](../../src/knowledge_base/adapters/postgres/import_catalog.py)。

### `kb_control.complete_build_attempt(jsonb, boolean, text)`

核验构建完成清单或明确失败事实，推进尝试及知识版本并安排凭据撤销等后续工作；不能仅凭工作器自报成功发布检索版本。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)；[build_attempts.py](../../src/knowledge_base/adapters/postgres/build_attempts.py)。

### `kb_control.complete_outbox_task_v1(uuid, text, bytea, jsonb, bytea, timestamp with time zone)`

绑定外部任务领取、状态、结果字节和独立观察后完成任务；按任务类型推进相应业务状态，结果未知保留为待对账，不盲目重试副作用。

定义与读写实现：[26_control_outbox_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/26_control_outbox_completion.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.confirm_evaluation_definition_v1(uuid, text, uuid, bytea, text, text, text[], text[], text[], timestamp with time zone)`

在完整定义对象到齐且当前来源仍可访问时人工确认定义；复核草稿及已发布基线未变化后推进已确认头，拒绝并发修订冲突。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)；[evaluation_storage.py](../../src/knowledge_base/adapters/postgres/evaluation_storage.py)。

### `kb_control.current_operation_authority_allows_v1(uuid, bytea, jsonb)`

核对原操作和请求摘要。账户操作复核当前主体、组织及授权上限。规则发布及其构建核实未停止的父发布、原上传范围及规则有效性。导入数据库角色仅能核验导入，构建采用由控制角色核验。

定义与读写实现：[72_management_catalog.sql](../../src/knowledge_base/adapters/postgres/baseline/72_management_catalog.sql)。

### `kb_control.evaluation_content_retained_v1(uuid, bytea)`

判断内容摘要是否仍被未退休评测定义或运行观察引用；供删除保护使用，不读取或返回正文。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_retention_due_v1(uuid, uuid)`

根据运行完成事实和固定保留规则判断评测运行是否到期；未完成运行不能按完成时间清理。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_sources_available_v1(uuid, uuid[], boolean)`

批量核验评测所引用来源版本是否仍可用；保留检查与读取授权采用显式不同条件，不把保留资格当作访问许可。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.finalize_access_change_publish_v1(uuid, uuid, uuid, bytea)`

独立远端回读成功后，在外部任务完成事务内采用访问变化发布结果；核验操作、任务和原字节摘要，避免另开完成事务产生脱节。

定义与读写实现：[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)。

### `kb_control.finish_evaluation_observations_v1(uuid, text, uuid, text, bytea)`

核验运行身份及规范资源和执行回执后结束观察执行；执行完成与人工采用结果分开记录，失败码不能伪造完整结果。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)；[evaluation_runs.py](../../src/knowledge_base/adapters/postgres/evaluation_runs.py)。

### `kb_control.finish_evaluation_preparation_v1(uuid, text, boolean)`

按准备结果、失败码或结果未知事实收口拟稿操作；成功要求完整已绑定定义，未知状态不降格为可安全重做。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)；[evaluation_preparation.py](../../src/knowledge_base/adapters/postgres/evaluation_preparation.py)。

### `kb_control.finish_expired_import_v1(uuid)`

把失去租约的运行中导入写为可重试失败，并保留与原请求相绑定的结果摘要。

定义与读写实现：[22_control_claims.sql](../../src/knowledge_base/adapters/postgres/baseline/22_control_claims.sql)。

### `kb_control.finish_import_preview_probe_v1(uuid, uuid, boolean, jsonb)`

保存当前主体实读预览后的首次观测时间，重复读取复用原回执。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.freeze_publication_exceptions_v1(uuid, integer, jsonb, jsonb)`

在确认事务内按快照摘要复制所选版本例外；不一致时回滚。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.freeze_publication_v1(uuid, uuid, jsonb, bytea, jsonb, bigint)`

在同一事务登记发布、初次确认、责任来源及快照内的使用例外。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.governed_deletion_context_v1(kb_control.outbox)`

从已领取任务和删除义务生成受控外部删除上下文；核对对象类别、空间、目标与任务身份，拒绝自由路径删除。

定义与读写实现：[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)。

### `kb_control.guard_analysis_authority_v1(uuid, jsonb, uuid, uuid, uuid, bytea, uuid, bytea, bigint, timestamp with time zone, timestamp with time zone, uuid[], uuid[], uuid[], uuid[])`

在空间共享锁内核对冻结版本、完整材料范围和访问修订，识别撤权、许可到期及暂不可用；返回策略变化与所读材料策略，供调用方复核原授权及当前读取权限。范围身份或完整性失配时拒绝。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)。

### `kb_control.heartbeat_import_package(uuid, uuid, bigint, uuid, timestamp with time zone)`

核验导入包、操作、领取引用和修订后续报心跳；迟到或已失效领取不能复活处理权。

定义与读写实现：[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)；[import_catalog.py](../../src/knowledge_base/adapters/postgres/import_catalog.py)。

### `kb_control.import_batch_owns_revisions_v1(uuid, bigint, bigint, uuid[])`

核对指定区间每次空间修订均来自该批上传或同主体重试。

定义与读写实现：[22_control_claims.sql](../../src/knowledge_base/adapters/postgres/baseline/22_control_claims.sql)。

### `kb_control.import_failure_digest_v1(bytea, text, text, jsonb)`

绑定原请求摘要、失败终态、原因码与诊断数组，供失败写入和重试两次核验共用。

定义与读写实现：[20_control_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/20_control_import_entry.sql)。

### `kb_control.list_governed_content_targets_v1(uuid, text, text, timestamp with time zone)`

按受控触发对象和裁决时刻列出内容删除目标；返回固定目标投影，不扫描其他项目存储。

定义与读写实现：[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)。

### `kb_control.list_governed_deletion_targets_v1(uuid, text, text, timestamp with time zone)`

列出指定受控删除触发范围的目标与生命周期事实；供生成义务使用，列出目标本身不表示删除完成。

定义与读写实现：[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)。

### `kb_control.local_deletion_context_v1(kb_control.outbox)`

为已领取的本地删除任务生成固定上下文，核验任务和删除义务绑定；宿主执行器仍负责路径、停写与实际删除回读。

定义与读写实现：[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)。

### `kb_control.lock_evaluation_definition_v1(uuid, text, uuid, bytea)`

锁定指定空间、组织、数据集和定义修订，验证其仍适用于后续事务；不推进已发布或草稿头。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.lock_evaluation_run_v1(uuid, text, uuid)`

锁定归属匹配的评测运行以串行化观察或结果写入；无法确认归属或运行不存在时拒绝。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.lock_publication_child_v1(uuid, bytea, jsonb)`

受理子命令前锁住原发布，核验父权限与固定摘要，并与停止串行化。

定义与读写实现：[77_publication_advancement.sql](../../src/knowledge_base/adapters/postgres/baseline/77_publication_advancement.sql)。

### `kb_control.management_operation_visible_v1(uuid, jsonb)`

按操作原主体和当前管理范围判断可见性；管理员可查看所辖空间全部资料操作，成员只能查看本人操作。

定义与读写实现：[72_management_catalog.sql](../../src/knowledge_base/adapters/postgres/baseline/72_management_catalog.sql)。

### `kb_control.next_workbench_imports_v1()`

核对备份冻结，回收过期包租约，按受理时间返回当前空余名额可容纳的工作台原操作。

定义与读写实现：[22_control_claims.sql](../../src/knowledge_base/adapters/postgres/baseline/22_control_claims.sql)。

### `kb_control.offer_rule_uploads_v1(uuid, uuid, uuid, uuid[], bigint)`

锁定空间并冻结合格上传和活动版本成员，向收件端返回本次实际采用的原操作。

定义与读写实现：[78_rule_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/78_rule_publication.sql)。

### `kb_control.operation_progress_v1(uuid, jsonb)`

根据操作和外部任务状态生成处理进度。对可重试的导入失败，按调用者权限追踪同一空间、同一资料包的后续重试。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_control.outbox_dependencies_ready_v1(kb_control.outbox, boolean)`

检查任务依赖、备份冻结及待发布访问变化是否允许领取；领取、对账与进度查询共用此判断。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.pending_cas_cleanup_v1(uuid, text[])`

从请求的内容摘要中选出本空间仍有清理义务或回收令牌的对象。交集为空时允许继续竞争发布。

定义与读写实现：[31_control_cas_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/31_control_cas_publication.sql)。

### `kb_control.postgres_deletion_files_v1(oid[])`

把允许的 PostgreSQL 关系 OID 转换为待独立验证的物理文件身份；仅形成删除核验事实，不执行任意文件删除。

定义与读写实现：[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)。

### `kb_control.prepare_access_change_baseline_v1()`

在首次远端访问变化发布前准备一致基线与所需记录；遵守既有冻结与备份条件，不能跳过基础快照核验。

定义与读写实现：[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)。

### `kb_control.prepare_cas_publication_reclaim_v1(uuid, jsonb, bytea)`

验证原生产者放弃与缺席证据后准备回收；相关目录引用尚待清退时保持未准备，准备完成后身份不可修改。

定义与读写实现：[31_control_cas_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/31_control_cas_publication.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.prepare_evaluation_definition_v1(uuid, text, uuid, bytea, bytea, text, text)`

在空间与前驱修订锁定后登记规范定义、来源关联及草稿头；已有同身份请求只回读完成程度，不把当前头倒退到旧修订。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)；[evaluation_storage.py](../../src/knowledge_base/adapters/postgres/evaluation_storage.py)。

### `kb_control.prepare_publication_step_v1(uuid, uuid, bigint, text, bytea)`

固定唯一子操作及规范请求；未受理请求恢复原身份，重试需原失败和清理收敛。

定义与读写实现：[77_publication_advancement.sql](../../src/knowledge_base/adapters/postgres/baseline/77_publication_advancement.sql)。

### `kb_control.preserve_build_request_identity_v1()`

操作表触发器函数，禁止构建规范请求或已绑定治理身份被后续更新改写；保留独立构建者可复算的原请求证据。

定义与读写实现：[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)。

### `kb_control.preserve_cas_publication_identity_v1()`

CAS 触发器函数，禁止发布成员被修改或删除；发布头只允许首次设置规定的结算和回收字段，已设置依据不得变更。

定义与读写实现：[31_control_cas_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/31_control_cas_publication.sql)。

### `kb_control.preserve_postgres_retirement_identity_v1()`

删除义务触发器函数，禁止已记录的 PostgreSQL 退休文件及 WAL 身份被覆盖，保证后续物理删除验证使用原证据。

定义与读写实现：[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)。

### `kb_control.publication_action_v1(uuid, text, bigint, uuid, jsonb, text, bigint)`

核验当前管理员、幂等身份和预期修订，执行确认、重新确认、重试或软停止。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_build_scope_matches_v1(uuid)`

证明构建属于固定父发布及请求，允许使用已确认范围而不吸入新上传。

定义与读写实现：[77_publication_advancement.sql](../../src/knowledge_base/adapters/postgres/baseline/77_publication_advancement.sql)。

### `kb_control.publication_draft_exception_v1(uuid, jsonb, uuid, bigint, jsonb)`

当前管理员按草稿修订读取、保存或移除单版本使用例外。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft_v1(uuid, jsonb, bigint, jsonb)`

按空间和实际操作者读取或修订保存草稿，不提交使用确认或构建。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_eligible_sources_v1(uuid)`

计算发布候选版本集合，为预检范围投影和分页浏览提供一致依据。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_frozen_exceptions_v1(uuid, uuid, bigint, uuid[])`

持有效租约读取本批已确认例外，并核验冻结条款摘要。

定义与读写实现：[77_publication_advancement.sql](../../src/knowledge_base/adapters/postgres/baseline/77_publication_advancement.sql)。

### `kb_control.publication_members_match_v1(uuid, uuid, jsonb)`

逐对核对封存空间中的来源和版本与本次冻结快照相同，供启用事务与结果回读共用。

定义与读写实现：[77_publication_advancement.sql](../../src/knowledge_base/adapters/postgres/baseline/77_publication_advancement.sql)。

### `kb_control.publication_policy_v1(uuid, jsonb, bigint, boolean)`

读取或追加空间发布策略，修改与首次发布共用空间锁并保留操作者。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_preflight_snapshot_v1(uuid, jsonb, jsonb, jsonb)`

按已核权的空间选择及策略计算完整预检和快照，供人工及规则发布共同使用。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_preflight_v1(uuid, jsonb)`

在一致快照内计算发布采用范围、规则、权限、冲突、容量阻断和可复用候选；逐版本条款阻断明细与固定确认快照分别返回。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_project_sources_v1(uuid, jsonb, jsonb)`

投影已确定可发布版本的权限、使用条件和冲突元数据，不重复扫描可发布集合。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_remaining_usage_v1(uuid, uuid, bigint)`

只返回固定快照内尚未确认的版本，已成功批次不再次提交。

定义与读写实现：[77_publication_advancement.sql](../../src/knowledge_base/adapters/postgres/baseline/77_publication_advancement.sql)。

### `kb_control.publication_source_page_v1(uuid, jsonb, uuid)`

核验当前管理员后按版本游标分页浏览可发布资料，不决定固定确认范围。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_view_v1(uuid)`

供受控已授权入口投影父流程、子步骤、停止状态和可执行动作。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.queue_committed_access_change_v1()`

访问变化插入后的触发器函数，在同一事务安排所需远端发布任务；任务必须绑定持久规范字节及摘要。

定义与读写实现：[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)。

### `kb_control.read_abandoned_cas_publications_v1(uuid)`

分页读取已放弃且相关目录引用未在等待清退的 CAS 发布候选；列表不等于可物理删除，还需生产者缺席、引用与删除槽核验。

定义与读写实现：[31_control_cas_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/31_control_cas_publication.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.read_access_state_v1()`

读取当前受控空间的访问状态及修订投影，供访问变化和查询核验使用，不修改空间范围。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_control.read_analysis_header_v1(uuid, jsonb, uuid, uuid[])`

在指定知识范围和版本条件下读取分析入口头，包括来源当前性及可用材料边界；不是自由目录读取。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)。

### `kb_control.read_analysis_material_page_v1(uuid, uuid, uuid, uuid[], jsonb, integer, uuid[])`

按已确定分析范围分页读取材料目录，核验空间、版本和允许来源集合，游标及页数保持有界。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[analysis.py](../../src/knowledge_base/adapters/postgres/analysis.py)。

### `kb_control.read_application_terminal_task_v1(uuid, bigint)`

按操作与任务领取次数读取应用侧终态任务事实，供结果未知对账；不重放副作用。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_control.read_backup_import_manifests_v1(uuid)`

按备份范围回读纳入备份的导入清单身份，委托目录获取权威成员，不从暂存目录猜测。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[control.py](../../src/knowledge_base/adapters/postgres/control.py)。

### `kb_control.read_build_finalization_v1(uuid, uuid, text, uuid, uuid)`

在同一只读事务内核对操作、尝试和空间，按类型化列分页读取核验事实；覆盖证据使用材料与证据组合游标，完整摘要维持证据 UUID 顺序。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[build_finalization.py](../../src/knowledge_base/adapters/postgres/build_finalization.py)。

### `kb_control.read_build_governance_v1(uuid, timestamp with time zone)`

按显式裁决时刻读取构建所需空间、来源及访问治理快照；构建仍须在采用结果时复核变化。

定义与读写实现：[21_control_administrative_commands.sql](../../src/knowledge_base/adapters/postgres/baseline/21_control_administrative_commands.sql)。

### `kb_control.read_build_reuse_v1(uuid, uuid, uuid, bytea, jsonb)`

仅构建角色在当前尝试只读快照内批读最多十六项固定基准点身份；核对当前来源和配置，旧资源失效返回重算原因。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_control.read_calibration_target_v1(uuid, uuid, uuid, bytea)`

从成功封存构建取得目标空间的实际组织和原责任操作，再核对空间与已发布开发集；公共空间使用原主体组织记录评测上下文。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)；[evaluation_runs.py](../../src/knowledge_base/adapters/postgres/evaluation_runs.py)。

### `kb_control.read_evaluation_axis_page_v1(uuid, text, uuid, uuid, text)`

按空间、组织、运行和游标有界列出评测轴元数据；详细观察读取仍执行相应授权。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)；[evaluation_runs.py](../../src/knowledge_base/adapters/postgres/evaluation_runs.py)。

### `kb_control.read_evaluation_axis_v1(uuid, text, uuid, uuid, text, text, text, text[], text[], text[], timestamp with time zone)`

先重新授权指定评测轴及来源，再读取对应观察内容；内容已退休或权限失效时拒绝。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)；[evaluation_runs.py](../../src/knowledge_base/adapters/postgres/evaluation_runs.py)。

### `kb_control.read_evaluation_content_v1(uuid, text, uuid, bytea, text, uuid, text, text, text[], text[], text[], timestamp with time zone)`

按内容与评测对象的绑定重新核权后返回规范原字节；不提供仅凭内容摘要的任意读取。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)；[evaluation_storage.py](../../src/knowledge_base/adapters/postgres/evaluation_storage.py)。

### `kb_control.read_evaluation_definition_v1(uuid, text, uuid, bytea)`

在组织和空间范围匹配时读取数据集定义及修订事实；保持草稿与已确认定义的状态区别。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)；[evaluation_storage.py](../../src/knowledge_base/adapters/postgres/evaluation_storage.py)。

### `kb_control.read_evaluation_execution_input_v1(uuid, uuid, integer, timestamp with time zone, bytea, text)`

仅为匹配操作、任务尝试和输入身份的执行者读取评测原始输入；使用持久规范字节，不在恢复时重新拼装目标。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)；[evaluation_runs.py](../../src/knowledge_base/adapters/postgres/evaluation_runs.py)。

### `kb_control.read_evaluation_governance_v1(jsonb, uuid)`

按显式评测目标读取其治理快照，沿用评测专属目标和版本绑定，不冒充普通在线查询范围。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[evaluation_query.py](../../src/knowledge_base/adapters/postgres/evaluation_query.py)。

### `kb_control.read_evaluation_identifier_candidates_v1(jsonb, text, text, text, text, text[], text[], text[], uuid[], uuid[])`

在评测指定目标及当前身份范围内解析标识候选；只能返回已授权来源和材料集合中的候选。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[evaluation_query.py](../../src/knowledge_base/adapters/postgres/evaluation_query.py)。

### `kb_control.read_evaluation_model_binding_v1(uuid, bytea)`

按原操作和请求摘要读取已受理的模型快照；新操作返回空，主体授权由管理命令事务复核。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.read_evaluation_object_v1(uuid, text, uuid, bytea, text, uuid)`

在指定定义修订内读取样本、证据原子等对象及内容绑定；组织、空间或对象类别不匹配时拒绝。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)；[evaluation_storage.py](../../src/knowledge_base/adapters/postgres/evaluation_storage.py)。

### `kb_control.read_evaluation_preparation_v1(uuid, text, text[])`

按当前主体及可信管理范围读取拟稿操作与已绑定定义；平台管理员可跨组织访问，不替换原请求或自动继续执行。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)；[evaluation_preparation.py](../../src/knowledge_base/adapters/postgres/evaluation_preparation.py)。

### `kb_control.read_evaluation_reauthorization_v1(jsonb, jsonb, text, bigint, jsonb, uuid[], uuid[])`

对评测目标、候选证据及当前权限重新授权；返回本次读取可采用的闭集，不能缓存为永久授权。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[evaluation_query.py](../../src/knowledge_base/adapters/postgres/evaluation_query.py)。

### `kb_control.read_evaluation_review_input_v1(uuid, text, uuid)`

读取人工复核所需的原运行、观察与目标身份；复核内容仍须与其目标摘要精确绑定。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)；[evaluation_runs.py](../../src/knowledge_base/adapters/postgres/evaluation_runs.py)。

### `kb_control.read_evaluation_run_v1(uuid, text, uuid)`

按组织、空间和运行引用回读执行及采用结果状态；执行完成和结果登记分别表达。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)；[evaluation_runs.py](../../src/knowledge_base/adapters/postgres/evaluation_runs.py)。

### `kb_control.read_evaluation_target_v1(jsonb)`

验证并读取固定评测目标的当前结构和状态；不接受调用者自由替换知识版本或目标类别。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[evaluation_query.py](../../src/knowledge_base/adapters/postgres/evaluation_query.py)。

### `kb_control.read_management_page_v1(text, text, uuid, uuid, uuid, integer, text, jsonb)`

控制角色在只读事务按可信主体核对空间和视图，分页读取目录、操作及所属任务；不接受客户端自报身份。

定义与读写实现：[72_management_catalog.sql](../../src/knowledge_base/adapters/postgres/baseline/72_management_catalog.sql)。

### `kb_control.read_one_shot_terminal_task_v1(uuid, bigint)`

读取一次性任务指定尝试的终态与结果身份，供宿主对账；终态读取不重新运行任务。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.read_operation_authority_requirement_v1(uuid)`

向控制或导入角色返回原请求摘要及是否需要当前账户身份。空间规则发布和宿主维护均无需账户身份，各按其受理依据核验。无操作记录时不返回结果。

定义与读写实现：[72_management_catalog.sql](../../src/knowledge_base/adapters/postgres/baseline/72_management_catalog.sql)。

### `kb_control.read_operation_followup_v1(uuid)`

只读原操作的可执行后续，复用 outbox 到期和依赖条件；前置或清理任务完成后才提示处理构建，终态不自唤醒。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[control.py](../../src/knowledge_base/adapters/postgres/control.py)。

### `kb_control.read_operation_request_digest_v1(uuid)`

按操作引用读取已受理的请求摘要，用于入口重试核验；不返回请求秘密或批准另一请求。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[control.py](../../src/knowledge_base/adapters/postgres/control.py)。

### `kb_control.read_operation_status_v1(uuid, jsonb)`

按可信当前主体回读操作进度与明细；管理员可查看管理范围内的资料操作，成员只能查看本人操作。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_control.read_postgres_deletion_v1(uuid, uuid, bigint, jsonb)`

按任务、义务、尝试次数和预期退休身份回读 PostgreSQL 删除结果；不以关系改名或 WAL 重命名冒充清理完成。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[deletion.py](../../src/knowledge_base/adapters/postgres/deletion.py)。

### `kb_control.read_processing_page_v1(uuid, jsonb, text, text, uuid, uuid)`

先按当前空间授权筛选，再分页聚合活动、待办或历史；发布下属操作折叠于父记录。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.read_processing_stages_v1(uuid, jsonb, uuid)`

按授权操作汇总全部清理义务，分页读取真实入队、领取、完成时间和尝试次数。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.read_publication_parent_v1(uuid, bytea)`

按已受理子操作和请求摘要读取父发布引用，供认证适配器定位人工发布的原账户授权。

定义与读写实现：[77_publication_advancement.sql](../../src/knowledge_base/adapters/postgres/baseline/77_publication_advancement.sql)。

### `kb_control.read_publication_v1(uuid, jsonb, uuid)`

核验当前管理范围后读取同空间活动或指定历史发布。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.read_query_governance_core_v1(uuid, jsonb, uuid)`

普通查询与评测共用的治理读取核心；消费显式空间、范围和版本绑定，统一访问状态与目录事实。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_control.read_query_governance_v1(uuid)`

普通知识查询治理入口，读取当前可用版本及访问修订；不由调用者指定绕过当前发布的评测目标。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[query.py](../../src/knowledge_base/adapters/postgres/query.py)。

### `kb_control.read_query_identifier_candidates_core_v1(uuid, text, text, text, text, text[], text[], text[], jsonb, uuid[], uuid[])`

在显式范围、版本和身份条件下查询标识别名候选的共用核心；保持候选与授权材料集合一致。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_control.read_query_identifier_candidates_v1(uuid, text, text, text, text, text[], text[], text[], uuid[], uuid[])`

普通查询标识解析入口，基于当前已发布范围返回允许的来源和材料候选；不按裸标识跨空间检索。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[query.py](../../src/knowledge_base/adapters/postgres/query.py)。

### `kb_control.read_query_reauthorization_core_v1(uuid, jsonb, uuid, text, bigint, jsonb, uuid[], uuid[], jsonb)`

查询和评测共用的证据重授权核心；对显式版本、材料、来源及最新身份条件重新核验，拒绝过期范围。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_control.read_query_reauthorization_v1(uuid, jsonb, uuid, text, bigint, jsonb, uuid[], uuid[])`

普通查询结果交付前的重授权入口；确认访问修订与当前可读证据闭集，不复用检索时的旧授权结论。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[query.py](../../src/knowledge_base/adapters/postgres/query.py)。

### `kb_control.read_sealed_file_points_v1(uuid, uuid, uuid, bytea, uuid, uuid)`

工作器按当前冻结来源分页取得已封存的物理点、摘要和正文长度。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_control.read_terminal_cas_deletions_v1(uuid)`

读取指定空间已终结 CAS 删除任务及结果身份，供安全关闭或恢复对账，不重新删除内容。

定义与读写实现：[31_control_cas_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/31_control_cas_publication.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.read_visible_source_versions_v1(uuid, uuid[], jsonb)`

查询角色在已绑定空间的只读事务中批量核对整份来源版本可见性，过滤目录与原件入口且限制每批数量。

定义与读写实现：[71_authorization_privileges.sql](../../src/knowledge_base/adapters/postgres/baseline/71_authorization_privileges.sql)。

### `kb_control.record_build_processing_stage_v1()`

构建状态变更同事务写阶段历史；撤权原因决定计算结果，心跳单独更新。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.record_evaluation_execution_v1(kb_control.outbox, jsonb, bytea)`

在外部评测任务完成事务中登记经核验的执行结果和回执摘要；只承认匹配领取身份的结果，不自动执行人工采用。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.record_import_processing_stage_v1()`

导入状态变更同事务记录真实阶段与尝试；尝试被替换时保留原未知结果。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.record_postgres_deletion_retirement_v1(uuid, uuid, bigint, jsonb)`

在删除准备阶段登记原关系文件和 WAL 退休身份；后续验证必须以该不可变记录为准。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[deletion.py](../../src/knowledge_base/adapters/postgres/deletion.py)。

### `kb_control.register_acl_policy_v1(uuid, text, jsonb)`

共享资料导入与显式分享使用同一策略登记校验；核对规范字节、摘要、受众和已存在策略的一致性。

定义与读写实现：[24_control_import_commit.sql](../../src/knowledge_base/adapters/postgres/baseline/24_control_import_commit.sql)。

### `kb_control.register_cas_publication_v1(jsonb)`

核验生产者、集合和大小后登记 CAS 写入保护。同内容清理期间导入取得等待回执，只有完整登记回执授权物理写入。

定义与读写实现：[31_control_cas_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/31_control_cas_publication.sql)；[cas_publication.py](../../src/knowledge_base/adapters/postgres/cas_publication.py)。

### `kb_control.require_application_interruption_v1(kb_control.outbox, jsonb, bytea)`

核验应用停写结果与外部任务、原规范字节及摘要匹配；不把无结果文件或不确定退出视为已停写。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_control.require_evaluation_content_access_v1(uuid, text, uuid[], uuid[], text, text, text[], text[], text[], timestamp with time zone)`

核对评测对象关联的全部来源版本、材料、使用条件和当前共享授权；管理员按管理范围读取，成员按材料 ACL 读取，任一必需来源不可用即拒绝整个对象。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.require_evaluation_dataset_scope_v1(uuid, text, text[])`

核对评测空间与当前主体范围，平台管理员可跨组织访问；返回私有空间实际所属组织，公共空间返回当前主体组织，用于评测元数据分区。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.require_evaluation_target_v1(jsonb)`

校验固定评测目标 JSON 与知识空间、版本和目标类别条件；未知字段或不允许状态不能回退为普通查询。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_control.require_governed_deletion_writer_exclusion_v1(uuid)`

在空间写入前取得并核验受控删除互斥条件，防止删除阶段产生新的内容引用或生产者。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_control.require_import_retry_identity_immutable_v1()`

操作表触发器函数，拒绝修改已经绑定的导入重试前序操作身份；重试资格必须在原受理事务内建立。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_control.require_management_access_context_v1(jsonb, uuid, text, jsonb)`

核验账户管理范围与资料归属。平台管理员管理各组织，组织管理员管理本组织资料，成员按归属管理本人资料。账户设置使用规则或人工确认条件时须有当前管理职责。空间规则身份只可用于所属发布的受限子操作。

定义与读写实现：[72_management_catalog.sql](../../src/knowledge_base/adapters/postgres/baseline/72_management_catalog.sql)。

### `kb_control.require_publication_lease_v1(uuid, uuid, bigint)`

锁定父流程并核对租约、截止、修订及未结束条件，拒绝过期推进器。

定义与读写实现：[77_publication_advancement.sql](../../src/knowledge_base/adapters/postgres/baseline/77_publication_advancement.sql)。

### `kb_control.require_publication_snapshot_v1(uuid)`

核对固定资料、权限、使用规则和活动版本变化，新上传不扩大原范围。

定义与读写实现：[77_publication_advancement.sql](../../src/knowledge_base/adapters/postgres/baseline/77_publication_advancement.sql)。

### `kb_control.resolve_knowledge_scope_v1(text, text, text)`

根据受信组织、使用场景和受众类型解析当前可用知识空间；要求映射唯一，不能由任意空间引用代替。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[evaluation_query.py](../../src/knowledge_base/adapters/postgres/evaluation_query.py)；[query_session.py](../../src/knowledge_base/adapters/postgres/query_session.py)。

### `kb_control.resolve_message_knowledge_scope_v1(uuid, text, text[])`

为消息所选知识空间解析实际组织与当前状态，平台管理员可跨组织选择；已持久化会话范围由原会话绑定，不能由普通聊天请求换绑。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[query_session.py](../../src/knowledge_base/adapters/postgres/query_session.py)。

### `kb_control.reusable_publication_candidate_v1(jsonb)`

仅在版本范围、权利、规则、冲突和原活动身份完全匹配时返回已封存候选。

定义与读写实现：[77_publication_advancement.sql](../../src/knowledge_base/adapters/postgres/baseline/77_publication_advancement.sql)。

### `kb_control.route_governed_qdrant_deletions_v1(uuid, uuid)`

在受控删除事务中按触发对象和实际集合绑定安排 Qdrant 删除任务；不按名称前缀删除其他集合。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_control.rule_publication_versions_v1(uuid, uuid, uuid[], uuid)`

按原上传逐份核对组织规则、期限、版本、二次确认策略及排除项，返回当前可采用的版本。

定义与读写实现：[78_rule_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/78_rule_publication.sql)。

### `kb_control.save_evaluation_axis_v1(uuid, text, uuid, bytea, text, text, text[], text[], text[], timestamp with time zone)`

核验运行和当前访问条件后保存单轴规范观察及来源关联；同一轴身份不能写入冲突内容，内容字节与摘要一起核对。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)；[evaluation_runs.py](../../src/knowledge_base/adapters/postgres/evaluation_runs.py)。

### `kb_control.save_evaluation_objects_v1(uuid, text, uuid, bytea, bytea[])`

在指定草稿定义下分批保存规范对象字节，复算摘要并核对预登记对象清单；每个对象仍遵守独立容量限制。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)；[evaluation_storage.py](../../src/knowledge_base/adapters/postgres/evaluation_storage.py)。

### `kb_control.save_evaluation_review_v1(uuid, text, uuid, uuid, bytea, bigint, text, text, text[], text[], text[], timestamp with time zone)`

绑定复核请求、目标摘要及预期修订，核验当前权限后保存人工复核规范字节；同一请求幂等，旧修订不能覆盖新复核。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)；[evaluation_runs.py](../../src/knowledge_base/adapters/postgres/evaluation_runs.py)。

### `kb_control.set_query_space_v1(uuid)`

为当前事务设置已核验知识空间上下文，供 RLS 目录读取使用；事务结束后失效，不是持久数据库配置。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)；[evaluation_query.py](../../src/knowledge_base/adapters/postgres/evaluation_query.py)；[preview.py](../../src/knowledge_base/adapters/postgres/preview.py)。

### `kb_control.signal_publication_step_v1(uuid)`

子操作提交实际进展时使同一确认修订的原发布到期，通知仅唤醒既有领取入口。

定义与读写实现：[77_publication_advancement.sql](../../src/knowledge_base/adapters/postgres/baseline/77_publication_advancement.sql)。

### `kb_control.source_restore_reason_v1(uuid, uuid, timestamp with time zone, jsonb)`

按当前管理主体核对空间状态、来源恢复条件、永久删除义务和材料 ACL，返回确定的拒绝原因；允许时返回空值，目录读取与恢复命令共用。

定义与读写实现：[21_control_administrative_commands.sql](../../src/knowledge_base/adapters/postgres/baseline/21_control_administrative_commands.sql)。

### `kb_control.space_cleanup_claimed_v1(uuid)`

检查指定空间是否有已领取的治理清理义务，供写入和导入排队共用。

定义与读写实现：[28_control_reads_and_scope.sql](../../src/knowledge_base/adapters/postgres/baseline/28_control_reads_and_scope.sql)。

### `kb_control.stage_access_change_v1(jsonb, bytea)`

按规范访问变化原字节及摘要准备空间待决访问修订；保持单一待决操作和当前修订加一的关系，冲突时拒绝。

定义与读写实现：[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)。

### `kb_control.start_publication_v1(uuid, uuid, text, bigint, jsonb, bigint)`

首次确认完整预检并固定策略；同空间已有未结束流程时返回原流程，原身份重放须摘要一致。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.verify_publication_result_v1(uuid, uuid)`

同时核对启用操作成功、空间活动版本和封存成员与确认范围一致。

定义与读写实现：[77_publication_advancement.sql](../../src/knowledge_base/adapters/postgres/baseline/77_publication_advancement.sql)。

## 索引

### `kb_catalog.canonical_document_cas_reference_lookup`

按空间及内容对象定位规范文档引用，支持 CAS 保护和删除前引用核验。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.evidence_unit_cas_reference_lookup`

按空间及内容摘要定位证据单元引用，防止仍被检索目录引用的 CAS 对象被回收。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.evidence_unit_version_inventory`

按空间、知识版本、构建尝试和证据单元稳定遍历构建清单，支持独立清点与摘要核验。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.file_evidence_member_origin`

按空间、物理构建和来源版本核对仍采用此包的成员。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.identifier_alias_lookup`

在空间及标识类型范围内按规范化值查找别名候选；访问条件仍由查询入口核验。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.import_package_processing_claim_unique`

同一有效处理租约只属于一个导入包，包与操作各自保持唯一。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.import_package_processing_operation_unique`

同一操作只能拥有一条正在 processing 的导入包记录，防止操作领取绑定分叉。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.import_package_terminal_operation_unique`

非空终态操作引用只允许对应一个导入包，防止终态失败或成功证据被复用。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.material_analysis_node_order`

按规范文档及材料定位顺序支持分析页面读取，避免每页重新扫描并排序材料全集。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.material_cas_reference_lookup`

按空间及内容摘要定位材料引用，用于删除和 CAS 保护核验。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.source_object_cas_reference_lookup`

按空间及内容对象引用定位原始来源文件，支持内容引用保护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.source_object_content_lookup`

按空间、原始对象摘要及来源版本定位内容目录，用于管理查询与同内容引用核验。

定义与读写实现：[72_management_catalog.sql](../../src/knowledge_base/adapters/postgres/baseline/72_management_catalog.sql)。

### `kb_catalog.source_recycle_due_idx`

只覆盖已回收来源，按永久清理截止及空间、来源定位到期候选；清理仍需核对原回收操作。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.cas_object_lifecycle_reclaim_lookup`

只覆盖已被回收任务占用的生命周期槽，支持按任务关闭及恢复对账。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.cas_publication_object_protection`

按空间及内容摘要找到关联发布，核对成员是否仍受未结算发布保护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.cas_publication_unsettled`

覆盖尚未完成回收准备的发布头，用于有限回收候选选择；索引名称不代表 settled_at 必然为空。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.deletion_one_open_target_unique`

同一触发对象和目标最多存在一条 pending、running 或 failed 删除义务；空空间引用也按同一身份比较。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.deletion_one_postgres_relation_action_per_trigger`

同一删除触发对象只允许一项 PostgreSQL 关系删除动作，防止重复物理退休准备。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.deletion_operation_status_lookup_v1`

按创建操作及截止读取删除义务，覆盖状态投影以支持操作进度查询。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.evaluation_axis_content`

只对未退休单轴观察建立内容摘要查找路径，支持内容保留和删除关联判断。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_axis_origins`

对单轴观察来源数组建立 GIN 查询路径，用于来源治理影响定位。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_axis_review`

在未退休单轴观察中按空间和人工复核目标查找对应记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_axis_sources`

对单轴观察来源版本数组建立 GIN 查询路径，用于版本治理与保留判断。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_object_content`

只对未退休定义对象建立内容摘要查找路径，支持内容引用保护。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_object_origins`

对定义对象来源数组建立 GIN 查询路径，定位来源撤权或删除影响范围。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_object_sources`

对定义对象来源版本数组建立 GIN 查询路径，支持来源版本治理关联查询。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_finished`

只覆盖已有执行完成时刻的评测运行，支持按完成时间及运行引用选择保留到期候选。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.operation_import_retry_previous_lookup_v1`

按空间和前序操作引用查找后续的资料包导入重试，仅索引有前序操作的记录。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.operation_space_unfinished_lookup_v1`

按空间和操作引用定位未完成操作，用于受控删除与写者互斥核验。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.outbox_backup_stage_once_per_operation`

每个操作的各固定备份阶段只允许一条对应外部任务，防止重复备份副作用。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.outbox_deletion_obligation_once`

同一删除义务引用最多安排一个 kb-deletion-once 任务，保持义务与执行身份唯一。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.outbox_operation_status_lookup_v1`

按操作及任务引用稳定读取外部任务状态，支持操作进度投影。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.outbox_release_evaluation_once_per_operation`

每个操作只允许一个发布评测外部任务，防止同一操作重复执行评测副作用。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.outbox_restore_stage_once_per_operation`

每个恢复操作的固定恢复及验证阶段分别保持任务唯一。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.outbox_scheduled_backup_verify_trigger_slot_backup_set`

同一周期验证触发码、UTC 计划槽及备份集只安排一次恢复验证，避免调度重试重复受理。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.outbox_space_unfinished_lookup_v1`

按空间、操作及下次执行时刻定位未完成任务，支持空间治理和调度。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.processing_preview_package`

按导入尝试定位预览可读性阶段，不扫描其他处理阶段。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.processing_stage_open`

每个操作、类别和尝试至多一个未结束阶段，阻止并列虚构活动。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.processing_stage_operation`

按操作和阶段 UUID 倒序读取有界历史。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.space_active_private_mapping_unique`

同一组织及使用场景最多有一个 active 或 closing 的私有空间，关闭过程不提前释放映射。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.space_active_public_mapping_unique`

同一使用场景最多有一个 active 或 closing 的平台公开空间，保证范围解析唯一。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.space_publication_active`

部分唯一索引，限制每个空间至多一个未结束发布。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication_due`

未结束发布的扫描时间索引，供周期恢复有界领取。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.uq_kb_control_build_attempt_single_active`

全库同时最多一个 running 或 revoking 构建尝试；撤销未结束前不允许另一个构建占用写资源。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

## 约束

### `kb_catalog.canonical_document.canonical_document_canonical_digest_check`

内容摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.canonical_document.canonical_document_canonical_document_ref_check`

规范文档引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.canonical_document.canonical_document_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.canonical_document.canonical_document_size_bytes_check`

字节数必须大于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.canonical_document.canonical_document_space_ref_document_parse_result_ref_fkey`

关联 kb_catalog.document_parse_result 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.canonical_document.canonical_document_space_ref_source_version_ref_canonical_d_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.canonical_document.canonical_document_space_ref_source_version_ref_fkey`

关联 kb_catalog.source_version 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.canonical_document.canonical_document_structural_inventory_digest_check`

结构盘点摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.document_parse_result.document_parse_result_document_parse_result_ref_check`

解析结果引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.document_parse_result.document_parse_result_input_inventory_digest_check`

输入结构清单摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.document_parse_result.document_parse_result_locator_rebuild_failure_count_check`

定位符重建失败数不得小于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.document_parse_result.document_parse_result_output_inventory_digest_check`

输出结构清单摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.document_parse_result.document_parse_result_parser_identity_digest_check`

解析器身份摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.document_parse_result.document_parse_result_parser_identity_record_check`

parser_identity 可以为 NULL；非空时必须为 JSON 对象，且其 PostgreSQL JSONB 文本转 UTF-8 后的 SHA-256 必须等于 parser_identity_digest。导入完成入口另行要求完整解析器声明。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[11_catalog_import_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/11_catalog_import_completion.sql)。

### `kb_catalog.document_parse_result.document_parse_result_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.document_parse_result.document_parse_result_space_ref_source_object_ref_fkey`

关联 kb_catalog.source_object 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.document_parse_result.document_parse_result_state_check`

解析状态只能使用当前受控闭集：complete, complete_with_known_limitations, incomplete, unverifiable。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.evidence_unit_attempt_material_ordinal_unique`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.evidence_unit.evidence_unit_content_byte_range_valid`

证据内容字节范围采用左闭右开区间，起点非负且终点严格大于起点，禁止空或反向片段。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.evidence_unit_content_digest_check`

内容摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.evidence_unit_content_object_identity`

证据单元内容对象引用必须等于 sha256: 加 content_digest 的小写十六进制，防止引用与摘要分离。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.evidence_unit_evidence_unit_ref_check`

证据单元引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.evidence_unit_ordinal_nonnegative`

单元顺序不得小于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.evidence_unit_parent_stable_locator_nonempty`

证据单元父稳定定位引用不能为空或含控制字符，保证定位身份可安全传递。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.evidence_unit_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.evidence_unit.evidence_unit_point_write_digest_length`

点写入摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.evidence_unit_required_relations_digest_length`

必需关系摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.evidence_unit_retrieval_input_digest_length`

检索输入摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.evidence_unit_space_ref_attempt_ref_knowledge_version_ref_fkey`

关联 kb_control.build_attempt 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.evidence_unit.evidence_unit_space_ref_knowledge_version_ref_attempt_ref__fkey`

关联 kb_catalog.evidence_unit 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.evidence_unit.evidence_unit_space_ref_knowledge_version_ref_attempt_ref__key1`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.evidence_unit.evidence_unit_space_ref_knowledge_version_ref_attempt_ref_m_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.evidence_unit.evidence_unit_space_ref_material_ref_fkey`

关联 kb_catalog.material 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.evidence_unit.evidence_unit_space_ref_unit_identity_digest_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.evidence_unit.evidence_unit_token_count_check`

令牌数量必须大于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.evidence_unit_token_range_valid`

证据 token 范围采用左闭右开区间；起点非负、终点严格递增，token_count 必须等于区间长度。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.evidence_unit.evidence_unit_unit_identity_digest_check`

单元身份摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_evidence_member.file_evidence_member_build_input_digest_check`

发布构建输入摘要为 32 字节。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_evidence_member.file_evidence_member_check`

物理包在本尝试创建时须同时属于本版本。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_evidence_member.file_evidence_member_file_review_digest_check`

单来源治理投影摘要为 32 字节。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_evidence_member.file_evidence_member_pkey`

一份来源版本在同空间的一次发布尝试中仅有一个封存包。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_evidence_member.file_evidence_member_space_ref_attempt_ref_knowledge_versi_fkey`

目标发布与尝试必须在同一空间内匹配。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.file_evidence_member.file_evidence_member_space_ref_origin_attempt_ref_origin_v_fkey`

物理包所在空间、发布版本和构建尝试必须匹配。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.file_evidence_member.file_evidence_member_space_ref_source_version_ref_fkey`

采用的来源版本必须属于目标空间。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.file_point_receipt.file_point_receipt_pkey`

每个发布尝试中的一个原物理分段只接受一个写入回执。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_point_receipt.file_point_receipt_point_write_digest_check`

实际写入摘要固定为 32 字节。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_point_receipt.file_point_receipt_space_ref_knowledge_version_ref_attempt_fkey`

回执必须属于同空间、版本、尝试及来源的文件成员。随成员删除回执。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.file_point_receipt.file_point_receipt_space_ref_origin_point_ref_fkey`

原始点必须是同一空间内已有的文件证据单元。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.freshness_snapshot.freshness_snapshot_access_revision_check`

访问修订号必须大于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.freshness_snapshot.freshness_snapshot_check`

当前性快照有效截止必须晚于评估时刻，禁止零长度或反向有效窗口。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.freshness_snapshot.freshness_snapshot_freshness_policy_digest_check`

资料时效规则摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.freshness_snapshot.freshness_snapshot_freshness_snapshot_ref_check`

资料时效快照引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.freshness_snapshot.freshness_snapshot_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.freshness_snapshot.freshness_snapshot_snapshot_digest_check`

快照摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.freshness_snapshot.freshness_snapshot_source_version_universe_digest_check`

全部来源版本摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.freshness_snapshot.freshness_snapshot_space_ref_knowledge_version_ref_fkey`

关联 kb_control.knowledge_version 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.freshness_snapshot.freshness_snapshot_space_ref_snapshot_digest_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.freshness_snapshot.freshness_snapshot_supersession_digest_check`

撤回与取代摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.identifier_alias.identifier_alias_alias_ref_check`

别名引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.identifier_alias.identifier_alias_normalized_value_check`

标识别名的规范值不得为空或含控制字符，避免不可定位的查询候选。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.identifier_alias.identifier_alias_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.identifier_alias.identifier_alias_space_ref_identifier_type_normalized_value_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.identifier_alias.identifier_alias_space_ref_material_ref_fkey`

关联 kb_catalog.material 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.identifier_alias.identifier_alias_space_ref_source_version_ref_fkey`

关联 kb_catalog.source_version 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.import_package.import_package_check`

导入包 processing 状态必须持有阶段、领取、截止、心跳及操作且尚无终态；accepted 必须有结束时间与终态操作且失败数组为空；拒绝、失败或取消必须释放处理字段并保留非空失败数组。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.import_package_import_package_ref_check`

导入包引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.import_package_manifest_digest_check`

清单摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.import_package_object_count_check`

对象数量必须在 1 至 1000 之间；单位及来源见字段说明。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.import_package_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.import_package.import_package_processing_claim_ref_check`

处理占用引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.import_package_processing_revision_check`

处理修订号必须大于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.import_package_processing_stage_check`

当前处理阶段只能使用当前受控闭集：identity_check, malware_scan, parse, content_scan, catalog_commit。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.import_package_producer_identity_source_check`

生产者认证来源只能使用当前受控闭集：workbench。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.import_package_producer_ref_check`

生产者引用不得为空文本，避免丢失可定位的业务标签或主体身份。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.import_package_space_ref_manifest_digest_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.import_package.import_package_space_ref_processing_operation_ref_fkey`

关联 kb_control.operation 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.import_package.import_package_space_ref_terminal_operation_ref_fkey`

关联 kb_control.operation 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.import_package.import_package_state_check`

处理状态只能使用当前受控闭集：processing, accepted, rejected, failed_retryable, failed_terminal, canceled。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.import_package.import_package_total_size_bytes_check`

总字节数必须在 1 至 8589934592 之间；单位及来源见字段说明。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.malware_scan_result.malware_scan_result_check`

仅 clean 扫描结果不携带 result_code；其他结果必须有原因码，不能以缺失原因将不确定扫描解释为干净。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.malware_scan_result.malware_scan_result_input_digest_check`

输入摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.malware_scan_result.malware_scan_result_malware_scan_result_ref_check`

扫描结果引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.malware_scan_result.malware_scan_result_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.malware_scan_result.malware_scan_result_scan_stage_check`

扫描阶段只能使用当前受控闭集：raw, canonical。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.malware_scan_result.malware_scan_result_scanner_identity_digest_check`

扫描器身份摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.malware_scan_result.malware_scan_result_space_ref_source_object_ref_fkey`

关联 kb_catalog.source_object 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.malware_scan_result.malware_scan_result_state_check`

扫描状态只能使用当前受控闭集：clean, detected, error, timeout, unknown。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.material.material_content_digest_check`

内容摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.material.material_derivation_digest_check`

派生摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.material.material_material_ref_check`

材料引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.material.material_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.material.material_space_ref_canonical_document_ref_fkey`

关联 kb_catalog.canonical_document 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.material.material_space_ref_canonical_document_ref_stable_locator_re_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.material.material_space_ref_derivation_digest_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.material.material_space_ref_source_version_ref_fkey`

关联 kb_catalog.source_version 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.material_acl_binding.material_acl_binding_effective_access_revision_check`

生效访问修订号必须大于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.material_acl_binding.material_acl_binding_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.material_acl_binding.material_acl_binding_space_ref_acl_policy_ref_acl_policy_v_fkey`

关联 kb_control.acl_policy 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.material_acl_binding.material_acl_binding_space_ref_material_ref_fkey`

关联 kb_catalog.material 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.material_acl_binding.material_acl_binding_space_ref_updated_operation_ref_fkey`

关联 kb_control.operation 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.retrieval_manifest.retrieval_manifest_check`

检索清单点数必须等于证据单元数，保证一单元一检索点的数量对应。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.retrieval_manifest.retrieval_manifest_collection_schema_digest_check`

集合结构摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.retrieval_manifest.retrieval_manifest_evidence_unit_count_check`

证据单元数量必须大于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.retrieval_manifest.retrieval_manifest_index_finalization_record_digest_check`

索引最终化记录摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.retrieval_manifest.retrieval_manifest_manifest_digest_check`

清单摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.retrieval_manifest.retrieval_manifest_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.retrieval_manifest.retrieval_manifest_point_count_check`

索引点数量必须大于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.retrieval_manifest.retrieval_manifest_point_evidence_inventory_digest_check`

点证据清单摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.retrieval_manifest.retrieval_manifest_qdrant_record_inventory_digest_check`

点写入清单摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.retrieval_manifest.retrieval_manifest_retrieval_manifest_ref_check`

检索清单引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.retrieval_manifest.retrieval_manifest_space_ref_attempt_ref_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.retrieval_manifest.retrieval_manifest_space_ref_attempt_ref_knowledge_version_fkey`

关联 kb_control.build_attempt 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.retrieval_manifest.retrieval_manifest_space_ref_knowledge_version_ref_fkey`

关联 kb_control.knowledge_version 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.retrieval_manifest.retrieval_manifest_space_ref_manifest_digest_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.source.source_access_state_check`

访问状态只能使用当前受控闭集：readable, recycled, revoked。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.source_assigned_policy_check`

显式资料 ACL 引用和正整数版本须同时存在或同时为空，禁止半份绑定。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.source_assigned_policy_fkey`

显式资料 ACL 必须引用同一空间中的已登记策略及版本。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.source.source_current_version_same_source_fk`

关联 kb_catalog.source_version 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。本约束可延迟到事务结束核验，允许同一事务建立相互依赖记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.source.source_owner_identity_source_check`

资料归属的认证来源只能为当前共享身份合同支持的 workbench。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.source_owner_ref_check`

资料所有者引用保持非空且长度有界；不从工作台暂存上传反推。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.source_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.source.source_recycle_operation_fk`

关联 kb_control.operation 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.source.source_recycle_state_check`

未回收来源的回收时间、截止和操作均为空且状态不能为 recycled；已回收三项均非空，截止恰为回收时刻加三十天，状态仅 recycled 或 revoked。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.source_source_label_check`

来源标签不得为空文本，避免丢失可定位的业务标签或主体身份。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.source_source_ref_check`

来源引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[10_catalog_import_entry.sql](../../src/knowledge_base/adapters/postgres/baseline/10_catalog_import_entry.sql)。

### `kb_catalog.source.source_space_ref_created_operation_ref_fkey`

关联 kb_control.operation 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.source_object.source_object_directory_acl_policy_version_check`

目录 ACL 版本必须为正整数，不能把缺失策略当作公开。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_object.source_object_directory_policy_fkey`

原件目录绑定必须引用同一空间内已登记的 ACL 策略及版本。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.source_object.source_object_object_digest_check`

文件摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_object.source_object_original_filename_check`

可选原文件名非空时长度为 1 至 255 字符，至少有一个非空白字符，禁止控制字符、斜杠和反斜杠；不把文件名当作路径。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_object.source_object_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.source_object.source_object_relative_path_check`

原始对象相对路径禁止绝对路径起点及 .、.. 点段，防止越出所属导入范围。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_object.source_object_size_bytes_check`

字节数必须在 1 至 104857600 之间；单位及来源见字段说明。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_object.source_object_source_object_ref_check`

来源对象引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_object.source_object_space_ref_source_version_ref_fkey`

关联 kb_catalog.source_version 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.source_object.source_object_space_ref_source_version_ref_relative_path_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.source_version.source_version_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.source_version.source_version_rights_basis_ref_check`

权利依据引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.source_version_rights_complete`

待确认版本的权利字段整组为空；确认后依据、声明及引用完整且绑定同一空间、来源和版本。有限到期须在依据窗口内；空截止须有明确长期确认，确认声明、依据和版本声明的截止均为空。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.source_version_rights_confirmation_check`

权利确认操作和记录必须同时为空或完整存在；非空确认须有权利依据并与当前空间、来源、版本及操作引用一致，不能重写原清单身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.source_version_rights_confirmation_fkey`

关联 kb_control.operation 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.source_version.source_version_rights_declaration_ref_check`

权利声明引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.source_version_source_lineage_ref_check`

来源关系引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.source_version_source_version_digest_check`

版本摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.source_version_source_version_ref_check`

来源版本引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.source_version.source_version_space_ref_import_package_ref_fkey`

关联 kb_catalog.import_package 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.source_version.source_version_space_ref_source_ref_fkey`

关联 kb_catalog.source 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。本约束可延迟到事务结束核验，允许同一事务建立相互依赖记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_catalog.source_version.source_version_space_ref_source_ref_source_version_ref_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.source_version.source_version_space_ref_source_ref_version_label_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_catalog.source_version.source_version_space_ref_source_version_digest_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.access_change.access_change_access_revision_check`

访问修订号必须大于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.access_change_change_digest_check`

访问变更摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.access_change_change_digest_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.access_change_change_ref_check`

变更引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.access_change_change_ref_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.access_change_change_type_check`

变更类型只能使用当前受控闭集：space_created, import_package_accepted, space_closing, space_closed, material_policy_assigned, source_policy_assigned, source_revoked, source_recycled, source_restored, source_rights_confirmed, source_rights_expired。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.access_change_check`

访问变更摘要必须等于 change_canonical_bytes 原始规范字节的 SHA-256，防止内容与摘要换绑；不能从另一 JSON 表示重算替代原字节。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.access_change_object_kind_check`

对象类型只能使用当前受控闭集：space, source, material, acl_policy。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.access_change_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.access_change_schema_version_check`

模式版本固定为 1，未知记录格式必须由明确的版本治理处理。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.access_change_space_ref_fkey`

关联 kb_control.space_registry 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.access_change.access_change_space_ref_operation_ref_fkey`

关联 kb_control.operation 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.acl_policy.acl_policy_acl_policy_ref_check`

访问规则引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.acl_policy_canonical_digest_check`

规范摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.acl_policy_check`

可选 ACL 到期时刻必须晚于生效时刻；空到期表示本约束不设置额外结束点，实际授权仍受其他治理条件限制。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.acl_policy_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.acl_policy.acl_policy_policy_kind_check`

规则种类只能使用当前受控闭集：space_authenticated, restricted。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.acl_policy_policy_version_check`

规则版本必须大于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.acl_policy_schema_version_check`

模式版本固定为 1，未知记录格式必须由明确的版本治理处理。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.acl_policy_selector_arrays_check`

ACL 六类允许与拒绝主体选择器必须为 JSON 数组；元素身份、排序去重等由受控输入合同进一步核验。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.acl_policy.acl_policy_space_ref_canonical_digest_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.acl_policy.acl_policy_space_ref_fkey`

关联 kb_control.space_registry 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.backup_set.backup_set_artifact_inventory_digest_check`

制品清单摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.backup_set_backup_set_ref_check`

备份集合引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.backup_set_check`

备份状态为 complete 或 verified 当且仅当资料库快照、PostgreSQL 备份及来源与制品清单库引用全部齐备，不能只凭某一组件成功标记完整。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.backup_set_check1`

备份状态为 verified 当且仅当 verified_at 非空，区分已完成备份与已完成恢复验证。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.backup_set_created_operation_ref_fkey`

关联 kb_control.operation 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.backup_set.backup_set_created_operation_ref_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.backup_set.backup_set_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.backup_set.backup_set_schema_version_check`

模式版本固定为 1，未知记录格式必须由明确的版本治理处理。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.backup_set_source_inventory_digest_check`

来源清单摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.backup_set_space_inventory_digest_check`

空间清单摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.backup_set.backup_set_state_check`

备份状态只能使用当前受控闭集：creating, complete, verified, failed。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.build_attempt.build_attempt_attempt_ref_check`

构建尝试引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.build_attempt_check`

检索集合名必须由当前 space_ref 和 attempt_ref 按固定规则构造，不能将构建写入另一空间或尝试的集合。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.build_attempt_check1`

构建写凭据截止必须恰为 started_at 加二十四小时；重试不得随意延长凭据期限。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.build_attempt_check2`

工作器启动引用与单调启动时间心跳必须同时为空或非空，避免只持有半份进程身份。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.build_attempt_check3`

running 或 revoking 尝试必须尚无结束时间，其他状态必须已有结束时间。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.build_attempt_check4`

failed、canceled 或 orphaned 尝试必须有失败码，其余状态不能携带该字段。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.build_attempt_check5`

成功构建不能携带失败码，保持终态结果单一。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.build_attempt_check6`

构建成功当且仅当已绑定检索清单引用，不能用缺少清单的结果发布版本。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.build_attempt_collection_ref_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.build_attempt.build_attempt_heartbeat_boottime_ns_check`

最近心跳单调时间不得小于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.build_attempt_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.build_attempt.build_attempt_retrieval_manifest_same_space_fk`

关联 kb_catalog.retrieval_manifest 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。本约束可延迟到事务结束核验，允许同一事务建立相互依赖记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.build_attempt.build_attempt_reuse_base_check`

有基准时必须具备计算配置身份，且集合由同空间和基准尝试派生。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.build_attempt_space_ref_attempt_ref_knowledge_version_ref_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.build_attempt.build_attempt_space_ref_created_operation_ref_fkey`

关联 kb_control.operation 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.build_attempt.build_attempt_space_ref_knowledge_version_ref_fkey`

将构建尝试的 (space_ref, knowledge_version_ref) 关联到 knowledge_version 的同名复合键，保证尝试处理的版本存在且属于同一空间；不决定该版本是否采用这次尝试。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.build_attempt.build_attempt_state_check`

尝试状态只能使用当前受控闭集：running, revoking, succeeded, failed, canceled, orphaned。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.build_attempt_vector_profile_check`

配置身份为空或恰为 32 字节 SHA-256。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.build_attempt_worker_start_ref_check`

工作进程启动引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.build_attempt_writer_credential_ref_check`

写入凭据引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[25_control_build_completion.sql](../../src/knowledge_base/adapters/postgres/baseline/25_control_build_completion.sql)。

### `kb_control.build_attempt.build_attempt_writer_credential_ref_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.cas_object_lifecycle.cas_object_lifecycle_check`

回收任务引用和回收令牌必须同时为空或非空，保证删除槽所有权完整。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_object_lifecycle.cas_object_lifecycle_generation_check`

generation不得小于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_object_lifecycle.cas_object_lifecycle_object_digest_check`

object_digest的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_object_lifecycle.cas_object_lifecycle_outbox_fkey`

关联 kb_control.outbox 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.cas_object_lifecycle.cas_object_lifecycle_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.cas_object_lifecycle.cas_object_lifecycle_reclaim_token_check`

reclaim_token非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_object_lifecycle.cas_object_lifecycle_size_bytes_check`

size_bytes不得小于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_object_lifecycle.cas_object_lifecycle_size_identity`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.cas_object_lifecycle.cas_object_lifecycle_space_fkey`

关联 kb_control.space_registry 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.cas_publication.cas_publication_check`

回收准备时刻与生产者缺席摘要必须同时为空或非空，不能只凭时间认为已具备回收证明。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.cas_publication_check1`

准备回收的发布必须已经结算，未结算发布仍保护其成员。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.cas_publication_check2`

结算时间、依据及摘要必须整组为空或整组非空，禁止部分结算事实。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.cas_publication_collection_digest_check`

collection_digest的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.cas_publication_operation_fkey`

关联 kb_control.operation 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.cas_publication.cas_publication_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.cas_publication.cas_publication_producer_absence_digest_check`

producer_absence_digest的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.cas_publication_producer_kind_check`

producer_kind只能使用当前受控闭集：import, build。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.cas_publication_publication_ref_check`

publication_ref非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.cas_publication_settlement_basis_check`

settlement_basis只能使用当前受控闭集：adopted, producer_absent。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.cas_publication_settlement_digest_check`

settlement_digest的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication.cas_publication_space_identity`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.cas_publication_object.cas_publication_object_lifecycle_fkey`

关联 kb_control.cas_object_lifecycle 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.cas_publication_object.cas_publication_object_object_digest_check`

object_digest的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.cas_publication_object.cas_publication_object_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.cas_publication_object.cas_publication_object_publication_fkey`

关联 kb_control.cas_publication 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.cas_publication_object.cas_publication_object_size_bytes_check`

size_bytes不得小于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.deletion_obligation_check`

backup_set 和 recovery_check 删除触发必须无空间；operation 触发可有或无空间；其余触发必须有空间，不能把任意目标当作全局对象。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.deletion_obligation_check1`

answer 触发引用必须为精确三字段规范 JSON，包含授权空间、会话及消息引用，授权空间须等于 space_ref；其他触发引用必须为规范 UUIDv7。禁止自由文本或额外字段扩展删除目标。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.deletion_obligation_check2`

删除目标类别必须属于对应触发对象的固定允许集合；CAS 发布只能删除 publication_cas，运维操作等全局触发不能扩展为任意内容删除。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.deletion_obligation_check3`

删除目标引用不得为空或含控制字符；PostgreSQL 关系与 WAL 目标必须按原触发类型和引用组成，operation 触发引用必须等于创建操作。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.deletion_obligation_check4`

成功删除义务必须同时保存结果摘要和完成时间；pending、running 或 failed 必须不含成功证据。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.deletion_obligation_check5`

PostgreSQL 退休 WAL 文件名仅允许关系删除目标填写，且必须为 24 位大写十六进制，避免自由文件路径进入物理验证。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.deletion_obligation_obligation_ref_check`

删除任务引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.deletion_obligation_outbox_ref_fkey`

关联 kb_control.outbox 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.deletion_obligation.deletion_obligation_outbox_ref_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.deletion_obligation.deletion_obligation_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.deletion_obligation.deletion_obligation_result_digest_check`

删除结果摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.deletion_obligation_space_ref_created_operation_ref_fkey`

关联 kb_control.operation 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.deletion_obligation.deletion_obligation_space_ref_obligation_ref_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.deletion_obligation.deletion_obligation_state_check`

任务状态只能使用当前受控闭集：pending, running, succeeded, failed。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.deletion_obligation_target_kind_check`

删除位置类型只能使用当前受控闭集：publication_cas, source_cas, canonical_content, evidence_content, qdrant_collection, postgres_relation, postgres_wal, identifier_alias, snapshot_staging, cache, grounded_answer, backup_snapshot, build_workspace, writer_credential, task_workspace, content_log。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.deletion_obligation.deletion_obligation_trigger_object_kind_check`

触发对象类型只能使用当前受控闭集：cas_publication, space, source_version, knowledge_version, build_attempt, evaluation_run, answer, backup_set, operation, recovery_check, source_lineage。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.evaluation_content.evaluation_content_canonical_bytes_check`

canonical_bytes非空时字节长度必须在 1 至 33554432 之间；写入口可按具体内容类型施加更小容量，表上限不扩大接口承诺。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_content.evaluation_content_check`

content_digest必须等于 canonical_bytes 原始规范字节的 SHA-256，防止内容与摘要换绑；不能从另一 JSON 表示重算替代原字节。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_content.evaluation_content_content_digest_check`

content_digest的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_content.evaluation_content_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_content.evaluation_content_space_ref_fkey`

关联 kb_control.space_registry 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_dataset.evaluation_dataset_draft_fkey`

关联 kb_control.evaluation_definition 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_dataset.evaluation_dataset_head_check`

数据集至少保留已确认定义头或草稿头之一，禁止没有任何定义的空壳身份。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_dataset.evaluation_dataset_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_dataset.evaluation_dataset_space_ref_dataset_ref_current_definitio_fkey`

关联 kb_control.evaluation_definition 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.evaluation_definition_base_published_digest_check`

base_published_digest的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.evaluation_definition_check`

definition_digest必须等于 definition_canonical_bytes 原始规范字节的 SHA-256，防止内容与摘要换绑；不能从另一 JSON 表示重算替代原字节。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.evaluation_definition_confirmation_check`

定义发布时间、确认主体和身份来源必须同时为空或非空，不能用部分字段冒充人工确认。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.evaluation_definition_confirmed_by_check`

confirmed_by只允许 1 至 128 位字母、数字、下划线或短横线，保证主体引用可安全传递。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.evaluation_definition_confirmed_by_identity_source_check`

confirmed_by_identity_source只能使用当前受控闭集：workbench。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.evaluation_definition_created_by_check`

created_by只允许 1 至 128 位字母、数字、下划线或短横线，保证主体引用可安全传递。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.evaluation_definition_created_by_identity_source_check`

created_by_identity_source只能使用当前受控闭集：workbench。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.evaluation_definition_dataset_ref_check`

dataset_ref非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.evaluation_definition_definition_canonical_bytes_check`

definition_canonical_bytes非空时字节长度必须在 1 至 1048576 之间；写入口可按具体内容类型施加更小容量，表上限不扩大接口承诺。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.evaluation_definition_definition_digest_check`

definition_digest的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.evaluation_definition_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.evaluation_definition_predecessor_digest_check`

predecessor_digest的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.evaluation_definition_space_ref_fkey`

关联 kb_control.space_registry 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.evaluation_definition_object_check`

评测定义对象的来源版本、来源和材料数组不得包含 NULL 元素；空材料数组与含空成员的数组含义不同。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.evaluation_definition_object_content_digest_check`

content_digest的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.evaluation_definition_object_object_kind_check`

object_kind只能使用当前受控闭集：sample, evidence_atom, qualification, counterpart_manifest。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.evaluation_definition_object_object_ref_check`

object_ref非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.evaluation_definition_object_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.evaluation_definition_object_size_bytes_check`

size_bytes必须在 1 至 1048576 之间；单位及来源见字段说明。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.evaluation_definition_object_source_refs_check`

source_refs至少包含一个成员，禁止没有任何来源依据的评测记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.evaluation_definition_object_source_version_refs_check`

source_version_refs至少包含一个成员，禁止没有任何来源依据的评测记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.evaluation_definition_object_space_ref_dataset_ref_definit_fkey`

关联 kb_control.evaluation_definition 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_human_review.evaluation_human_review_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_human_review.evaluation_human_review_request_ref_check`

request_ref非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_human_review.evaluation_human_review_review_canonical_bytes_check`

review_canonical_bytes非空时字节长度必须在 1 至 16384 之间；写入口可按具体内容类型施加更小容量，表上限不扩大接口承诺。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_human_review.evaluation_human_review_revision_check`

revision必须大于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_human_review.evaluation_human_review_space_ref_fkey`

关联 kb_control.space_registry 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_human_review.evaluation_human_review_space_ref_request_ref_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_human_review.evaluation_human_review_target_digest_check`

target_digest的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_preparation.evaluation_preparation_check`

拟稿已生成定义摘要与简要结果规范字节必须同时为空或非空，防止只有半份准备结果。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)。

### `kb_control.evaluation_preparation.evaluation_preparation_operation_ref_fkey`

关联 kb_control.operation 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)。

### `kb_control.evaluation_preparation.evaluation_preparation_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)。

### `kb_control.evaluation_preparation.evaluation_preparation_prepared_result_canonical_bytes_check`

prepared_result_canonical_bytes非空时字节长度必须在 1 至 1024 之间；写入口可按具体内容类型施加更小容量，表上限不扩大接口承诺。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)。

### `kb_control.evaluation_preparation.evaluation_preparation_request_canonical_bytes_check`

request_canonical_bytes非空时字节长度必须在 1 至 65536 之间；写入口可按具体内容类型施加更小容量，表上限不扩大接口承诺。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)。

### `kb_control.evaluation_preparation.evaluation_preparation_space_ref_dataset_ref_prepared_defi_fkey`

关联 kb_control.evaluation_definition 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)。

### `kb_control.evaluation_preparation.evaluation_preparation_space_ref_fkey`

关联 kb_control.space_registry 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)。

### `kb_control.evaluation_run.evaluation_run_authority_source_check`

authority_source只能使用当前受控闭集：application, workbench。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.evaluation_run_check`

最终评测结果字节、采用时间、采用主体和来源必须同时为空或非空；执行完成本身不构成结果采用。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.evaluation_run_claim_attempt_count_check`

claim_attempt_count必须大于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.evaluation_run_created_by_check`

created_by只允许 1 至 128 位字母、数字、下划线或短横线，保证主体引用可安全传递。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.evaluation_run_created_by_identity_source_check`

created_by_identity_source只能使用当前受控闭集：workbench。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.evaluation_run_execution_receipt_canonical_bytes_check`

execution_receipt_canonical_bytes非空时字节长度必须在 1 至 16384 之间；写入口可按具体内容类型施加更小容量，表上限不扩大接口承诺。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.evaluation_run_failure_code_check`

failure_code只允许小写字母起始、最长 128 位的字母数字下划线安全代码，不接纳自由异常文本。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.evaluation_run_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.evaluation_run_policy_canonical_bytes_check`

policy_canonical_bytes非空时字节长度必须在 1 至 65536 之间；写入口可按具体内容类型施加更小容量，表上限不扩大接口承诺。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.evaluation_run_resource_canonical_bytes_check`

resource_canonical_bytes非空时字节长度必须在 1 至 1024 之间；写入口可按具体内容类型施加更小容量，表上限不扩大接口承诺。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.evaluation_run_result_canonical_bytes_check`

result_canonical_bytes非空时字节长度必须在 1 至 1048576 之间；写入口可按具体内容类型施加更小容量，表上限不扩大接口承诺。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.evaluation_run_result_recorded_by_identity_source_check`

result_recorded_by_identity_source只能使用当前受控闭集：workbench。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.evaluation_run_run_ref_fkey`

关联 kb_control.outbox 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.evaluation_run_source_check`

评测运行仅接受已登记的装配来源和工作台账号。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.evaluation_run_space_ref_dataset_ref_definition_digest_fkey`

关联 kb_control.evaluation_definition 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run.evaluation_run_target_canonical_bytes_check`

target_canonical_bytes非空时字节长度必须在 1 至 16384 之间；写入口可按具体内容类型施加更小容量，表上限不扩大接口承诺。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.evaluation_run_axis_adopted_review_revision_check`

adopted_review_revision必须大于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.evaluation_run_axis_axis_code_check`

axis_code只能使用当前受控闭集：query_plan, retrieval_authorization_sufficiency, generation_with_gold_evidence, end_to_end。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.evaluation_run_axis_check`

单轴观察的来源版本、来源和材料数组不得包含 NULL 成员，保证后续核权及删除关联可完整遍历。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.evaluation_run_axis_content_digest_check`

content_digest的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.evaluation_run_axis_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.evaluation_run_axis_review_target_digest_check`

review_target_digest的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.evaluation_run_axis_source_refs_check`

source_refs至少包含一个成员，禁止没有任何来源依据的评测记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.evaluation_run_axis_source_version_refs_check`

source_version_refs至少包含一个成员，禁止没有任何来源依据的评测记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.evaluation_run_axis_space_ref_run_ref_fkey`

关联 kb_control.evaluation_run 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.import_cleanup_wait.import_cleanup_wait_operation_ref_fkey`

等待记录引用原操作，删除原操作时一并清除。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.import_cleanup_wait.import_cleanup_wait_pkey`

同一次导入只保留一份当前等待集合。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.knowledge_version.knowledge_version_accepted_attempt_same_space_fk`

将版本的 (space_ref, accepted_attempt_ref, knowledge_version_ref) 关联到 build_attempt(space_ref, attempt_ref, knowledge_version_ref)，使采用关系同时绑定空间、尝试和版本。约束默认延迟至事务结束核验，允许同一事务完成相互关联的记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.knowledge_version.knowledge_version_build_input_digest_check`

构建输入摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.knowledge_version.knowledge_version_built_access_revision_check`

构建时访问修订号必须大于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.knowledge_version.knowledge_version_check`

ready、active 或 inactive 知识版本必须绑定已采用尝试和集合；未形成完整检索身份的构建不能进入这些状态。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.knowledge_version.knowledge_version_knowledge_version_ref_check`

知识版本引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.knowledge_version.knowledge_version_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.knowledge_version.knowledge_version_space_ref_created_operation_ref_fkey`

关联 kb_control.operation 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.knowledge_version.knowledge_version_space_ref_fkey`

关联 kb_control.space_registry 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.knowledge_version.knowledge_version_state_check`

版本状态只能使用当前受控闭集：building, ready, failed, active, inactive, deleted。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.knowledge_version.knowledge_version_state_revision_check`

状态修订号必须大于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.operation_accepted_authority_check`

业务受理权限必须是 JSON 对象；受信宿主维护可为 NULL。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.operation_build_governance_check`

构建治理快照非空时必须属于 knowledge_version.build.v1 且为 JSON 对象，禁止其他命令携带构建身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.operation_build_request_bytes_check`

构建规范请求非空时必须为构建命令、容量 1 至 64 KiB 且 SHA-256 等于 request_digest，保证独立执行者可复算原请求。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.operation_caller_uid_check`

调用者 UID必须在 0 至 4294967294 之间；单位及来源见字段说明。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.operation_check`

仅四种全局备份与恢复命令必须无 space_ref，其余命令必须归属知识空间。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.operation_check1`

操作 succeeded、failed_retryable 或 failed_terminal 当且仅当有完成时间；accepted、running 和 result_unknown 不伪造终态。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.operation_check2`

操作确定终态必须有结果摘要，非确定终态不保存完成结果摘要。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.operation_check3`

只有两类失败终态携带 failure_code，其他状态不能与失败事实混用。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.operation_command_type_check`

限定操作账本可保存的命令类型；允许值由本约束的 SQL 定义，覆盖控制面命令与内部维护命令，未知类型拒绝写入。该约束不替代各命令入口的授权、幂等和参数校验。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.operation_failure_code_check`

失败原因码只允许小写字母起始、最长 128 位的字母数字下划线安全代码，不接纳自由异常文本。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.operation_import_diagnostics_check`

诊断仅允许导入失败操作保存，限制为最多16项且不超过64KiB；文件与原因绑定由推进导入受控函数核对。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.operation_import_manifest_digest_check`

导入受理命令必须保存 32 字节清单摘要；非导入命令此字段必须为空。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.operation_import_retry_previous_check`

前序失败操作绑定只允许导入命令填写，必须为 UUIDv7 且不同于本操作，防止自引用伪造重试资格。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.operation_import_retry_previous_fk`

关联 kb_control.operation 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.operation.operation_operation_ref_check`

操作引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.operation_operation_ref_request_digest_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.operation.operation_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.operation.operation_request_digest_check`

请求摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.operation_result_digest_check`

结果摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.operation.operation_space_fk`

关联 kb_control.space_registry 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。本约束可延迟到事务结束核验，允许同一事务建立相互依赖记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.operation.operation_space_ref_operation_ref_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.operation.operation_state_check`

操作状态只能使用当前受控闭集：accepted, running, succeeded, failed_retryable, failed_terminal, result_unknown。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.outbox.outbox_attempt_count_check`

尝试次数不得小于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.outbox_check`

外部任务规范原字节与其摘要必须同时为空或非空，避免半份发布身份。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.outbox_check1`

只有访问变化发布任务必须持有规范原字节与摘要，其他任务不使用这两个字段。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.outbox_check2`

规范载荷摘要必须等于 payload_canonical_bytes 原始规范字节的 SHA-256，防止内容与摘要换绑；不能从另一 JSON 表示重算替代原字节。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.outbox_check3`

下次重试时间只能出现在 failed 外部任务，pending、running、succeeded 或 result_unknown 不通过该字段获得重试资格。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.outbox_check4`

外部任务 succeeded 或 failed 当且仅当已有完成时间，结果未知继续保持独立状态。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.outbox_external_result_digest_check`

外部结果摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.outbox_operation_ref_fkey`

关联 kb_control.operation 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.outbox.outbox_outbox_ref_check`

外部任务引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.outbox_payload_digest_check`

规范载荷摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.outbox_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.outbox.outbox_space_ref_operation_ref_fkey`

关联 kb_control.operation 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。本约束可延迟到事务结束核验，允许同一事务建立相互依赖记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.outbox.outbox_space_ref_outbox_ref_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.outbox.outbox_state_check`

任务状态只能使用当前受控闭集：pending, running, succeeded, failed, result_unknown。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.outbox.outbox_task_type_check`

任务类型只能使用当前受控闭集：kb-access-change-publish-once, kb-backup-once, kb-backup-retention-once, kb-deletion-once, kb-postgres-backup-once, kb-postgres-restore-verify-once, kb-qdrant-control-once, kb-qdrant-restore-verify-once, kb-qdrant-snapshot-once, kb-recovery-verify-once, kb-release-evaluation-once, kb-restic-restore-once。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[23_control_outbox_claim.sql](../../src/knowledge_base/adapters/postgres/baseline/23_control_outbox_claim.sql)。

### `kb_control.processing_stage.processing_stage_check`

运行阶段的结束时间为空；其他阶段必须记录结束时间。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.processing_stage.processing_stage_kind_check`

阶段类别仅允许导入或构建。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.processing_stage.processing_stage_operation_ref_fkey`

引用原业务操作；删除操作时级联删除阶段记录。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.processing_stage.processing_stage_pkey`

唯一主身份约束：PRIMARY KEY (stage_ref)；同一身份不允许重复记录。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.processing_stage.processing_stage_state_check`

阶段结果限定为运行、成功、失败、未知或取消。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.publication_action.publication_action_action_check`

人工动作限定为确认、重新确认、重试和停止。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_action.publication_action_pkey`

唯一主身份约束：PRIMARY KEY (command_ref)；同一身份不允许重复记录。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_action.publication_action_publication_ref_fkey`

引用已存在的空间发布流程；所属空间由父发布确定。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_confirmation.publication_confirmation_pkey`

唯一主身份约束：PRIMARY KEY (publication_ref, revision)；同一身份不允许重复记录。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_confirmation.publication_confirmation_publication_ref_fkey`

引用已存在的空间发布流程；所属空间由父发布确定。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_confirmation.publication_confirmation_revision_check`

确认修订必须为正整数。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_confirmation_exception.publication_confirmation_exce_publication_ref_confirmation_fkey`

冻结条款必须属于存在的发布确认修订，删除确认时一并删除。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_confirmation_exception.publication_confirmation_exception_pkey`

确认修订内每个来源版本只能有一份冻结例外。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_confirmation_exception.publication_confirmation_exception_terms_check`

冻结条款必须为对象且单项不超过 16 KiB。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft.publication_draft_pkey`

唯一主身份约束：PRIMARY KEY (space_ref, identity_source, actor_ref, organization_ref)；同一身份不允许重复记录。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft.publication_draft_revision_check`

草稿修订必须为正整数。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft.publication_draft_selection_check`

草稿选择必须为 JSON 对象且不超过 256 KiB；使用例外条款按版本独立保存。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft.publication_draft_space_ref_fkey`

引用已登记的知识空间。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft_exception.publication_draft_exception_pkey`

同一操作者的空间草稿内每个来源版本只有一份例外。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft_exception.publication_draft_exception_space_ref_identity_source_acto_fkey`

例外必须属于同一身份的空间草稿，删除草稿时一并删除。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft_exception.publication_draft_exception_terms_check`

版本例外必须为对象且单项不超过 16 KiB。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_policy.publication_policy_pkey`

唯一主身份约束：PRIMARY KEY (space_ref, revision)；同一身份不允许重复记录。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_policy.publication_policy_revision_check`

策略修订必须为正整数。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_policy.publication_policy_space_ref_fkey`

引用已登记的知识空间。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.publication_step_attempt_check`

步骤尝试号必须为正整数。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.publication_step_check`

请求摘要必须等于规范请求字节的 SHA-256。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.publication_step_confirmation_revision_check`

步骤的确认范围修订必须为正整数。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.publication_step_kind_check`

子步骤只允许使用确认、构建和启用。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.publication_step_operation_ref_key`

一个子操作引用只能绑定一个发布步骤；受理前允许对应操作记录尚未创建。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.publication_step_ordinal_check`

步骤顺序必须为非负整数。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.publication_step_pkey`

唯一主身份约束：PRIMARY KEY (step_ref)；同一身份不允许重复记录。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.publication_step_publication_ref_fkey`

引用已存在的空间发布流程；所属空间由父发布确定。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.publication_step_publication_ref_ordinal_attempt_key`

同一发布内，步骤顺序号与尝试号的组合唯一。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.publication_step_request_canonical_bytes_check`

子操作规范请求必须非空且不超过 64 KiB。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.recovery_check.recovery_check_applied_space_inventory_digest_check`

已应用空间清单摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.recovery_check.recovery_check_backup_set_ref_fkey`

关联 kb_control.backup_set 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.recovery_check.recovery_check_check`

只有 verified 恢复检查允许且要求 required_data_complete 为真；verification_only 或 failed 明确为假。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.recovery_check.recovery_check_created_operation_ref_fkey`

关联 kb_control.operation 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.recovery_check.recovery_check_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.recovery_check.recovery_check_recovery_check_ref_check`

恢复检查引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.recovery_check.recovery_check_result_digest_check`

验证结果摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.recovery_check.recovery_check_state_check`

恢复验证状态只能使用当前受控闭集：verification_only, verified, failed。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_publication.space_publication_check`

已发布或已停止时必须记录结束时间，其他阶段的结束时间为空。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.space_publication_check1`

租约身份和截止必须同时为空或同时存在。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.space_publication_confirmation_revision_check`

流程的确认范围修订必须为正整数。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.space_publication_phase_check`

发布阶段限定为固定状态机闭集，拒绝未知阶段。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.space_publication_pkey`

唯一主身份约束：PRIMARY KEY (publication_ref)；同一身份不允许重复记录。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.space_publication_publication_ref_fkey`

发布记录引用已存在的业务操作；受理函数在同一事务绑定空间和操作身份。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.space_publication_revision_check`

流程修订必须为正整数。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.space_publication_snapshot_check`

固定发布快照必须为 JSON 对象。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.space_publication_space_ref_candidate_version_ref_fkey`

同空间引用完整性：FOREIGN KEY (space_ref, candidate_version_ref) REFERENCES kb_control.knowledge_version(space_ref, knowledge_version_ref)；禁止悬空或跨空间关联。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.space_publication_space_ref_fkey`

引用已登记的知识空间。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_registry.space_active_version_same_space_fk`

关联 kb_control.knowledge_version 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。本约束可延迟到事务结束核验，允许同一事务建立相互依赖记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.space_registry.space_created_operation_same_space_fk`

关联 kb_control.operation 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。本约束可延迟到事务结束核验，允许同一事务建立相互依赖记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.space_registry.space_predecessor_fk`

关联 kb_control.space_registry 的权威业务身份，防止所属对象缺失或复合范围错配。更新或删除后，保留的外键引用仍须匹配目标记录。

定义与读写实现：[50_foreign_keys.sql](../../src/knowledge_base/adapters/postgres/baseline/50_foreign_keys.sql)。

### `kb_control.space_registry.space_registry_access_revision_check`

访问修订号必须大于 0；非空值须满足此范围，避免负计数或无效修订。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.space_registry_audience_kind_check`

空间受众只能使用当前受控闭集：organization_private, platform_public。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.space_registry_check`

organization_private 空间必须有组织上下文，platform_public 空间必须没有组织上下文，保持受众映射明确。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.space_registry_check1`

待决访问修订、变化摘要和操作引用必须整组为空，或修订恰为当前加一且其他两项齐备。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.space_registry_check2`

空间状态为 closed 当且仅当有关闭时间，关闭中不能提前伪造已完成事实。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.space_registry_created_operation_ref_key`

本关系的业务唯一性约束；禁止同一受约束身份对应多个互相矛盾的记录。允许空值及字段组合按实际结构定义解释，自动索引继承本约束说明。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.space_registry.space_registry_pending_access_change_digest_check`

待发布记录摘要的非空二进制值必须恰为 32 字节，与 SHA-256 摘要长度一致；是否允许 NULL 由字段及业务条件共同限定。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.space_registry_pkey`

本关系的主键约束；确保一份业务身份只对应一行，并为从属记录提供稳定关联。主键字段及顺序由结构定义唯一维护。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.space_registry.space_registry_space_ref_check`

空间引用非空时必须符合 UUIDv7 版本及标准 variant 位，禁止混用随机 UUID 或不合规身份。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.space_registry_state_check`

空间状态只能使用当前受控闭集：active, closing, closed。写入未登记的值时，约束拒绝该记录。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.space_registry_usage_rule_check`

用途规则修订非负；非空规则必须为 JSON 对象且修订大于零。空规则表示尚未配置或已停止套用，停止套用后仍保留递增的规则修订。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_control.space_registry.space_registry_use_context_check`

通用智能体的资料使用范围约束，与受信组合根登记的 general_assistance 用途一致。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

## 触发器

### `kb_catalog.import_package.import_processing_stage_history`

导入状态变更同事务记录真实阶段与尝试；尝试被替换时保留原未知结果。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.access_change.access_change_queue_remote_copy`

所属关系写入触发器：访问变化插入后的触发器函数，在同一事务安排所需远端发布任务；任务必须绑定持久规范字节及摘要。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.build_attempt.build_processing_stage_history`

构建状态变更同事务写阶段历史；撤权原因决定计算结果，心跳单独更新。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.cas_publication.cas_publication_identity_immutable`

所属关系写入触发器：CAS 触发器函数，禁止发布成员被修改或删除；发布头只允许首次设置规定的结算和回收字段，已设置依据不得变更。

定义与读写实现：[31_control_cas_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/31_control_cas_publication.sql)。

### `kb_control.cas_publication_object.cas_publication_object_immutable`

所属关系写入触发器：CAS 触发器函数，禁止发布成员被修改或删除；发布头只允许首次设置规定的结算和回收字段，已设置依据不得变更。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.deletion_obligation.preserve_postgres_retirement_identity_v1`

所属关系写入触发器：删除义务触发器函数，禁止已记录的 PostgreSQL 退休文件及 WAL 身份被覆盖，保证后续物理删除验证使用原证据。

定义与读写实现：[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)。

### `kb_control.operation.operation_import_retry_identity_immutable`

所属关系写入触发器：操作表触发器函数，拒绝修改已经绑定的导入重试前序操作身份；重试资格必须在原受理事务内建立。

定义与读写实现：[40_constraints_indexes_triggers.sql](../../src/knowledge_base/adapters/postgres/baseline/40_constraints_indexes_triggers.sql)。

### `kb_control.operation.preserve_build_request_identity_v1`

所属关系写入触发器：操作表触发器函数，禁止构建规范请求或已绑定治理身份被后续更新改写；保留独立构建者可复算的原请求证据。

定义与读写实现：[27_control_access_and_deletion.sql](../../src/knowledge_base/adapters/postgres/baseline/27_control_access_and_deletion.sql)。

## 行访问策略

### `kb_catalog.canonical_document.space_isolation_v1`

kb_catalog_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_catalog.document_parse_result.space_isolation_v1`

kb_catalog_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_catalog.evidence_unit.space_isolation_v1`

kb_catalog_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_catalog.file_evidence_member.file_evidence_member_scope`

限定目录所有者或当前事务绑定空间的成员行。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.file_point_receipt.file_point_receipt_scope`

目录所有者或已绑定空间的构建控制事务才可访问。

定义与读写实现：[30_relations_and_views.sql](../../src/knowledge_base/adapters/postgres/baseline/30_relations_and_views.sql)。

### `kb_catalog.freshness_snapshot.space_isolation_v1`

kb_catalog_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_catalog.identifier_alias.space_isolation_v1`

kb_catalog_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_catalog.import_package.space_isolation_v1`

kb_catalog_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_catalog.malware_scan_result.space_isolation_v1`

kb_catalog_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_catalog.material.space_isolation_v1`

kb_catalog_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_catalog.material_acl_binding.space_isolation_v1`

kb_catalog_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_catalog.retrieval_manifest.space_isolation_v1`

kb_catalog_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_catalog.source.space_isolation_v1`

kb_catalog_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_catalog.source_object.space_isolation_v1`

kb_catalog_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_catalog.source_version.space_isolation_v1`

kb_catalog_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_control.access_change.space_isolation_v1`

kb_control_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)；[outbox.py](../../src/knowledge_base/adapters/postgres/outbox.py)。

### `kb_control.acl_policy.space_isolation_v1`

kb_control_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_control.build_attempt.space_isolation_v1`

kb_control_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_control.cas_object_lifecycle.control_owner_only`

固定 SECURITY DEFINER 函数以 kb_control_owner 身份读写本关系。该行级策略仅适用于此所有者，服务角色无法据此直接访问表。函数仍核验空间、调用者和业务条件。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_control.cas_publication.control_owner_only`

固定 SECURITY DEFINER 函数以 kb_control_owner 身份读写本关系。该行级策略仅适用于此所有者，服务角色无法据此直接访问表。函数仍核验空间、调用者和业务条件。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_control.cas_publication_object.control_owner_only`

固定 SECURITY DEFINER 函数以 kb_control_owner 身份读写本关系。该行级策略仅适用于此所有者，服务角色无法据此直接访问表。函数仍核验空间、调用者和业务条件。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_control.deletion_obligation.space_isolation_v1`

kb_control_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_control.evaluation_content.evaluation_content_owner`

固定 SECURITY DEFINER 函数以 kb_control_owner 身份读写本关系。该行级策略仅适用于此所有者，服务角色无法据此直接访问表。函数仍核验空间、调用者和业务条件。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_dataset.evaluation_dataset_owner`

固定 SECURITY DEFINER 函数以 kb_control_owner 身份读写本关系。该行级策略仅适用于此所有者，服务角色无法据此直接访问表。函数仍核验空间、调用者和业务条件。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition.evaluation_definition_owner`

固定 SECURITY DEFINER 函数以 kb_control_owner 身份读写本关系。该行级策略仅适用于此所有者，服务角色无法据此直接访问表。函数仍核验空间、调用者和业务条件。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_definition_object.evaluation_object_owner`

固定 SECURITY DEFINER 函数以 kb_control_owner 身份读写本关系。该行级策略仅适用于此所有者，服务角色无法据此直接访问表。函数仍核验空间、调用者和业务条件。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_human_review.evaluation_review_owner`

固定 SECURITY DEFINER 函数以 kb_control_owner 身份读写本关系。该行级策略仅适用于此所有者，服务角色无法据此直接访问表。函数仍核验空间、调用者和业务条件。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_preparation.evaluation_preparation_owner`

固定 SECURITY DEFINER 函数以 kb_control_owner 身份读写本关系。该行级策略仅适用于此所有者，服务角色无法据此直接访问表。函数仍核验空间、调用者和业务条件。

定义与读写实现：[74_evaluation_preparation.sql](../../src/knowledge_base/adapters/postgres/baseline/74_evaluation_preparation.sql)。

### `kb_control.evaluation_run.evaluation_run_owner`

固定 SECURITY DEFINER 函数以 kb_control_owner 身份读写本关系。该行级策略仅适用于此所有者，服务角色无法据此直接访问表。函数仍核验空间、调用者和业务条件。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.evaluation_run_axis.evaluation_axis_owner`

固定 SECURITY DEFINER 函数以 kb_control_owner 身份读写本关系。该行级策略仅适用于此所有者，服务角色无法据此直接访问表。函数仍核验空间、调用者和业务条件。

定义与读写实现：[73_evaluation_storage.sql](../../src/knowledge_base/adapters/postgres/baseline/73_evaluation_storage.sql)。

### `kb_control.import_cleanup_wait.import_cleanup_wait_owner`

只允许控制面所有者读写内容清理等待关系。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.knowledge_version.space_isolation_v1`

kb_control_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_control.operation.space_isolation_v1`

kb_control_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_control.outbox.space_isolation_v1`

kb_control_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。

### `kb_control.processing_stage.processing_stage_owner`

仅 kb_control_owner 可读写所属 processing_stage 记录；服务账户须经受控函数访问并重新核权。

定义与读写实现：[75_processing_history.sql](../../src/knowledge_base/adapters/postgres/baseline/75_processing_history.sql)。

### `kb_control.publication_action.publication_action_owner`

仅 kb_control_owner 可读写所属 publication_action 记录；服务账户须经受控函数访问并重新核权。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_confirmation.publication_confirmation_owner`

仅 kb_control_owner 可读写所属 publication_confirmation 记录；服务账户须经受控函数访问并重新核权。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_confirmation_exception.publication_confirmation_exception_owner`

仅 kb_control_owner 可读写 publication_confirmation_exception；服务账户经受控函数授权访问。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft.publication_draft_owner`

仅 kb_control_owner 可读写所属 publication_draft 记录；服务账户须经受控函数访问并重新核权。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_draft_exception.publication_draft_exception_owner`

仅 kb_control_owner 可读写 publication_draft_exception；服务账户经受控函数授权访问。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_policy.publication_policy_owner`

仅 kb_control_owner 可读写所属 publication_policy 记录；服务账户须经受控函数访问并重新核权。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.publication_step.publication_step_owner`

仅 kb_control_owner 可读写所属 publication_step 记录；服务账户须经受控函数访问并重新核权。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_publication.space_publication_owner`

仅 kb_control_owner 可读写所属 space_publication 记录；服务账户须经受控函数访问并重新核权。

定义与读写实现：[76_space_publication.sql](../../src/knowledge_base/adapters/postgres/baseline/76_space_publication.sql)。

### `kb_control.space_registry.space_isolation_v1`

kb_control_owner 在本策略内可读写该表全部行；其他具有相应表权限的身份，仅可读写 space_ref 与当前事务 kb_control.space_ref 中格式合法的 UUIDv7 匹配的行。表已启用 FORCE RLS，所有者的跨空间范围由策略显式允许；受控入口另行核验调用者权限。

定义与读写实现：[60_row_security.sql](../../src/knowledge_base/adapters/postgres/baseline/60_row_security.sql)。
