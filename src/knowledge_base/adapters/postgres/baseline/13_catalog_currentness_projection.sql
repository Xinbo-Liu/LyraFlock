-- 真实读取与发布计划共用来源图解析；计划确认只投影现态，不写入权利或目录。
SET LOCAL ROLE kb_catalog_owner;

CREATE FUNCTION kb_catalog.project_source_currentness_v1(p_space_ref uuid, p_observed_at timestamptz,
    p_confirming_versions uuid[])
RETURNS TABLE(source_ref uuid, source_version_ref uuid, current_source_version_ref uuid, access_state text,
    currentness text, lineage_record jsonb, next_transition_at timestamptz, governed boolean, pending_use boolean)
    LANGUAGE plpgsql STABLE SECURITY DEFINER
    SET search_path TO ''
    SET jit TO 'off'
    AS $$
DECLARE
    accepted_records jsonb;
    invalid_record boolean;
BEGIN
    IF p_space_ref IS NULL OR p_observed_at IS NULL OR NOT pg_catalog.isfinite(p_observed_at)
       OR p_confirming_versions IS NULL THEN
        RAISE EXCEPTION USING MESSAGE = 'source_currentness_observation_invalid';
    END IF;
    -- 请求内解析来源图；JSONB 默认基数易触发高成本即时编译，本函数采用解释执行。
    -- 每个已接受包从同次读取的规范字节核摘要；后续关系检查使用本次进程内值。
    WITH package_bytes AS MATERIALIZED (
        SELECT package.import_package_ref,
               package.manifest_digest,
               pg_catalog.convert_from(package.manifest_canonical_bytes, 'UTF8') AS full_text,
               ',"manifest_digest":"sha256:' || pg_catalog.encode(package.manifest_digest,'hex') || '"' AS self_field
          FROM kb_catalog.import_package AS package
         WHERE package.space_ref = p_space_ref AND package.state = 'accepted'
    ), packages AS MATERIALIZED (
        -- manifest_digest 承诺排除自身后的规范原字节；不可改用 JSONB 的展示序列化。
        SELECT package.import_package_ref, package.full_text::jsonb AS document,
               pg_catalog.length(package.full_text) - pg_catalog.length(
                   pg_catalog.replace(package.full_text,package.self_field,'')) = pg_catalog.length(package.self_field)
               AND pg_catalog.sha256(pg_catalog.convert_to(
                   pg_catalog.replace(package.full_text,package.self_field,''),'UTF8')) = package.manifest_digest
               AND pg_catalog.replace(package.full_text,package.self_field,'')::jsonb
                   = package.full_text::jsonb - 'manifest_digest' AS digest_matches
          FROM package_bytes AS package
    ), lineages AS MATERIALIZED (
        -- 一包可声明多个版本。按包和原声明键计数，漏项及重项仍由下方身份检查拒绝。
        SELECT package.import_package_ref,item.value->>'source_lineage_ref' AS lineage_ref,
               pg_catalog.jsonb_agg(item.value)->0 AS value,pg_catalog.count(*) AS match_count
          FROM packages AS package
          CROSS JOIN LATERAL pg_catalog.jsonb_array_elements(package.document->'lineage_declarations') AS item(value)
         GROUP BY package.import_package_ref,item.value->>'source_lineage_ref'
    ), known AS (
        SELECT source_row.source_ref, version.source_version_ref,
               source_row.current_source_version_ref, source_row.access_state,
               lineage.value AS lineage_record,
               (lineage.value ->> 'effective_at')::timestamptz AS effective_at,
               lineage.value ->> 'relation_kind' AS relation_kind,
               (lineage.value ->> 'previous_source_version_ref')::uuid AS previous_ref,
               (version.rights_basis_record ->> 'valid_from')::timestamptz AS rights_effective_at,
               version.rights_expires_at,
               version.rights_basis_ref IS NULL AND source_row.access_state='readable' AS pending_use,
               package.digest_matches AND lineage.match_count = 1
                   AND lineage.value ->> 'space_ref' = version.space_ref::text
                   AND lineage.value ->> 'source_version_ref' = version.source_version_ref::text
                   AS identity_matches
           FROM kb_catalog.source AS source_row
           JOIN kb_catalog.source_version AS version
             ON (version.space_ref, version.source_ref) = (source_row.space_ref, source_row.source_ref)
           JOIN packages AS package ON package.import_package_ref = version.import_package_ref
           LEFT JOIN lineages AS lineage ON lineage.import_package_ref=version.import_package_ref
             AND lineage.lineage_ref=version.source_lineage_ref::text
          WHERE source_row.space_ref = p_space_ref
    )
    SELECT COALESCE(pg_catalog.jsonb_agg(pg_catalog.to_jsonb(known)), '[]'::jsonb),
           COALESCE(pg_catalog.bool_or(
               known.identity_matches IS DISTINCT FROM true
               OR known.effective_at IS NULL OR NOT pg_catalog.isfinite(known.effective_at)
               OR (known.rights_effective_at IS NULL AND known.rights_expires_at IS NOT NULL)
               OR (known.rights_effective_at IS NOT NULL AND NOT pg_catalog.isfinite(known.rights_effective_at))
               OR (known.rights_expires_at IS NOT NULL AND (
                   NOT pg_catalog.isfinite(known.rights_effective_at)
                   OR NOT pg_catalog.isfinite(known.rights_expires_at)
                   OR known.rights_effective_at >= known.rights_expires_at))
               OR known.relation_kind IS NULL
               OR known.relation_kind NOT IN ('initial','replaces','corrects','supplements','reparses')
               OR (known.relation_kind = 'initial') <> (known.previous_ref IS NULL)
           ), false)
      INTO accepted_records, invalid_record FROM known;
    IF invalid_record THEN
        RAISE EXCEPTION USING MESSAGE = 'source_currentness_accepted_identity_invalid';
    END IF;
    -- 计划确认只作用于本空间已接受且仍可读的待确认版本，不改写任何权利或访问事实。
    IF EXISTS(SELECT 1 FROM pg_catalog.unnest(p_confirming_versions) AS requested(version_ref)
        WHERE NOT EXISTS(SELECT 1 FROM pg_catalog.jsonb_to_recordset(accepted_records)
            AS item(source_version_ref uuid,pending_use boolean)
            WHERE item.source_version_ref=requested.version_ref AND item.pending_use)) THEN
        RAISE EXCEPTION USING MESSAGE='source_currentness_confirmation_invalid';
    END IF;
    -- 从 initial 沿同源已接受边遍历；漏端点、跨源边、循环或断开的头部都不能降级成空集。
    WITH RECURSIVE known AS MATERIALIZED (
        SELECT * FROM pg_catalog.jsonb_to_recordset(accepted_records) AS item(
            source_ref uuid, source_version_ref uuid, current_source_version_ref uuid,
            relation_kind text, previous_ref uuid
        )
    ), reachable(source_ref, version_ref) AS (
        SELECT item.source_ref, item.source_version_ref FROM known AS item WHERE item.relation_kind = 'initial'
        UNION
        SELECT child.source_ref, child.source_version_ref FROM known AS child
          JOIN reachable AS parent ON (parent.source_ref,parent.version_ref) = (child.source_ref,child.previous_ref)
    )
    SELECT EXISTS (
        SELECT 1 FROM known AS item
         WHERE NOT EXISTS (SELECT 1 FROM reachable AS reached
                            WHERE (reached.source_ref,reached.version_ref) = (item.source_ref,item.source_version_ref))
            OR NOT EXISTS (SELECT 1 FROM known AS head
                            WHERE (head.source_ref,head.source_version_ref) = (item.source_ref,item.current_source_version_ref))
        UNION ALL
        SELECT 1 FROM known AS item GROUP BY item.source_ref
         HAVING pg_catalog.count(*) FILTER (WHERE item.relation_kind = 'initial') <> 1
        UNION ALL
        SELECT 1 FROM kb_catalog.source AS source_row
         WHERE source_row.space_ref = p_space_ref AND NOT EXISTS (
             SELECT 1 FROM known AS head
              WHERE (head.source_ref,head.source_version_ref)
                  = (source_row.source_ref,source_row.current_source_version_ref)
         )
    ) INTO invalid_record;
    IF invalid_record THEN
        RAISE EXCEPTION USING MESSAGE = 'source_currentness_lineage_graph_invalid';
    END IF;
    RETURN QUERY
    WITH RECURSIVE known AS MATERIALIZED (
        SELECT * FROM pg_catalog.jsonb_to_recordset(accepted_records) AS item(
            source_ref uuid, source_version_ref uuid, current_source_version_ref uuid,
            access_state text, lineage_record jsonb, effective_at timestamptz,
            relation_kind text, previous_ref uuid, rights_effective_at timestamptz, rights_expires_at timestamptz,
            pending_use boolean
        )
    ), governed(version_ref) AS (
        SELECT item.source_version_ref FROM known AS item WHERE item.rights_effective_at IS NOT NULL
            -- 尚未生效的计划版本不参与本次确认，不能先改变祖先现态再从最终成员移除。
            OR (item.pending_use AND item.source_version_ref=ANY(p_confirming_versions)
                AND item.effective_at<=p_observed_at)
        UNION
        SELECT child.previous_ref FROM known AS child JOIN governed ON governed.version_ref=child.source_version_ref
         WHERE child.previous_ref IS NOT NULL
    ), governed_versions AS MATERIALIZED (
        SELECT item.* FROM known AS item JOIN governed ON governed.version_ref=item.source_version_ref
    ), governed_heads AS (
        SELECT head.source_ref,pg_catalog.array_agg(head.source_version_ref) AS version_refs
          FROM governed_versions AS head
         WHERE NOT EXISTS (
             SELECT 1 FROM governed_versions AS child WHERE child.previous_ref=head.source_version_ref)
         GROUP BY head.source_ref
    ), superseded AS (
        SELECT DISTINCT successor.source_ref,successor.previous_ref
          FROM governed_versions AS successor
         WHERE successor.relation_kind IN ('replaces','corrects','reparses') AND successor.effective_at<=p_observed_at
    )
    SELECT version.source_ref, version.source_version_ref,
           -- 同源有多个有效头部仍须报错；标量子查询仅展开本来源的头部。
           (SELECT pg_catalog.unnest(head.version_refs)),
            CASE WHEN version.access_state = 'readable'
                       AND version.rights_effective_at <= p_observed_at
                       AND (version.rights_expires_at IS NULL OR p_observed_at < version.rights_expires_at)
                 THEN 'readable' ELSE 'revoked' END,
            CASE WHEN version.effective_at > p_observed_at THEN 'future_effective'
                WHEN replaced.previous_ref IS NOT NULL THEN 'superseded' ELSE 'current' END,
           version.lineage_record,
            -- 同空间首次变为可读的来源也会改变全集，不能只观察当前来源的后继。
            (SELECT pg_catalog.min(boundary.value) FROM governed_versions AS future
               CROSS JOIN LATERAL (VALUES (future.effective_at), (future.rights_effective_at)) AS boundary(value)
              WHERE future.access_state = 'readable' AND boundary.value > p_observed_at),
           membership.version_ref IS NOT NULL, version.pending_use
       FROM known AS version LEFT JOIN governed AS membership ON membership.version_ref=version.source_version_ref
       LEFT JOIN governed_heads AS head ON head.source_ref=version.source_ref
       LEFT JOIN superseded AS replaced ON (replaced.source_ref,replaced.previous_ref)=(version.source_ref,version.source_version_ref)
      ORDER BY version.source_ref, version.source_version_ref;
END;
$$;


ALTER FUNCTION kb_catalog.project_source_currentness_v1(uuid,timestamptz,uuid[]) OWNER TO kb_catalog_owner;
REVOKE ALL ON FUNCTION kb_catalog.project_source_currentness_v1(uuid,timestamptz,uuid[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.project_source_currentness_v1(uuid,timestamptz,uuid[]) TO kb_control_owner;

RESET ROLE;
