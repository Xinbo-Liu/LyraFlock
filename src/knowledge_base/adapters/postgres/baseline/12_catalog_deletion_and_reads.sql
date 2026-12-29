-- 知识目录的删除、受控读取与来源状态核验，按空间、版本和内容引用限定作用范围。

-- 目录预检与恢复写入共用当前来源、导入包和权利窗口；传入版本身份防止写入时换版。
CREATE FUNCTION kb_catalog.source_restore_reason_v1(
    p_space_ref uuid, p_source_ref uuid, p_source_version_ref uuid, p_observed_at timestamptz
) RETURNS text LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO '' AS $$
DECLARE reason text;
BEGIN
    SELECT CASE
        WHEN source.access_state<>'recycled' THEN 'source_restore_state_changed'
        WHEN (source.purge_after>p_observed_at) IS NOT TRUE THEN 'source_restore_window_expired'
        WHEN source.current_source_version_ref IS DISTINCT FROM p_source_version_ref
          OR version.source_version_ref IS NULL THEN 'source_restore_version_unavailable'
        WHEN package.state IS DISTINCT FROM 'accepted' THEN 'source_restore_package_unavailable'
        WHEN version.rights_basis_ref IS NULL THEN NULL
        WHEN version.rights_expires_at<=p_observed_at THEN 'source_restore_rights_expired'
        WHEN (version.rights_basis_record->>'valid_from')::timestamptz>p_observed_at
            THEN 'source_restore_rights_not_effective'
        WHEN ((version.rights_basis_record->>'valid_from')::timestamptz<=p_observed_at) IS NOT TRUE
            THEN 'source_restore_rights_unavailable'
        ELSE NULL END INTO reason
      FROM kb_catalog.source source
      LEFT JOIN kb_catalog.source_version version
        ON (version.space_ref,version.source_ref,version.source_version_ref)=
            (source.space_ref,source.source_ref,source.current_source_version_ref)
      LEFT JOIN kb_catalog.import_package package
        ON (package.space_ref,package.import_package_ref)=(version.space_ref,version.import_package_ref)
     WHERE (source.space_ref,source.source_ref)=(p_space_ref,p_source_ref);
    IF NOT FOUND THEN RETURN 'source_restore_state_changed'; END IF;
    RETURN reason;
