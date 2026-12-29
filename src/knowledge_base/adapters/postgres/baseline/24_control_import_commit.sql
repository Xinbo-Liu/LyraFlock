-- 导入与显式分享共用唯一 ACL 登记器；调用方已持有空间写锁。
SET LOCAL ROLE kb_control_owner;
CREATE FUNCTION kb_control.register_acl_policy_v1(p_space_ref uuid,audience_kind text,policy_row jsonb)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path TO '' AS $$
DECLARE
    existing_policy kb_control.acl_policy%ROWTYPE;
    policy_full_row jsonb;
    policy_digest_input_row jsonb;
    policy_full_bytes bytea;
    policy_digest_input_bytes bytea;
    selector_row jsonb;
    selector_kind text;
    selector_field text;
    policy_keys text[];
BEGIN
    IF pg_catalog.jsonb_typeof(policy_row) <> 'object' THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_acl_validation_not_object';
    END IF;
    SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO policy_keys
      FROM pg_catalog.jsonb_object_keys(policy_row) AS object_key(key);
    IF policy_keys IS DISTINCT FROM ARRAY[
        'acl_policy_ref', 'digest_input_canonical_bytes_hex',
        'full_canonical_bytes_hex', 'policy_version'
    ]::text[] THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_acl_validation_fields_invalid';
    END IF;
    IF policy_row ->> 'full_canonical_bytes_hex' !~ '^[0-9a-f]+$'
       OR policy_row ->> 'digest_input_canonical_bytes_hex' !~ '^[0-9a-f]+$'
       OR pg_catalog.length(policy_row ->> 'full_canonical_bytes_hex') % 2 <> 0
       OR pg_catalog.length(policy_row ->> 'digest_input_canonical_bytes_hex') % 2 <> 0 THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_acl_validation_hex_invalid';
    END IF;
    BEGIN
        policy_full_bytes := pg_catalog.decode(
            policy_row ->> 'full_canonical_bytes_hex', 'hex'
        );
        policy_digest_input_bytes := pg_catalog.decode(
            policy_row ->> 'digest_input_canonical_bytes_hex', 'hex'
        );
        policy_full_row := pg_catalog.convert_from(policy_full_bytes, 'UTF8')::jsonb;
        policy_digest_input_row := pg_catalog.convert_from(
            policy_digest_input_bytes, 'UTF8'
        )::jsonb;
    EXCEPTION WHEN OTHERS THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_acl_validation_bytes_invalid';
    END;
    IF policy_digest_input_row ? 'canonical_digest'
       OR policy_full_row IS DISTINCT FROM policy_digest_input_row
          || pg_catalog.jsonb_build_object(
              'canonical_digest', policy_full_row ->> 'canonical_digest'
          )
       OR policy_full_row ->> 'canonical_digest' !~ '^sha256:[0-9a-f]{64}$'
       OR pg_catalog.sha256(policy_digest_input_bytes) IS DISTINCT FROM pg_catalog.decode(
           pg_catalog.substring(policy_full_row ->> 'canonical_digest', 8), 'hex'
       ) THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_acl_policy_digest_mismatch';
    END IF;
    SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO policy_keys
      FROM pg_catalog.jsonb_object_keys(policy_full_row) AS object_key(key);
    IF policy_keys IS DISTINCT FROM ARRAY[
        'acl_policy_ref', 'allow', 'canonical_digest', 'deny', 'effective_at',
        'expires_at', 'policy_kind', 'policy_version', 'required_scope_refs', 'space_ref'
    ]::text[]
       OR (policy_full_row ->> 'space_ref')::uuid IS DISTINCT FROM p_space_ref
       OR (policy_full_row ->> 'acl_policy_ref')::uuid
          IS DISTINCT FROM (policy_row ->> 'acl_policy_ref')::uuid
       OR (policy_full_row ->> 'policy_version')::bigint
          IS DISTINCT FROM (policy_row ->> 'policy_version')::bigint
       OR policy_full_row ->> 'policy_kind' NOT IN ('space_authenticated', 'restricted')
       OR pg_catalog.jsonb_typeof(policy_full_row -> 'required_scope_refs')
          IS DISTINCT FROM 'array'
       OR (policy_full_row ->> 'effective_at')::timestamptz
          > pg_catalog.clock_timestamp()
       OR (
           pg_catalog.jsonb_typeof(policy_full_row -> 'expires_at') <> 'null'
           AND (policy_full_row ->> 'expires_at')::timestamptz
               <= pg_catalog.clock_timestamp()
       ) THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_acl_policy_result_invalid';
    END IF;
    FOR selector_kind IN SELECT pg_catalog.unnest(ARRAY['allow', 'deny'])
    LOOP
        selector_row := policy_full_row -> selector_kind;
        SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO policy_keys
          FROM pg_catalog.jsonb_object_keys(selector_row) AS object_key(key);
        IF policy_keys IS DISTINCT FROM ARRAY[
            'department_refs', 'position_refs', 'user_account_refs'
        ]::text[] THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_acl_selector_fields_invalid';
        END IF;
        FOR selector_field IN SELECT pg_catalog.unnest(
            ARRAY['user_account_refs', 'department_refs', 'position_refs']
        )
        LOOP
            IF pg_catalog.jsonb_typeof(selector_row -> selector_field)
               IS DISTINCT FROM 'array'
               OR EXISTS (
                   SELECT 1
                     FROM pg_catalog.jsonb_array_elements(selector_row -> selector_field) AS item(value)
                    WHERE pg_catalog.jsonb_typeof(item.value) IS DISTINCT FROM 'object'
                       OR item.value IS DISTINCT FROM pg_catalog.jsonb_build_object(
                           'identity_source', item.value ->> 'identity_source',
                           'ref', item.value ->> 'ref'
                       )
                       OR COALESCE(item.value ->> 'identity_source', '') NOT IN ('workbench')
                       OR COALESCE(item.value ->> 'ref', '') = ''
               )
               OR ARRAY(
                   SELECT value
                     FROM pg_catalog.jsonb_array_elements(
                         selector_row -> selector_field
                     ) AS selector_value(value)
               ) IS DISTINCT FROM ARRAY(
                   SELECT value
                     FROM pg_catalog.jsonb_array_elements(
                         selector_row -> selector_field
                     ) AS selector_value(value)
                    GROUP BY value
                    ORDER BY pg_catalog.convert_to(value ->> 'identity_source', 'UTF8'),
                             pg_catalog.convert_to(value ->> 'ref', 'UTF8')
               ) THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_acl_selector_not_canonical';
            END IF;
        END LOOP;
    END LOOP;
    IF ARRAY(
           SELECT value
             FROM pg_catalog.jsonb_array_elements_text(
                 policy_full_row -> 'required_scope_refs'
             ) AS scope(value)
       ) IS DISTINCT FROM ARRAY(
           SELECT value
             FROM pg_catalog.jsonb_array_elements_text(
                 policy_full_row -> 'required_scope_refs'
             ) AS scope(value)
            GROUP BY value
            ORDER BY pg_catalog.convert_to(value, 'UTF8')
       ) THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_acl_scope_not_canonical';
    END IF;
    IF policy_full_row ->> 'policy_kind' = 'space_authenticated' AND (
        pg_catalog.jsonb_array_length(policy_full_row -> 'allow' -> 'user_account_refs') <> 0
        OR pg_catalog.jsonb_array_length(policy_full_row -> 'allow' -> 'department_refs') <> 0
        OR pg_catalog.jsonb_array_length(policy_full_row -> 'allow' -> 'position_refs') <> 0
        OR pg_catalog.jsonb_array_length(policy_full_row -> 'deny' -> 'user_account_refs') <> 0
        OR pg_catalog.jsonb_array_length(policy_full_row -> 'deny' -> 'department_refs') <> 0
        OR pg_catalog.jsonb_array_length(policy_full_row -> 'deny' -> 'position_refs') <> 0
        OR pg_catalog.jsonb_array_length(policy_full_row -> 'required_scope_refs') <> 0
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_space_authenticated_acl_not_empty';
    END IF;
    IF policy_full_row ->> 'policy_kind' = 'restricted'
       AND pg_catalog.jsonb_array_length(policy_full_row -> 'allow' -> 'user_account_refs') = 0
       AND pg_catalog.jsonb_array_length(policy_full_row -> 'allow' -> 'department_refs') = 0
       AND pg_catalog.jsonb_array_length(policy_full_row -> 'allow' -> 'position_refs') = 0 THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_restricted_acl_allow_empty';
    END IF;
    IF audience_kind = 'platform_public'
       AND policy_full_row ->> 'policy_kind' <> 'space_authenticated' THEN
        RAISE EXCEPTION USING MESSAGE = 'public_space_acl_policy_invalid';
    END IF;
    SELECT policy.* INTO existing_policy
      FROM kb_control.acl_policy AS policy
     WHERE policy.space_ref = p_space_ref
       AND policy.acl_policy_ref = (policy_full_row ->> 'acl_policy_ref')::uuid
       AND policy.policy_version = (policy_full_row ->> 'policy_version')::bigint
     FOR UPDATE;
    IF FOUND THEN
        IF existing_policy.schema_version IS DISTINCT FROM 1
           OR existing_policy.policy_kind IS DISTINCT FROM policy_full_row ->> 'policy_kind'
           OR existing_policy.allow_user_account_refs IS DISTINCT FROM policy_full_row -> 'allow' -> 'user_account_refs'
           OR existing_policy.allow_department_refs IS DISTINCT FROM policy_full_row -> 'allow' -> 'department_refs'
           OR existing_policy.allow_position_refs IS DISTINCT FROM policy_full_row -> 'allow' -> 'position_refs'
           OR existing_policy.deny_user_account_refs IS DISTINCT FROM policy_full_row -> 'deny' -> 'user_account_refs'
           OR existing_policy.deny_department_refs IS DISTINCT FROM policy_full_row -> 'deny' -> 'department_refs'
           OR existing_policy.deny_position_refs IS DISTINCT FROM policy_full_row -> 'deny' -> 'position_refs'
           OR existing_policy.required_scope_refs IS DISTINCT FROM ARRAY(
               SELECT pg_catalog.jsonb_array_elements_text(
                   policy_full_row -> 'required_scope_refs'
               )
           )
           OR existing_policy.effective_at
              IS DISTINCT FROM (policy_full_row ->> 'effective_at')::timestamptz
           OR existing_policy.expires_at IS DISTINCT FROM (
               CASE WHEN pg_catalog.jsonb_typeof(policy_full_row -> 'expires_at') = 'null'
                    THEN NULL::timestamptz
                    ELSE (policy_full_row ->> 'expires_at')::timestamptz
               END
           )
           OR existing_policy.canonical_digest IS DISTINCT FROM pg_catalog.decode(
               pg_catalog.substring(policy_full_row ->> 'canonical_digest', 8), 'hex'
           ) THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_existing_acl_policy_mismatch';
        END IF;
    ELSE
        IF EXISTS (
            SELECT 1
              FROM kb_control.acl_policy AS policy
             WHERE policy.space_ref = p_space_ref
               AND policy.canonical_digest = pg_catalog.decode(
                   pg_catalog.substring(
                       policy_full_row ->> 'canonical_digest', 8
                   ), 'hex'
               )
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_acl_policy_digest_identity_conflict';
        END IF;
        INSERT INTO kb_control.acl_policy (
            schema_version, space_ref, acl_policy_ref, policy_version, policy_kind,
            allow_user_account_refs, allow_department_refs, allow_position_refs,
            deny_user_account_refs, deny_department_refs, deny_position_refs,
            required_scope_refs, effective_at, expires_at, canonical_digest
        ) VALUES (
            1, p_space_ref, (policy_full_row ->> 'acl_policy_ref')::uuid,
            (policy_full_row ->> 'policy_version')::bigint,
            policy_full_row ->> 'policy_kind',
            policy_full_row -> 'allow' -> 'user_account_refs',
            policy_full_row -> 'allow' -> 'department_refs',
            policy_full_row -> 'allow' -> 'position_refs',
            policy_full_row -> 'deny' -> 'user_account_refs',
            policy_full_row -> 'deny' -> 'department_refs',
            policy_full_row -> 'deny' -> 'position_refs',
            ARRAY(SELECT pg_catalog.jsonb_array_elements_text(
                policy_full_row -> 'required_scope_refs'
            )),
            (policy_full_row ->> 'effective_at')::timestamptz,
            CASE WHEN pg_catalog.jsonb_typeof(policy_full_row -> 'expires_at') = 'null'
                 THEN NULL ELSE (policy_full_row ->> 'expires_at')::timestamptz END,
            pg_catalog.decode(
                pg_catalog.substring(policy_full_row ->> 'canonical_digest', 8), 'hex'
            )
        );
    END IF;
END;
$$;
REVOKE ALL ON FUNCTION kb_control.register_acl_policy_v1(uuid,text,jsonb) FROM PUBLIC;

-- Name: commit_import_package(jsonb); Type: FUNCTION; Schema: kb_control; Owner: kb_control_owner
--

CREATE FUNCTION kb_control.commit_import_package(commit jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $_$
DECLARE
    p_space_ref uuid := (commit ->> 'space_ref')::uuid;
    p_operation_ref uuid := (commit ->> 'operation_ref')::uuid;
    p_import_package_ref uuid := (commit ->> 'import_package_ref')::uuid;
    operation_row kb_control.operation%ROWTYPE;
    policy_row jsonb;
    commit_keys text[];
    next_revision bigint;
    audience_kind text;
    use_context text;
    change_ref uuid;
    change_time timestamptz;
    change_time_text text;
    source_refs_json text;
    source_version_refs_json text;
    change_record jsonb;
    change_bytes bytea;
    change_digest bytea;
    catalog_graph_digest bytea;
    catalog_result jsonb;
    changes_query_access boolean;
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
    SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO commit_keys
      FROM pg_catalog.jsonb_object_keys(commit) AS object_key(key);
    IF commit_keys IS DISTINCT FROM ARRAY[
        'acl_policy_validation_bytes', 'cas_publication_ref', 'commit_kind', 'expected_revision',
        'import_package_ref', 'manifest_digest_input_canonical_bytes_hex',
        'object_results', 'operation_ref', 'processing_claim_ref', 'space_ref'
    ]::text[] OR commit ->> 'commit_kind' <> 'import_package' THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_commit_kind_required';
    END IF;
    IF pg_catalog.jsonb_typeof(commit -> 'acl_policy_validation_bytes') IS DISTINCT FROM 'array'
       OR pg_catalog.jsonb_typeof(commit -> 'object_results') IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_commit_collection_missing';
    END IF;
    -- 规范原字节随后由目录提交再次核对。仅分析不会改变已有资料的可用全集。
    changes_query_access := pg_catalog.jsonb_array_length(pg_catalog.convert_from(
        pg_catalog.decode(commit ->> 'manifest_digest_input_canonical_bytes_hex', 'hex'), 'UTF8'
    )::jsonb -> 'rights_declarations') > 0;
    SELECT registry.access_revision + CASE WHEN changes_query_access THEN 1 ELSE 0 END,
           registry.audience_kind, registry.use_context
      INTO next_revision, audience_kind, use_context
      FROM kb_control.space_registry AS registry
     WHERE registry.space_ref = p_space_ref
       AND registry.state = 'active'
       AND registry.pending_access_revision IS NULL
     FOR UPDATE;
    IF next_revision IS NULL THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_space_state_conflict';
    END IF;
    SELECT operation.* INTO operation_row
      FROM kb_control.operation AS operation
     WHERE operation.operation_ref = p_operation_ref
       AND operation.space_ref = p_space_ref
       AND operation.command_type = 'import_package.accept.v1'
       AND operation.state = 'running'
     FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_operation_state_conflict';
    END IF;
    IF (
           SELECT pg_catalog.count(DISTINCT pg_catalog.jsonb_build_array(
                      policy.value ->> 'acl_policy_ref', policy.value ->> 'policy_version'
                  ))
             FROM pg_catalog.jsonb_array_elements(
                 commit -> 'acl_policy_validation_bytes'
             ) AS policy(value)
       ) IS DISTINCT FROM pg_catalog.jsonb_array_length(
           commit -> 'acl_policy_validation_bytes'
       )::bigint THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_acl_validation_set_mismatch';
    END IF;
    FOR policy_row IN
        SELECT policy.value
          FROM pg_catalog.jsonb_array_elements(
              commit -> 'acl_policy_validation_bytes'
          ) AS policy(value)
    LOOP
        PERFORM kb_control.register_acl_policy_v1(p_space_ref,audience_kind,policy_row);
    END LOOP;
    catalog_result := kb_catalog.finish_import_package_processing(
        (commit-'cas_publication_ref') || pg_catalog.jsonb_build_object(
            '_server_access_revision', next_revision,
            '_server_acl_validated', true,
            '_server_audience_kind', audience_kind,
            '_server_use_context', use_context,
            '_server_authority', operation_row.accepted_authority
        )
    );
    IF catalog_result ->> 'catalog_graph_digest' !~ '^sha256:[0-9a-f]{64}$' THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_catalog_graph_digest_missing';
    END IF;
    catalog_graph_digest := pg_catalog.decode(
        pg_catalog.substring(catalog_result ->> 'catalog_graph_digest', 8), 'hex'
    );
    PERFORM kb_control.adopt_cas_publication_v1(commit,catalog_graph_digest);
    -- 通知随本事务提交；收件仍须由原操作核实解析、访问修订及组织使用规则。
    PERFORM pg_catalog.pg_notify('kb_file_work','');
    IF NOT changes_query_access THEN
        UPDATE kb_control.operation SET state='succeeded',result_digest=catalog_graph_digest,
               completed_at=pg_catalog.clock_timestamp() WHERE operation_ref=p_operation_ref;
        RETURN catalog_result;
    END IF;
    change_ref := pg_catalog.uuidv7();
    change_time := pg_catalog.clock_timestamp();
    change_time_text := pg_catalog.to_char(
        change_time AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'
    );
    change_record := pg_catalog.jsonb_build_object(
        'schema_version', 1, 'space_ref', p_space_ref, 'access_revision', next_revision,
        'change_ref', change_ref, 'change_type', 'import_package_accepted',
        'object_kind', 'space', 'object_ref', p_space_ref,
        'details', pg_catalog.jsonb_build_object(
            'import_package_ref', p_import_package_ref,
            'source_refs', catalog_result -> 'source_refs',
            'source_version_refs', catalog_result -> 'source_version_refs',
            'catalog_graph_digest', catalog_result ->> 'catalog_graph_digest'
        ),
        'operation_ref', p_operation_ref, 'changed_at', change_time_text
    );
    SELECT '[' || COALESCE(
               pg_catalog.string_agg(
                   '"' || source_ref || '"', ',' ORDER BY source_ref::uuid
               ), ''
           ) || ']'
      INTO source_refs_json
      FROM pg_catalog.jsonb_array_elements_text(
          catalog_result -> 'source_refs'
      ) AS source(source_ref);
    SELECT '[' || COALESCE(
               pg_catalog.string_agg(
                   '"' || source_version_ref || '"', ',' ORDER BY source_version_ref::uuid
               ), ''
           ) || ']'
      INTO source_version_refs_json
      FROM pg_catalog.jsonb_array_elements_text(
          catalog_result -> 'source_version_refs'
      ) AS version(source_version_ref);
    change_bytes := pg_catalog.convert_to(
        pg_catalog.format(
            '{"access_revision":%s,"change_ref":"%s","change_type":"import_package_accepted",'
            || '"changed_at":"%s","details":{"catalog_graph_digest":"%s",'
            || '"import_package_ref":"%s","source_refs":%s,"source_version_refs":%s},'
            || '"object_kind":"space","object_ref":"%s","operation_ref":"%s",'
            || '"schema_version":1,"space_ref":"%s"}',
            next_revision, change_ref, change_time_text,
            catalog_result ->> 'catalog_graph_digest', p_import_package_ref,
            source_refs_json, source_version_refs_json, p_space_ref, p_operation_ref,
            p_space_ref
        ),
        'UTF8'
    );
    IF pg_catalog.convert_from(change_bytes, 'UTF8')::jsonb
       IS DISTINCT FROM change_record THEN
        RAISE EXCEPTION USING MESSAGE = 'import_package_access_change_database_row_mismatch';
    END IF;
    change_digest := pg_catalog.sha256(change_bytes);
    INSERT INTO kb_control.access_change (
        schema_version, space_ref, access_revision, change_ref, change_type, object_kind,
        object_ref, details, operation_ref, changed_at, change_canonical_bytes, change_digest
    ) VALUES (
        1, p_space_ref, next_revision, change_ref, 'import_package_accepted', 'space',
        p_space_ref::text,
        pg_catalog.jsonb_build_object(
            'import_package_ref', p_import_package_ref,
            'source_refs', catalog_result -> 'source_refs',
            'source_version_refs', catalog_result -> 'source_version_refs',
            'catalog_graph_digest', catalog_result ->> 'catalog_graph_digest'
        ),
        p_operation_ref, change_time, change_bytes, change_digest
    );
    UPDATE kb_control.space_registry AS registry
       SET access_revision = next_revision
     WHERE registry.space_ref = p_space_ref;
    UPDATE kb_control.operation AS operation
       SET state = 'succeeded', result_digest = catalog_graph_digest,
           completed_at = pg_catalog.clock_timestamp()
     WHERE operation.operation_ref = p_operation_ref;
    RETURN catalog_result;
END;
$_$;


ALTER FUNCTION kb_control.commit_import_package(commit jsonb) OWNER TO kb_control_owner;

--