END;
$$;
ALTER FUNCTION kb_catalog.source_restore_reason_v1(uuid,uuid,uuid,timestamptz) OWNER TO kb_catalog_owner;
REVOKE ALL ON FUNCTION kb_catalog.source_restore_reason_v1(uuid,uuid,uuid,timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.source_restore_reason_v1(uuid,uuid,uuid,timestamptz) TO kb_control_owner;

-- Name: process_catalog_deletion_v1(text, uuid, text, text, uuid, uuid, text, text); Type: FUNCTION; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE FUNCTION kb_catalog.process_catalog_deletion_v1(p_operation_code text, p_space_ref uuid, p_trigger_object_kind text, p_trigger_object_ref text, p_outbox_ref uuid, p_obligation_ref uuid, p_target_kind text, p_target_ref text) RETURNS TABLE(target_kind text, target_ref text, deleted_relation_oids oid[], deleted_relation_names text[], deletion_lsn pg_lsn, old_relation_paths text[], deletion_wal_file text)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $_$
DECLARE
    target_import_package_ref uuid;
    scope_kind text;
    scope_ref text;
    affected_rows bigint;
    removed_members bigint;
    removed_receipts bigint;
    relation_oid oid;
    relation_name text;
    target_package_refs uuid[] := ARRAY[]::uuid[];
    preserve_source_governance boolean := false;
BEGIN
    IF p_operation_code IN ('list_targets','list_metadata_targets') THEN
        IF p_space_ref IS NULL
           OR p_trigger_object_kind IS NULL
           OR p_trigger_object_ref IS NULL
           OR p_outbox_ref IS NOT NULL
           OR p_obligation_ref IS NOT NULL
           OR p_target_kind IS NOT NULL
           OR p_target_ref IS NOT NULL THEN
            RAISE EXCEPTION USING MESSAGE = 'catalog_deletion_list_fields_invalid';
        END IF;
    IF p_trigger_object_kind IS NULL OR p_trigger_object_ref IS NULL THEN
        RAISE EXCEPTION USING MESSAGE = 'deletion_target_scope_identity_invalid';
    END IF;
    IF p_trigger_object_kind IN (
           'evaluation_run', 'answer', 'backup_set', 'operation', 'recovery_check'
       ) THEN
        RETURN;
    ELSIF p_trigger_object_kind NOT IN (
        'space', 'source_version', 'source_lineage', 'knowledge_version', 'build_attempt'
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'deletion_target_scope_unregistered';
    END IF;
    IF p_space_ref IS NULL THEN
        RAISE EXCEPTION USING MESSAGE = 'deletion_target_scope_identity_invalid';
    END IF;
    IF p_trigger_object_kind = 'space' AND p_trigger_object_ref::uuid <> p_space_ref THEN
        RAISE EXCEPTION USING MESSAGE = 'deletion_target_space_scope_mismatch';
    ELSIF p_trigger_object_kind = 'source_version' THEN
        SELECT version.import_package_ref INTO target_import_package_ref
          FROM kb_catalog.source_version AS version
         WHERE version.space_ref = p_space_ref
           AND version.source_version_ref = p_trigger_object_ref::uuid;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'deletion_target_source_version_missing';
        END IF;
        -- 全部当前有效和未来合法版本均受保护；已到期版本仍须精确回收内容。
        IF EXISTS (
            SELECT 1 FROM kb_catalog.resolve_source_currentness_v1(p_space_ref, pg_catalog.clock_timestamp()) AS resolved
              JOIN kb_catalog.source AS source_row
                ON source_row.space_ref = p_space_ref AND source_row.source_ref = resolved.source_ref
              JOIN kb_catalog.source_version AS version
                ON version.space_ref = p_space_ref AND version.source_version_ref = resolved.source_version_ref
             WHERE resolved.source_version_ref = p_trigger_object_ref::uuid
               AND resolved.currentness IN ('current', 'future_effective')
               AND source_row.access_state = 'readable'
               AND version.rights_basis_ref IS NOT NULL
               AND (version.rights_expires_at IS NULL OR version.rights_expires_at > pg_catalog.clock_timestamp())
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'deletion_target_current_source_version_forbidden';
        END IF;
        -- 同包其它版本不删除；最后只在包已无版本引用时删除不可变清单。
    ELSIF p_trigger_object_kind = 'source_lineage' THEN
        PERFORM 1 FROM kb_catalog.source AS source_row
         WHERE source_row.space_ref = p_space_ref
           AND source_row.source_ref = p_trigger_object_ref::uuid;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'deletion_target_source_lineage_missing';
        END IF;
        -- 同包其他来源保持原引用；只删除本 source scope，清单最后按剩余版本引用回收。
    END IF;

    -- 按实际物理位置识别共享：CAS 属于空间，规范证据副本属于版本与尝试。
    -- 同摘要的另一空间或尝试不是同一物理文件。
    IF p_operation_code='list_targets' AND p_trigger_object_kind IN (
           'space', 'source_version', 'source_lineage', 'knowledge_version', 'build_attempt'
       ) AND EXISTS (
        WITH physical_reference AS (
            SELECT 'source_cas'::text AS target_kind,
                   object_row.content_object_ref AS target_ref,
                   object_row.space_ref::text AS physical_scope,
                   object_row.space_ref = p_space_ref AND (
                       p_trigger_object_kind = 'space'
                       OR (p_trigger_object_kind = 'source_version'
                           AND object_row.source_version_ref = p_trigger_object_ref::uuid)
                       OR (p_trigger_object_kind = 'source_lineage'
                           AND source_version.source_ref = p_trigger_object_ref::uuid)
                   ) AS selected
              FROM kb_catalog.source_object AS object_row
              JOIN kb_catalog.source_version AS source_version
                ON (source_version.space_ref, source_version.source_version_ref)
                 = (object_row.space_ref, object_row.source_version_ref)
            UNION ALL
            SELECT 'canonical_content', document.content_object_ref, document.space_ref::text,
                   document.space_ref = p_space_ref AND (
                       p_trigger_object_kind = 'space'
                       OR (p_trigger_object_kind = 'source_version'
                           AND document.source_version_ref = p_trigger_object_ref::uuid)
                       OR (p_trigger_object_kind = 'source_lineage'
                           AND source_version.source_ref = p_trigger_object_ref::uuid)
                   )
              FROM kb_catalog.canonical_document AS document
              JOIN kb_catalog.source_version AS source_version
                ON (source_version.space_ref, source_version.source_version_ref)
                 = (document.space_ref, document.source_version_ref)
            UNION ALL
            SELECT 'evidence_content', evidence.content_object_ref,
                   evidence.space_ref::text||'/'||evidence.knowledge_version_ref::text||'/'||evidence.attempt_ref::text,
                   evidence.space_ref = p_space_ref AND (
                       p_trigger_object_kind = 'space'
                       OR (p_trigger_object_kind = 'source_version'
                           AND source_version.source_version_ref = p_trigger_object_ref::uuid)
                       OR (p_trigger_object_kind = 'source_lineage'
                           AND source_version.source_ref = p_trigger_object_ref::uuid)
                       OR (p_trigger_object_kind = 'knowledge_version'
                           AND evidence.knowledge_version_ref = p_trigger_object_ref::uuid)
                       OR (p_trigger_object_kind = 'build_attempt'
                           AND evidence.attempt_ref = p_trigger_object_ref::uuid)
                   )
              FROM kb_catalog.published_file_evidence_v1 AS evidence
              JOIN kb_catalog.material AS material
                ON (material.space_ref, material.material_ref)
                 = (evidence.space_ref, evidence.material_ref)
              JOIN kb_catalog.source_version AS source_version
                ON (source_version.space_ref, source_version.source_version_ref)
                 = (material.space_ref, material.source_version_ref)
        )
        SELECT 1
          FROM physical_reference
         GROUP BY physical_reference.physical_scope, physical_reference.target_kind, physical_reference.target_ref
        HAVING pg_catalog.bool_or(physical_reference.selected)
           AND pg_catalog.bool_or(NOT physical_reference.selected)
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'deletion_target_physical_object_shared';
    END IF;

    RETURN QUERY
    SELECT distinct_target.target_kind, distinct_target.target_ref,
           NULL::oid[], NULL::text[], NULL::pg_lsn, NULL::text[], NULL::text
      FROM (
        SELECT DISTINCT targets.target_kind, targets.target_ref
          FROM (
        SELECT 'source_cas'::text, object_row.content_object_ref
          FROM kb_catalog.source_object AS object_row
          JOIN kb_catalog.source_version AS source_version
            ON (source_version.space_ref, source_version.source_version_ref)
             = (object_row.space_ref, object_row.source_version_ref)
         WHERE object_row.space_ref = p_space_ref
           AND (
               p_trigger_object_kind = 'space'
               OR (p_trigger_object_kind = 'source_version'
                   AND object_row.source_version_ref = p_trigger_object_ref::uuid)
               OR (p_trigger_object_kind = 'source_lineage'
                   AND source_version.source_ref = p_trigger_object_ref::uuid)
           )
        UNION ALL
        SELECT 'canonical_content'::text, document.content_object_ref
          FROM kb_catalog.canonical_document AS document
          JOIN kb_catalog.source_version AS source_version
            ON (source_version.space_ref, source_version.source_version_ref)
             = (document.space_ref, document.source_version_ref)
         WHERE document.space_ref = p_space_ref
           AND (
               p_trigger_object_kind = 'space'
               OR (p_trigger_object_kind = 'source_version'
                   AND document.source_version_ref = p_trigger_object_ref::uuid)
               OR (p_trigger_object_kind = 'source_lineage'
                   AND source_version.source_ref = p_trigger_object_ref::uuid)
           )
        UNION ALL
        SELECT 'evidence_content'::text, evidence.content_object_ref
          FROM kb_catalog.published_file_evidence_v1 AS evidence
          JOIN kb_catalog.material AS material
            ON (material.space_ref, material.material_ref)
             = (evidence.space_ref, evidence.material_ref)
          JOIN kb_catalog.source_version AS source_version
            ON (source_version.space_ref, source_version.source_version_ref)
             = (material.space_ref, material.source_version_ref)
         WHERE evidence.space_ref = p_space_ref
           AND (
               p_trigger_object_kind = 'space'
               OR (p_trigger_object_kind = 'source_version'
                   AND source_version.source_version_ref = p_trigger_object_ref::uuid)
               OR (p_trigger_object_kind = 'knowledge_version'
                   AND evidence.knowledge_version_ref = p_trigger_object_ref::uuid)
               OR (p_trigger_object_kind = 'build_attempt'
                   AND evidence.attempt_ref = p_trigger_object_ref::uuid)
               OR (p_trigger_object_kind = 'source_lineage'
                   AND source_version.source_ref = p_trigger_object_ref::uuid)
           )
        UNION ALL
        SELECT 'identifier_alias'::text, alias.alias_ref::text
          FROM kb_catalog.identifier_alias AS alias
          JOIN kb_catalog.source_version AS source_version
            ON (source_version.space_ref, source_version.source_version_ref)
             = (alias.space_ref, alias.source_version_ref)
         WHERE alias.space_ref = p_space_ref
           AND (
               p_trigger_object_kind = 'space'
               OR (p_trigger_object_kind = 'source_version'
                   AND alias.source_version_ref = p_trigger_object_ref::uuid)
               OR (p_trigger_object_kind = 'source_lineage'
                   AND source_version.source_ref = p_trigger_object_ref::uuid)
           )
        UNION ALL
        SELECT 'qdrant_collection'::text, manifest.collection_ref
          FROM kb_catalog.retrieval_manifest AS manifest
         WHERE manifest.space_ref = p_space_ref
           AND (
               p_trigger_object_kind = 'space'
               OR (p_trigger_object_kind = 'knowledge_version'
                AND manifest.knowledge_version_ref = p_trigger_object_ref::uuid)
                OR (p_trigger_object_kind = 'build_attempt'
                    AND manifest.attempt_ref = p_trigger_object_ref::uuid)
                OR (p_trigger_object_kind = 'source_version' AND EXISTS (
                    SELECT 1
                      FROM kb_catalog.published_file_evidence_v1 AS evidence
                      JOIN kb_catalog.material AS material
                        ON (material.space_ref, material.material_ref)
                         = (evidence.space_ref, evidence.material_ref)
                     WHERE evidence.space_ref = manifest.space_ref
                       AND evidence.knowledge_version_ref = manifest.knowledge_version_ref
                       AND material.source_version_ref = p_trigger_object_ref::uuid
                ))
                OR (p_trigger_object_kind = 'source_lineage' AND EXISTS (
                   SELECT 1
                     FROM kb_catalog.published_file_evidence_v1 AS evidence
                     JOIN kb_catalog.material AS material
                       ON (material.space_ref, material.material_ref)
                        = (evidence.space_ref, evidence.material_ref)
                     JOIN kb_catalog.source_version AS source_version
                       ON (source_version.space_ref, source_version.source_version_ref)
                        = (material.space_ref, material.source_version_ref)
                    WHERE evidence.space_ref = manifest.space_ref
                      AND evidence.knowledge_version_ref = manifest.knowledge_version_ref
                      AND source_version.source_ref = p_trigger_object_ref::uuid
                ))
           )
        UNION ALL
        SELECT postgres_target.target_kind,
               postgres_target.target_kind || '|' || p_trigger_object_kind || '|'
                   || p_trigger_object_ref
          FROM (VALUES ('postgres_relation'::text), ('postgres_wal'::text))
               AS postgres_target(target_kind)
         WHERE (
             p_trigger_object_kind = 'space'
             AND p_trigger_object_ref::uuid = p_space_ref
             AND EXISTS (
                 SELECT 1 FROM kb_catalog.import_package AS package
                  WHERE package.space_ref = p_space_ref
                 UNION ALL
                 SELECT 1 FROM kb_catalog.source AS source_row
                  WHERE source_row.space_ref = p_space_ref
                 UNION ALL
                 SELECT 1 FROM kb_catalog.file_evidence_member AS evidence
                  WHERE evidence.space_ref = p_space_ref
             )
         ) OR (
             p_trigger_object_kind = 'source_version'
             AND EXISTS (
                 SELECT 1 FROM kb_catalog.source_version AS source_version
                  WHERE source_version.space_ref = p_space_ref
                    AND source_version.source_version_ref = p_trigger_object_ref::uuid
             )
         ) OR (
             p_trigger_object_kind = 'source_lineage'
             AND EXISTS (
                 SELECT 1 FROM kb_catalog.source AS source_row
                  WHERE source_row.space_ref = p_space_ref
                    AND source_row.source_ref = p_trigger_object_ref::uuid
             )
         ) OR (
             p_trigger_object_kind = 'knowledge_version'
             AND EXISTS (
                 SELECT 1 FROM kb_catalog.file_evidence_member AS evidence
                  WHERE evidence.space_ref = p_space_ref
                    AND evidence.knowledge_version_ref = p_trigger_object_ref::uuid
             )
         ) OR (
             p_trigger_object_kind = 'build_attempt'
             AND EXISTS (
                 SELECT 1 FROM kb_catalog.file_evidence_member AS evidence
                  WHERE evidence.space_ref = p_space_ref
                    AND evidence.attempt_ref = p_trigger_object_ref::uuid
             )
         )
          ) AS targets(target_kind, target_ref)
         WHERE targets.target_ref IS NOT NULL
           AND (p_operation_code<>'list_metadata_targets' OR targets.target_kind NOT IN
                ('source_cas','canonical_content','evidence_content'))
      ) AS distinct_target
     ORDER BY pg_catalog.convert_to(distinct_target.target_kind, 'UTF8'),
              pg_catalog.convert_to(distinct_target.target_ref, 'UTF8');
        RETURN;
    ELSIF p_operation_code = 'apply_verified_target' THEN
        IF p_space_ref IS NULL
           OR p_trigger_object_kind IS NOT NULL
           OR p_trigger_object_ref IS NOT NULL
           OR p_outbox_ref IS NULL
           OR p_obligation_ref IS NULL
           OR p_target_kind IS NULL
           OR p_target_ref IS NULL THEN
            RAISE EXCEPTION USING MESSAGE = 'catalog_deletion_apply_fields_invalid';
        END IF;
    IF p_target_kind IS DISTINCT FROM 'postgres_relation'
       OR p_target_ref IS NULL
       OR p_target_ref !~ '^postgres_relation\|[a-z_]+\|[^|]+$'
       OR p_space_ref IS NULL
       OR p_outbox_ref IS NULL
       OR p_obligation_ref IS NULL THEN
        RAISE EXCEPTION USING MESSAGE = 'postgres_deletion_target_identity_invalid';
    END IF;
    scope_kind := pg_catalog.split_part(p_target_ref, '|', 2);
    scope_ref := pg_catalog.split_part(p_target_ref, '|', 3);
    IF scope_kind NOT IN (
           'space', 'source_version', 'source_lineage', 'knowledge_version', 'build_attempt'
       )
       OR scope_ref !~
          '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'
       OR p_target_ref <> 'postgres_relation|' || scope_kind || '|' || scope_ref THEN
        RAISE EXCEPTION USING MESSAGE = 'postgres_deletion_trigger_scope_invalid';
    END IF;
    IF scope_kind = 'space' AND scope_ref::uuid <> p_space_ref THEN
        RAISE EXCEPTION USING MESSAGE = 'postgres_deletion_space_scope_mismatch';
    ELSIF scope_kind = 'source_version' THEN
        PERFORM 1
          FROM kb_catalog.source_version AS target_version
         WHERE target_version.space_ref = p_space_ref
           AND target_version.source_version_ref = scope_ref::uuid
         FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'postgres_deletion_source_version_missing';
        END IF;
        SELECT ARRAY[target_version.import_package_ref]
          INTO target_package_refs
          FROM kb_catalog.source_version AS target_version
         WHERE target_version.space_ref = p_space_ref
           AND target_version.source_version_ref = scope_ref::uuid;
        -- 全部当前有效和未来合法版本均受保护；已到期版本仍须精确回收内容。
        IF EXISTS (
            SELECT 1 FROM kb_catalog.resolve_source_currentness_v1(p_space_ref, pg_catalog.clock_timestamp()) AS resolved
              JOIN kb_catalog.source AS source_row
                ON source_row.space_ref = p_space_ref AND source_row.source_ref = resolved.source_ref
              JOIN kb_catalog.source_version AS version
                ON version.space_ref = p_space_ref AND version.source_version_ref = resolved.source_version_ref
             WHERE resolved.source_version_ref = scope_ref::uuid
               AND resolved.currentness IN ('current', 'future_effective')
               AND source_row.access_state = 'readable'
               AND version.rights_basis_ref IS NOT NULL
               AND (version.rights_expires_at IS NULL OR version.rights_expires_at > pg_catalog.clock_timestamp())
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'postgres_deletion_current_source_version_forbidden';
        END IF;
        -- 只保留同源链头或仍存已接受边需要的治理身份；实际内容删除不因此跳过。
        SELECT EXISTS (
            SELECT 1 FROM kb_catalog.resolve_source_currentness_v1(p_space_ref, pg_catalog.clock_timestamp()) AS resolved
             WHERE resolved.current_source_version_ref = scope_ref::uuid
                OR resolved.lineage_record ->> 'previous_source_version_ref' = scope_ref
        ) INTO preserve_source_governance;
        -- 同包其它版本不删除；最后只在包已无版本引用时删除不可变清单。
    ELSIF scope_kind = 'source_lineage' THEN
        PERFORM 1
          FROM kb_catalog.source AS target_source
         WHERE target_source.space_ref = p_space_ref
           AND target_source.source_ref = scope_ref::uuid
         FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'postgres_deletion_source_lineage_missing';
        END IF;
        SELECT pg_catalog.array_agg(
                   DISTINCT target_version.import_package_ref
                   ORDER BY target_version.import_package_ref
               )
          INTO target_package_refs
          FROM kb_catalog.source_version AS target_version
         WHERE target_version.space_ref = p_space_ref
           AND target_version.source_ref = scope_ref::uuid;
        PERFORM 1
          FROM kb_catalog.source_version AS target_version
         WHERE target_version.space_ref = p_space_ref
           AND target_version.source_ref = scope_ref::uuid
         FOR UPDATE;
        -- 同包其他来源保持原引用；只删除本 source scope，清单最后按剩余版本引用回收。
    END IF;

    -- producer 发现到实际执行之间仍可能出现跨空间物理引用；再次经同一静态
    -- 注册表确认目标存在且保持独占，禁止用过时 obligation 绕过共享检查。
    PERFORM 1
      FROM kb_catalog.process_catalog_deletion_v1(
               CASE WHEN scope_kind='build_attempt' THEN 'list_targets' ELSE 'list_metadata_targets' END,
               p_space_ref, scope_kind, scope_ref,
               NULL::uuid, NULL::uuid, NULL::text, NULL::text
           )
           AS discovered_target(target_kind, target_ref)
     WHERE discovered_target.target_kind = 'postgres_relation'
       AND discovered_target.target_ref = p_target_ref;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING MESSAGE = 'postgres_deletion_target_no_longer_present';
    END IF;

    deleted_relation_oids := ARRAY[]::oid[];
    deleted_relation_names := ARRAY[]::text[];
    old_relation_paths := ARRAY[]::text[];

    DELETE FROM kb_catalog.identifier_alias AS alias
     WHERE alias.space_ref = p_space_ref
       AND (
           scope_kind = 'space'
           OR (scope_kind = 'source_version' AND alias.source_version_ref = scope_ref::uuid)
           OR (scope_kind = 'source_lineage' AND EXISTS (
               SELECT 1
                 FROM kb_catalog.source_version AS source_version
                WHERE source_version.space_ref = alias.space_ref
                  AND source_version.source_version_ref = alias.source_version_ref
                  AND source_version.source_ref = scope_ref::uuid
           ))
       );
    GET DIAGNOSTICS affected_rows = ROW_COUNT;
    IF affected_rows > 0 THEN
        relation_name := 'kb_catalog.identifier_alias';
        relation_oid := pg_catalog.to_regclass(relation_name)::oid;
        deleted_relation_oids := pg_catalog.array_append(deleted_relation_oids, relation_oid);
        deleted_relation_names := pg_catalog.array_append(deleted_relation_names, relation_name);
        old_relation_paths := pg_catalog.array_append(
            old_relation_paths, pg_catalog.pg_relation_filepath(relation_oid)
        );
    END IF;

    -- 同一快照内删成员并收回最后一个成员使用的包。撤回原发布时保留其它已采用成员。
    WITH removed AS (
        DELETE FROM kb_catalog.file_evidence_member m USING kb_catalog.source_version sv
         WHERE (m.space_ref,m.source_version_ref)=(sv.space_ref,sv.source_version_ref) AND m.space_ref=p_space_ref
           AND (scope_kind='space' OR (scope_kind='source_version' AND sv.source_version_ref=scope_ref::uuid)
            OR (scope_kind='source_lineage' AND sv.source_ref=scope_ref::uuid)
            OR (scope_kind='knowledge_version' AND m.knowledge_version_ref=scope_ref::uuid)
            OR (scope_kind='build_attempt' AND m.attempt_ref=scope_ref::uuid))
        RETURNING m.space_ref,m.attempt_ref,m.origin_attempt_ref,m.source_version_ref
    ), orphan AS (
        SELECT DISTINCT r.space_ref,r.origin_attempt_ref,r.source_version_ref FROM removed r
         WHERE NOT EXISTS (SELECT 1 FROM kb_catalog.file_evidence_member survivor
               WHERE (survivor.space_ref,survivor.origin_attempt_ref,survivor.source_version_ref)=
                     (r.space_ref,r.origin_attempt_ref,r.source_version_ref)
                 AND NOT EXISTS (SELECT 1 FROM removed gone
                       WHERE (gone.space_ref,gone.attempt_ref,gone.source_version_ref)=
                             (survivor.space_ref,survivor.attempt_ref,survivor.source_version_ref)))
    ), deleted AS (
        DELETE FROM kb_catalog.evidence_unit e USING orphan, kb_catalog.material mat
         WHERE (mat.space_ref,mat.source_version_ref)=(orphan.space_ref,orphan.source_version_ref)
           AND (e.space_ref,e.attempt_ref,e.material_ref)=(orphan.space_ref,orphan.origin_attempt_ref,mat.material_ref)
        RETURNING 1
    ) SELECT (SELECT count(*) FROM removed),(SELECT count(*) FROM deleted),
             (SELECT count(*) FROM kb_catalog.file_point_receipt r JOIN removed m
                 ON (r.space_ref,r.attempt_ref,r.source_version_ref)=(m.space_ref,m.attempt_ref,m.source_version_ref))
        INTO removed_members,affected_rows,removed_receipts;
    IF removed_receipts>0 THEN
        relation_name := 'kb_catalog.file_point_receipt';
        relation_oid := pg_catalog.to_regclass(relation_name)::oid;
        deleted_relation_oids := pg_catalog.array_append(deleted_relation_oids,relation_oid);
        deleted_relation_names := pg_catalog.array_append(deleted_relation_names,relation_name);
        old_relation_paths := pg_catalog.array_append(old_relation_paths,pg_catalog.pg_relation_filepath(relation_oid));
    END IF;
    IF removed_members>0 THEN
        relation_name := 'kb_catalog.file_evidence_member';
        relation_oid := pg_catalog.to_regclass(relation_name)::oid;
        deleted_relation_oids := pg_catalog.array_append(deleted_relation_oids,relation_oid);
        deleted_relation_names := pg_catalog.array_append(deleted_relation_names,relation_name);
        old_relation_paths := pg_catalog.array_append(old_relation_paths,pg_catalog.pg_relation_filepath(relation_oid));
    END IF;
    IF affected_rows > 0 THEN
        relation_name := 'kb_catalog.evidence_unit';
        relation_oid := pg_catalog.to_regclass(relation_name)::oid;
        deleted_relation_oids := pg_catalog.array_append(deleted_relation_oids, relation_oid);
        deleted_relation_names := pg_catalog.array_append(deleted_relation_names, relation_name);
        old_relation_paths := pg_catalog.array_append(
            old_relation_paths, pg_catalog.pg_relation_filepath(relation_oid)
        );
    END IF;

    IF scope_kind IN ('space', 'source_version', 'source_lineage') THEN
        DELETE FROM kb_catalog.material_acl_binding AS binding
         USING kb_catalog.material AS material, kb_catalog.source_version AS source_version
         WHERE binding.space_ref = p_space_ref
           AND material.space_ref = binding.space_ref
           AND material.material_ref = binding.material_ref
           AND source_version.space_ref = material.space_ref
           AND source_version.source_version_ref = material.source_version_ref
           AND (
               scope_kind = 'space'
               OR (scope_kind = 'source_version' AND source_version.source_version_ref = scope_ref::uuid)
               OR (scope_kind = 'source_lineage' AND source_version.source_ref = scope_ref::uuid)
           );
        GET DIAGNOSTICS affected_rows = ROW_COUNT;
        IF affected_rows > 0 THEN
            relation_name := 'kb_catalog.material_acl_binding';
            relation_oid := pg_catalog.to_regclass(relation_name)::oid;
            deleted_relation_oids := pg_catalog.array_append(deleted_relation_oids, relation_oid);
            deleted_relation_names := pg_catalog.array_append(deleted_relation_names, relation_name);
            old_relation_paths := pg_catalog.array_append(
                old_relation_paths, pg_catalog.pg_relation_filepath(relation_oid)
            );
        END IF;

        DELETE FROM kb_catalog.material AS material
         USING kb_catalog.source_version AS source_version
         WHERE material.space_ref = p_space_ref
           AND source_version.space_ref = material.space_ref
           AND source_version.source_version_ref = material.source_version_ref
           AND (
               scope_kind = 'space'
               OR (scope_kind = 'source_version' AND source_version.source_version_ref = scope_ref::uuid)
               OR (scope_kind = 'source_lineage' AND source_version.source_ref = scope_ref::uuid)
           );
        GET DIAGNOSTICS affected_rows = ROW_COUNT;
        IF affected_rows > 0 THEN
            relation_name := 'kb_catalog.material';
            relation_oid := pg_catalog.to_regclass(relation_name)::oid;
            deleted_relation_oids := pg_catalog.array_append(deleted_relation_oids, relation_oid);
            deleted_relation_names := pg_catalog.array_append(deleted_relation_names, relation_name);
            old_relation_paths := pg_catalog.array_append(
                old_relation_paths, pg_catalog.pg_relation_filepath(relation_oid)
            );
        END IF;

        DELETE FROM kb_catalog.canonical_document AS document
         USING kb_catalog.source_version AS source_version
         WHERE document.space_ref = p_space_ref
           AND source_version.space_ref = document.space_ref
           AND source_version.source_version_ref = document.source_version_ref
           AND (
               scope_kind = 'space'
               OR (scope_kind = 'source_version' AND source_version.source_version_ref = scope_ref::uuid)
               OR (scope_kind = 'source_lineage' AND source_version.source_ref = scope_ref::uuid)
           );
        GET DIAGNOSTICS affected_rows = ROW_COUNT;
        IF affected_rows > 0 THEN
            relation_name := 'kb_catalog.canonical_document';
            relation_oid := pg_catalog.to_regclass(relation_name)::oid;
            deleted_relation_oids := pg_catalog.array_append(deleted_relation_oids, relation_oid);
            deleted_relation_names := pg_catalog.array_append(deleted_relation_names, relation_name);
            old_relation_paths := pg_catalog.array_append(
                old_relation_paths, pg_catalog.pg_relation_filepath(relation_oid)
            );
        END IF;

        DELETE FROM kb_catalog.malware_scan_result AS result
         USING kb_catalog.source_object AS object_row,
               kb_catalog.source_version AS source_version
         WHERE result.space_ref = p_space_ref
           AND object_row.space_ref = result.space_ref
           AND object_row.source_object_ref = result.source_object_ref
           AND source_version.space_ref = object_row.space_ref
           AND source_version.source_version_ref = object_row.source_version_ref
           AND (
               scope_kind = 'space'
               OR (scope_kind = 'source_version'
                   AND source_version.source_version_ref = scope_ref::uuid)
               OR (scope_kind = 'source_lineage'
                   AND source_version.source_ref = scope_ref::uuid)
           );
        GET DIAGNOSTICS affected_rows = ROW_COUNT;
        IF affected_rows > 0 THEN
            relation_name := 'kb_catalog.malware_scan_result';
            relation_oid := pg_catalog.to_regclass(relation_name)::oid;
            deleted_relation_oids := pg_catalog.array_append(deleted_relation_oids, relation_oid);
            deleted_relation_names := pg_catalog.array_append(deleted_relation_names, relation_name);
            old_relation_paths := pg_catalog.array_append(
                old_relation_paths, pg_catalog.pg_relation_filepath(relation_oid)
            );
        END IF;

        DELETE FROM kb_catalog.document_parse_result AS result
         USING kb_catalog.source_object AS object_row,
               kb_catalog.source_version AS source_version
         WHERE result.space_ref = p_space_ref
           AND object_row.space_ref = result.space_ref
           AND object_row.source_object_ref = result.source_object_ref
           AND source_version.space_ref = object_row.space_ref
           AND source_version.source_version_ref = object_row.source_version_ref
           AND (
               scope_kind = 'space'
               OR (scope_kind = 'source_version'
                   AND source_version.source_version_ref = scope_ref::uuid)
               OR (scope_kind = 'source_lineage'
                   AND source_version.source_ref = scope_ref::uuid)
           );
        GET DIAGNOSTICS affected_rows = ROW_COUNT;
        IF affected_rows > 0 THEN
            relation_name := 'kb_catalog.document_parse_result';
            relation_oid := pg_catalog.to_regclass(relation_name)::oid;
            deleted_relation_oids := pg_catalog.array_append(deleted_relation_oids, relation_oid);
            deleted_relation_names := pg_catalog.array_append(deleted_relation_names, relation_name);
            old_relation_paths := pg_catalog.array_append(
                old_relation_paths, pg_catalog.pg_relation_filepath(relation_oid)
            );
        END IF;

        DELETE FROM kb_catalog.source_object AS object_row
         USING kb_catalog.source_version AS source_version
         WHERE object_row.space_ref = p_space_ref
           AND source_version.space_ref = object_row.space_ref
           AND source_version.source_version_ref = object_row.source_version_ref
           AND (
               scope_kind = 'space'
               OR (scope_kind = 'source_version'
                   AND source_version.source_version_ref = scope_ref::uuid)
               OR (scope_kind = 'source_lineage'
                   AND source_version.source_ref = scope_ref::uuid)
           );
        GET DIAGNOSTICS affected_rows = ROW_COUNT;
        IF affected_rows > 0 THEN
            relation_name := 'kb_catalog.source_object';
            relation_oid := pg_catalog.to_regclass(relation_name)::oid;
            deleted_relation_oids := pg_catalog.array_append(deleted_relation_oids, relation_oid);
            deleted_relation_names := pg_catalog.array_append(deleted_relation_names, relation_name);
            old_relation_paths := pg_catalog.array_append(
                old_relation_paths, pg_catalog.pg_relation_filepath(relation_oid)
            );
        END IF;

        IF scope_kind IN ('space', 'source_lineage') THEN
            DELETE FROM kb_catalog.source AS source_row
             WHERE source_row.space_ref = p_space_ref
               AND (
                   scope_kind = 'space'
                   OR source_row.source_ref = scope_ref::uuid
               );
            GET DIAGNOSTICS affected_rows = ROW_COUNT;
            IF affected_rows > 0 THEN
                relation_name := 'kb_catalog.source';
                relation_oid := pg_catalog.to_regclass(relation_name)::oid;
                deleted_relation_oids := pg_catalog.array_append(deleted_relation_oids, relation_oid);
                deleted_relation_names := pg_catalog.array_append(deleted_relation_names, relation_name);
                old_relation_paths := pg_catalog.array_append(
                    old_relation_paths, pg_catalog.pg_relation_filepath(relation_oid)
                );
            END IF;
        END IF;

        DELETE FROM kb_catalog.source_version AS source_version
         WHERE source_version.space_ref = p_space_ref
           AND NOT (scope_kind = 'source_version' AND preserve_source_governance)
           AND (
               scope_kind = 'space'
               OR (scope_kind = 'source_version'
                   AND source_version.source_version_ref = scope_ref::uuid)
               OR (scope_kind = 'source_lineage'
                   AND source_version.source_ref = scope_ref::uuid)
           );
        GET DIAGNOSTICS affected_rows = ROW_COUNT;
        IF affected_rows > 0 THEN
            relation_name := 'kb_catalog.source_version';
            relation_oid := pg_catalog.to_regclass(relation_name)::oid;
            deleted_relation_oids := pg_catalog.array_append(deleted_relation_oids, relation_oid);
            deleted_relation_names := pg_catalog.array_append(deleted_relation_names, relation_name);
            old_relation_paths := pg_catalog.array_append(
                old_relation_paths, pg_catalog.pg_relation_filepath(relation_oid)
            );
        END IF;

        DELETE FROM kb_catalog.import_package AS package
         WHERE package.space_ref = p_space_ref
           AND NOT EXISTS (
               SELECT 1 FROM kb_catalog.source_version AS survivor
                WHERE survivor.space_ref = package.space_ref
                  AND survivor.import_package_ref = package.import_package_ref
           )
           AND (
               scope_kind = 'space'
               OR package.import_package_ref = ANY(target_package_refs)
           );
        GET DIAGNOSTICS affected_rows = ROW_COUNT;
        IF affected_rows > 0 THEN
            relation_name := 'kb_catalog.import_package';
            relation_oid := pg_catalog.to_regclass(relation_name)::oid;
            deleted_relation_oids := pg_catalog.array_append(deleted_relation_oids, relation_oid);
            deleted_relation_names := pg_catalog.array_append(deleted_relation_names, relation_name);
            old_relation_paths := pg_catalog.array_append(
                old_relation_paths, pg_catalog.pg_relation_filepath(relation_oid)
            );
        END IF;
    END IF;

    deletion_lsn := pg_catalog.pg_current_wal_lsn();
    deletion_wal_file := pg_catalog.pg_walfile_name(deletion_lsn);
    target_kind := p_target_kind;
    target_ref := p_target_ref;
    RETURN NEXT;
        RETURN;
    ELSE
        RAISE EXCEPTION USING MESSAGE = 'catalog_deletion_operation_invalid';
    END IF;
END;
$_$;


ALTER FUNCTION kb_catalog.process_catalog_deletion_v1(p_operation_code text, p_space_ref uuid, p_trigger_object_kind text, p_trigger_object_ref text, p_outbox_ref uuid, p_obligation_ref uuid, p_target_kind text, p_target_ref text) OWNER TO kb_catalog_owner;

--
-- Name: read_backup_import_manifest_v1(uuid, uuid); Type: FUNCTION; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE FUNCTION kb_catalog.read_backup_import_manifest_v1(p_space_ref uuid, p_import_package_ref uuid) RETURNS bytea
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE payload bytea;
BEGIN
    IF SESSION_USER<>'kb_control_service' OR p_space_ref IS NULL OR p_import_package_ref IS NULL
       OR pg_catalog.current_setting('kb_control.space_ref',true) IS DISTINCT FROM p_space_ref::text THEN
        RAISE EXCEPTION USING MESSAGE='backup_manifest_catalog_identity_invalid';
    END IF;
    SELECT package.manifest_canonical_bytes INTO STRICT payload FROM kb_catalog.import_package AS package
     WHERE package.space_ref=p_space_ref AND package.import_package_ref=p_import_package_ref AND package.state='accepted';
    RETURN payload;
END;
$$;


ALTER FUNCTION kb_catalog.read_backup_import_manifest_v1(p_space_ref uuid, p_import_package_ref uuid) OWNER TO kb_catalog_owner;

--
-- Name: read_deletion_content_references_v1(uuid, bytea[]); Type: FUNCTION; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE FUNCTION kb_catalog.read_deletion_content_references_v1(p_space_ref uuid, p_digests bytea[] DEFAULT NULL) RETURNS TABLE(reference_kind text, content_object_ref text, source_ref uuid, source_version_ref uuid, material_ref uuid, knowledge_version_ref uuid, attempt_ref uuid, source_access_state text, rights_expires_at timestamp with time zone, package_state text, source_purge_after timestamp with time zone)
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
    item record;
    content_refs text[];
BEGIN
    IF p_space_ref IS NULL
       OR pg_catalog.get_byte(pg_catalog.uuid_send(p_space_ref),6)>>4<>7
       OR pg_catalog.get_byte(pg_catalog.uuid_send(p_space_ref),8)>>6<>2 THEN
        RAISE EXCEPTION USING MESSAGE='deletion_content_space_invalid';
    END IF;
    content_refs:=ARRAY(SELECT 'sha256:'||pg_catalog.encode(digest,'hex') FROM pg_catalog.unnest(p_digests) AS digest);
    -- 所有查询都限单空间；发布回收可按固定摘要集收窄，不读取 control 表或隐藏损坏引用。
    FOR item IN
        WITH content_reference AS (
            SELECT 'source_cas'::text AS reference_kind, object_row.content_object_ref,
                   object_row.object_digest AS expected_digest, object_row.source_version_ref,
                   NULL::uuid AS material_ref, NULL::uuid AS knowledge_version_ref, NULL::uuid AS attempt_ref
              FROM kb_catalog.source_object AS object_row WHERE object_row.space_ref=p_space_ref
                AND (p_digests IS NULL OR object_row.object_digest=ANY(p_digests)
                     OR object_row.content_object_ref=ANY(content_refs))
            UNION ALL
            -- canonical_digest 绑定规范清单；正文 CAS 摘要由同次导入的正文扫描独立证明。
            -- 标量子查询保留缺失与重复扫描错误，不能通过 INNER JOIN 隐藏损坏的正文引用。
            SELECT 'canonical_document', document.content_object_ref, (
                       SELECT scan.input_digest
                         FROM kb_catalog.document_parse_result AS parsed
                         JOIN kb_catalog.source_object AS original
                           ON (original.space_ref,original.source_object_ref)=(parsed.space_ref,parsed.source_object_ref)
                         JOIN kb_catalog.malware_scan_result AS scan
                           ON (scan.space_ref,scan.source_object_ref)=(parsed.space_ref,parsed.source_object_ref)
                        WHERE (parsed.space_ref,parsed.document_parse_result_ref)
                              =(document.space_ref,document.document_parse_result_ref)
                          AND original.source_version_ref=document.source_version_ref
                          AND scan.scan_stage='canonical' AND scan.state='clean'
                   ),
                   document.source_version_ref, NULL::uuid, NULL::uuid, NULL::uuid
              FROM kb_catalog.canonical_document AS document WHERE document.space_ref=p_space_ref
                AND (p_digests IS NULL OR document.content_object_ref=ANY(content_refs))
            UNION ALL
            SELECT 'canonical_material','sha256:'||pg_catalog.encode(material.content_digest,'hex'),
                   material.content_digest,material.source_version_ref,material.material_ref,NULL::uuid,NULL::uuid
              FROM kb_catalog.material AS material WHERE material.space_ref=p_space_ref
                AND (p_digests IS NULL OR material.content_digest=ANY(p_digests))
            UNION ALL
            -- 完整覆盖清单证明材料原对象已封存，只选择本版本采用的资料。
            SELECT 'evidence_copy','sha256:'||pg_catalog.encode(material.content_digest,'hex'),
                   material.content_digest,material.source_version_ref,material.material_ref,
                   manifest.knowledge_version_ref,manifest.attempt_ref
              FROM kb_catalog.retrieval_manifest AS manifest
              JOIN kb_catalog.material AS material ON material.space_ref=manifest.space_ref
             WHERE manifest.space_ref=p_space_ref
               AND (p_digests IS NULL OR material.content_digest=ANY(p_digests))
               AND EXISTS (
                   SELECT 1 FROM kb_catalog.freshness_snapshot AS snapshot
                    WHERE snapshot.space_ref=manifest.space_ref
                      AND snapshot.knowledge_version_ref=manifest.knowledge_version_ref
                      AND EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements(snapshot.source_items) AS source_item(value)
                                   WHERE source_item.value->>'source_version_ref'=material.source_version_ref::text)
               )
            UNION ALL
            SELECT copies.reference_kind, evidence.content_object_ref, evidence.content_digest,
                   material.source_version_ref, material.material_ref,
                   evidence.knowledge_version_ref, evidence.attempt_ref
              FROM kb_catalog.published_file_evidence_v1 AS evidence
              JOIN kb_catalog.material AS material
                ON (material.space_ref,material.material_ref)=(evidence.space_ref,evidence.material_ref)
              CROSS JOIN (VALUES ('evidence_cas'::text),('evidence_copy'::text)) AS copies(reference_kind)
             WHERE evidence.space_ref=p_space_ref
               AND (p_digests IS NULL OR evidence.content_digest=ANY(p_digests)
                    OR evidence.content_object_ref=ANY(content_refs))
        )
        SELECT reference.*, version.source_ref, source_row.access_state AS source_access_state,
               version.rights_expires_at, package.state AS package_state, source_row.purge_after AS source_purge_after
          FROM content_reference AS reference
          JOIN kb_catalog.source_version AS version
            ON version.space_ref=p_space_ref AND version.source_version_ref=reference.source_version_ref
          JOIN kb_catalog.source AS source_row
            ON source_row.space_ref=p_space_ref AND source_row.source_ref=version.source_ref
          JOIN kb_catalog.import_package AS package
            ON package.space_ref=p_space_ref AND package.import_package_ref=version.import_package_ref
    LOOP
        IF item.content_object_ref IS DISTINCT FROM 'sha256:'||pg_catalog.encode(item.expected_digest,'hex')
           OR NOT pg_catalog.isfinite(item.rights_expires_at) THEN
            RAISE EXCEPTION USING MESSAGE='deletion_content_reference_invalid';
        END IF;
        reference_kind:=item.reference_kind;
        content_object_ref:=item.content_object_ref;
        source_ref:=item.source_ref;
        source_version_ref:=item.source_version_ref;
        material_ref:=item.material_ref;
        knowledge_version_ref:=item.knowledge_version_ref;
        attempt_ref:=item.attempt_ref;
        source_access_state:=item.source_access_state;
        rights_expires_at:=item.rights_expires_at;
        package_state:=item.package_state;
        source_purge_after:=item.source_purge_after;
        RETURN NEXT;
    END LOOP;
END;
$$;


ALTER FUNCTION kb_catalog.read_deletion_content_references_v1(p_space_ref uuid, p_digests bytea[]) OWNER TO kb_catalog_owner;

--
-- Name: read_import_retry_candidate_v1(uuid, bytea); Type: FUNCTION; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE FUNCTION kb_catalog.read_import_retry_candidate_v1(p_space_ref uuid, p_manifest_digest bytea) RETURNS SETOF kb_catalog.import_package
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $$
DECLARE
    package_row kb_catalog.import_package%ROWTYPE;
BEGIN
    IF p_space_ref IS NULL OR pg_catalog.octet_length(p_manifest_digest) IS DISTINCT FROM 32 THEN
        RAISE EXCEPTION USING MESSAGE='import_retry_identity_invalid';
    END IF;
    SELECT package.* INTO package_row FROM kb_catalog.import_package AS package
     WHERE package.space_ref=p_space_ref AND package.manifest_digest=p_manifest_digest FOR UPDATE;
    IF NOT FOUND OR package_row.state <> 'failed_retryable' THEN RETURN; END IF;
    IF package_row.processing_stage IS NOT NULL OR package_row.processing_claim_ref IS NOT NULL
       OR package_row.processing_claim_expires_at IS NOT NULL OR package_row.processing_last_heartbeat_at IS NOT NULL
       OR package_row.processing_operation_ref IS NOT NULL OR package_row.terminal_operation_ref IS NULL
       OR package_row.finished_at IS NULL OR pg_catalog.cardinality(package_row.terminal_failure_codes) < 1 THEN
        RAISE EXCEPTION USING MESSAGE='import_retry_previous_claim_not_cleared';
    END IF;
    RETURN NEXT package_row;
END;
$$;


ALTER FUNCTION kb_catalog.read_import_retry_candidate_v1(p_space_ref uuid, p_manifest_digest bytea) OWNER TO kb_catalog_owner;

--
-- Name: resolve_source_currentness_v1(uuid, timestamp with time zone); Type: FUNCTION; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE FUNCTION kb_catalog.resolve_source_currentness_v1(p_space_ref uuid, p_observed_at timestamp with time zone) RETURNS TABLE(source_ref uuid, source_version_ref uuid, current_source_version_ref uuid, access_state text, currentness text, lineage_record jsonb, next_transition_at timestamp with time zone)
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO ''
    SET jit TO 'off'
    AS $$
BEGIN
    -- 实际读取仅采用已确认版本及其必要前序，不赋予待确认上传任何使用资格。
    RETURN QUERY SELECT projected.source_ref,projected.source_version_ref,projected.current_source_version_ref,
        projected.access_state,projected.currentness,projected.lineage_record,projected.next_transition_at
      FROM kb_catalog.project_source_currentness_v1(p_space_ref,p_observed_at,ARRAY[]::uuid[]) projected
     WHERE projected.governed ORDER BY projected.source_ref,projected.source_version_ref;
END;
$$;


ALTER FUNCTION kb_catalog.resolve_source_currentness_v1(p_space_ref uuid, p_observed_at timestamp with time zone) OWNER TO kb_catalog_owner;

--
-- Name: validate_non_retrievable_segments_v1(uuid, bytea); Type: FUNCTION; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE FUNCTION kb_catalog.validate_non_retrievable_segments_v1(p_space_ref uuid, p_raw bytea) RETURNS jsonb
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO ''
    AS $_$
DECLARE
    document jsonb;
    entry jsonb;
    actual_keys text[];
    current_material uuid;
    current_start bigint;
    current_end bigint;
    previous_material uuid;
    previous_end bigint;
BEGIN
    IF p_space_ref IS NULL OR p_raw IS NULL OR pg_catalog.octet_length(p_raw)=0 THEN
        RAISE EXCEPTION USING MESSAGE='build_non_retrievable_segments_missing';
    END IF;
    -- 当前 writer-revoke 载荷全为固定 ASCII 字段；1101 是不含声明 hex 的完整 TaskInput
    -- 最大合法身份长度，与 maximum_one_shot_task_input_size_v1 逐字交叉核验，不增加传输上限。
    IF 2::bigint*pg_catalog.octet_length(p_raw)+1101>1048576 THEN
        RAISE EXCEPTION USING MESSAGE='build_degradation_task_input_limit_exceeded';
    END IF;
    document := pg_catalog.convert_from(p_raw,'UTF8')::jsonb;
    SELECT pg_catalog.array_agg(key ORDER BY key) INTO actual_keys
      FROM pg_catalog.jsonb_object_keys(document) AS item(key);
    IF actual_keys IS DISTINCT FROM ARRAY['schema_version','segments']::text[]
       OR document->'schema_version' IS DISTINCT FROM '1'::jsonb
       OR pg_catalog.jsonb_typeof(document->'segments') IS DISTINCT FROM 'array'
       OR kb_catalog.canonical_json_v1(document) IS DISTINCT FROM p_raw THEN
        RAISE EXCEPTION USING MESSAGE='build_non_retrievable_segments_invalid';
    END IF;
    FOR entry IN SELECT value FROM pg_catalog.jsonb_array_elements(document->'segments') AS item(value) LOOP
        SELECT pg_catalog.array_agg(key ORDER BY key) INTO actual_keys
          FROM pg_catalog.jsonb_object_keys(entry) AS item(key);
        IF actual_keys IS DISTINCT FROM ARRAY[
            'content_byte_range','material_ref','reason_code','stable_locator_ref','token_count']::text[]
           OR pg_catalog.jsonb_typeof(entry->'material_ref') IS DISTINCT FROM 'string'
           OR (entry->>'material_ref') !~ '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'
           OR pg_catalog.jsonb_typeof(entry->'stable_locator_ref') IS DISTINCT FROM 'string'
           OR (entry->>'stable_locator_ref') !~ '^sha256:[0-9a-f]{64}$'
           OR entry->>'reason_code' IS DISTINCT FROM 'complete_structure_exceeds_512_tokens'
           OR pg_catalog.jsonb_typeof(entry->'token_count') IS DISTINCT FROM 'number'
           OR (entry->>'token_count') !~ '^[1-9][0-9]*$'
           OR (entry->>'token_count')::numeric NOT BETWEEN 513 AND 9007199254740991
           OR pg_catalog.jsonb_typeof(entry->'content_byte_range') IS DISTINCT FROM 'object' THEN
            RAISE EXCEPTION USING MESSAGE='build_non_retrievable_segment_invalid';
        END IF;
        SELECT pg_catalog.array_agg(key ORDER BY key) INTO actual_keys
          FROM pg_catalog.jsonb_object_keys(entry->'content_byte_range') AS item(key);
        IF actual_keys IS DISTINCT FROM ARRAY['end_byte_exclusive','start_byte']::text[]
           OR pg_catalog.jsonb_typeof(entry#>'{content_byte_range,start_byte}') IS DISTINCT FROM 'number'
           OR pg_catalog.jsonb_typeof(entry#>'{content_byte_range,end_byte_exclusive}') IS DISTINCT FROM 'number'
           OR (entry#>>'{content_byte_range,start_byte}') !~ '^(0|[1-9][0-9]*)$'
           OR (entry#>>'{content_byte_range,end_byte_exclusive}') !~ '^[1-9][0-9]*$' THEN
            RAISE EXCEPTION USING MESSAGE='build_non_retrievable_segment_range_invalid';
        END IF;
        current_material := (entry->>'material_ref')::uuid;
        current_start := (entry#>>'{content_byte_range,start_byte}')::bigint;
        current_end := (entry#>>'{content_byte_range,end_byte_exclusive}')::bigint;
        IF current_start<0 OR current_end<=current_start OR current_end>8388608
           OR (previous_material IS NOT NULL AND (current_material<previous_material
               OR current_material=previous_material AND current_start<previous_end))
           OR NOT EXISTS (
               SELECT 1 FROM kb_catalog.material AS material
               JOIN kb_catalog.canonical_document AS canonical
                 ON (canonical.space_ref,canonical.source_version_ref,canonical.canonical_document_ref)
                  =(material.space_ref,material.source_version_ref,material.canonical_document_ref)
               WHERE material.space_ref=p_space_ref AND material.material_ref=current_material
                 AND material.material_kind='table'
                 AND material.metadata#>>'{parent_locator,locator_kind}'='canonical_node'
                 AND (material.metadata#>>'{parent_locator,byte_range,start_byte}')::bigint>=0
                 AND (material.metadata#>>'{parent_locator,byte_range,end_byte_exclusive}')::bigint<=canonical.size_bytes
                 AND current_end<=
                     (material.metadata#>>'{parent_locator,byte_range,end_byte_exclusive}')::bigint
                     -(material.metadata#>>'{parent_locator,byte_range,start_byte}')::bigint
           ) THEN
            RAISE EXCEPTION USING MESSAGE='build_non_retrievable_material_or_order_invalid';
        END IF;
        previous_material:=current_material;
        previous_end:=current_end;
    END LOOP;
    RETURN document;
END;
$_$;


ALTER FUNCTION kb_catalog.validate_non_retrievable_segments_v1(p_space_ref uuid, p_raw bytea) OWNER TO kb_catalog_owner;


CREATE FUNCTION kb_catalog.read_cas_import_producer_v1(p_space_ref uuid, p_package_ref uuid) RETURNS jsonb
    LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path TO ''
    AS $cas$
BEGIN
    RETURN (SELECT pg_catalog.jsonb_build_object(
        'state',row.state,'processing_stage',row.processing_stage,
        'processing_claim_ref',row.processing_claim_ref,'processing_operation_ref',row.processing_operation_ref,
        'processing_claim_expires_at',row.processing_claim_expires_at,'terminal_operation_ref',row.terminal_operation_ref
    ) FROM kb_catalog.import_package AS row
    WHERE row.space_ref=p_space_ref AND row.import_package_ref=p_package_ref);
END;
$cas$;
ALTER FUNCTION kb_catalog.read_cas_import_producer_v1(p_space_ref uuid, p_package_ref uuid) OWNER TO kb_catalog_owner;


-- 按本批摘要走固定索引，不在每个对象回收时枚举整个空间。
CREATE FUNCTION kb_catalog.read_cas_referenced_objects_v1(p_space_ref uuid, p_digests bytea[]) RETURNS TABLE(object_digest bytea)
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $cas$
    WITH wanted AS (SELECT DISTINCT digest,'sha256:'||pg_catalog.encode(digest,'hex') AS content_ref FROM pg_catalog.unnest(p_digests) AS digest)
    SELECT original.object_digest FROM kb_catalog.source_object AS original
      WHERE original.space_ref=p_space_ref AND original.object_digest=ANY(p_digests)
    UNION SELECT wanted.digest FROM wanted JOIN kb_catalog.source_object AS original
      ON original.space_ref=p_space_ref AND original.content_object_ref=wanted.content_ref
    UNION SELECT wanted.digest FROM wanted JOIN kb_catalog.canonical_document AS document
      ON document.space_ref=p_space_ref AND document.content_object_ref=wanted.content_ref
    UNION SELECT material.content_digest FROM kb_catalog.material AS material
      WHERE material.space_ref=p_space_ref AND material.content_digest=ANY(p_digests)
    UNION SELECT evidence.content_digest FROM kb_catalog.evidence_unit AS evidence
      WHERE evidence.space_ref=p_space_ref AND evidence.content_digest=ANY(p_digests);
$cas$;
ALTER FUNCTION kb_catalog.read_cas_referenced_objects_v1(uuid,bytea[]) OWNER TO kb_catalog_owner;
-- 原失败尝试的目录清理完成才允许回收曾采用的批次，其他消费者仍按共享保护保留。
CREATE FUNCTION kb_catalog.cas_build_attempt_has_references_v1(p_space_ref uuid, p_version_ref uuid, p_attempt_ref uuid) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $cas$
    SELECT EXISTS(SELECT 1 FROM kb_catalog.evidence_unit WHERE space_ref=p_space_ref AND knowledge_version_ref=p_version_ref AND attempt_ref=p_attempt_ref);
$cas$;
ALTER FUNCTION kb_catalog.cas_build_attempt_has_references_v1(uuid,uuid,uuid) OWNER TO kb_catalog_owner;

-- 控制面核对冻结来源时只读取版本和材料授权。没有材料或没有绑定的行留给控制面拒绝。
CREATE FUNCTION kb_catalog.read_build_material_rights_v1(p_space_ref uuid, p_source_versions uuid[])
RETURNS TABLE(source_version_ref uuid, source_ref uuid, source_version_digest bytea,
              rights_effective_at timestamptz, rights_expires_at timestamptz, material_ref uuid,
              acl_policy_ref uuid, acl_policy_version bigint, binding_access_revision bigint)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO '' AS $rights$
    SELECT version.source_version_ref, version.source_ref, version.source_version_digest,
           (version.rights_basis_record->>'valid_from')::timestamptz, version.rights_expires_at,
           material.material_ref, binding.acl_policy_ref, binding.acl_policy_version, binding.effective_access_revision
      FROM kb_catalog.source_version AS version
      JOIN kb_catalog.source AS source ON (source.space_ref,source.source_ref)=(version.space_ref,version.source_ref)
      JOIN kb_catalog.import_package AS package
        ON (package.space_ref,package.import_package_ref)=(version.space_ref,version.import_package_ref)
      LEFT JOIN kb_catalog.material AS material
        ON (material.space_ref,material.source_version_ref)=(version.space_ref,version.source_version_ref)
      LEFT JOIN kb_catalog.material_acl_binding AS binding
        ON (binding.space_ref,binding.material_ref)=(material.space_ref,material.material_ref)
     WHERE version.space_ref=p_space_ref AND p_space_ref::text=pg_catalog.current_setting('kb_control.space_ref',true)
       AND version.source_version_ref=ANY(p_source_versions) AND version.rights_basis_ref IS NOT NULL
       AND source.access_state='readable' AND package.state='accepted';
$rights$;
ALTER FUNCTION kb_catalog.read_build_material_rights_v1(uuid,uuid[]) OWNER TO kb_catalog_owner;
REVOKE ALL ON FUNCTION kb_catalog.read_build_material_rights_v1(uuid,uuid[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.read_build_material_rights_v1(uuid,uuid[]) TO kb_control_owner;
RESET ROLE;
