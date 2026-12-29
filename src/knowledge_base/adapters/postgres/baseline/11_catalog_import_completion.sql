-- Name: finish_import_package_processing(jsonb); Type: FUNCTION; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE FUNCTION kb_catalog.finish_import_package_processing(commit jsonb) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO ''
    AS $_$
DECLARE
    commit_kind text;
    item jsonb;
    p_space_ref uuid;
    p_import_package_ref uuid;
    p_attempt_ref uuid;
    p_knowledge_version_ref uuid;
    p_operation_ref uuid;
    p_processing_claim_ref uuid;
    p_expected_revision bigint;
    expected_object_count integer;
    actual_keys text[];
    evidence_count bigint;
    source_row jsonb;
    source_version_row jsonb;
    manifest_row jsonb;
    non_retrievable_bytes bytea;
    non_retrievable_document jsonb;
    freshness_row jsonb;
    package_row kb_catalog.import_package%ROWTYPE;
    manifest_document jsonb;
    import_manifest_digest_input_document jsonb;
    import_manifest_digest_input_bytes bytea;
    object_row jsonb;
    object_result jsonb;
    raw_malware_scan_result_row jsonb;
    canonical_malware_scan_result_row jsonb;
    file_format_detection_envelope jsonb;
    file_format_detection_result jsonb;
    file_format_detection_digest_input jsonb;
    file_format_detection_bytes bytea;
    file_format_detection_digest_input_bytes bytea;
    document_parse_envelope jsonb;
    document_parse_result jsonb;
    document_parse_digest_input jsonb;
    document_parse_bytes bytea;
    document_parse_digest_input_bytes bytea;
    canonical_document_envelope jsonb;
    canonical_document_result jsonb;
    canonical_document_digest_input jsonb;
    canonical_document_bytes bytea;
    canonical_document_digest_input_bytes bytea;
    material_result_envelope jsonb;
    material_result jsonb;
    material_digest_input jsonb;
    material_result_bytes bytea;
    material_digest_input_bytes bytea;
    acl_validation_row jsonb;
    acl_full_row jsonb;
    acl_digest_input_row jsonb;
    acl_manifest_row jsonb;
    acl_full_bytes bytea;
    acl_digest_input_bytes bytea;
    alias_row jsonb;
    declaration_row jsonb;
    lineage_row jsonb;
    basis_row jsonb;
    existing_source kb_catalog.source%ROWTYPE;
    assigned_policy_ref uuid;
    assigned_policy_version bigint;
    current_source_ref uuid;
    current_source_version_ref uuid;
    current_source_object_ref uuid;
    final_source_version_ref uuid;
    current_material_ref uuid;
    current_access_revision bigint;
    server_audience_kind text;
    server_use_context text;
    source_version_count bigint;
    reached_source_version_count bigint;
    count_kind text;
    build_phase text;
    batch_canonical_bytes bytea;
    batch_digest bytea;
    batch_row_count bigint;
    existing_batch_row_count bigint;
    batch_material_refs uuid[];
    previous_evidence_ref_bytes bytea;
    current_evidence_ref_bytes bytea;
    server_build_input_digest bytea;
    authoritative_required_relations_digest bytea;
    existing_evidence kb_catalog.evidence_unit%ROWTYPE;
    index_finalization_row jsonb;
    manifest_digest_input_bytes bytea;
    manifest_digest_input_document jsonb;
    manifest_digest_document jsonb;
    snapshot_digest_input_bytes bytea;
    snapshot_digest_input_document jsonb;
    snapshot_digest_document jsonb;
    freshness_source_mismatch boolean;
    postgres_inventory_digest bytea;
    projected_evidence_digest bytea;
    expected_write_inventory_digest bytea;
    postgres_inventory_count bigint;
    inventory_evidence record;
    count_row jsonb;
    catalog_graph_document jsonb;
    catalog_graph_digest bytea;
BEGIN
    IF pg_catalog.jsonb_typeof(commit) <> 'object' THEN
        RAISE EXCEPTION USING MESSAGE = 'catalog_commit_not_object';
    END IF;
    commit_kind := commit ->> 'commit_kind';
    p_space_ref := (commit ->> 'space_ref')::uuid;

    IF commit_kind = 'import_package' THEN
        SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO actual_keys
          FROM pg_catalog.jsonb_object_keys(commit) AS object_key(key);
        IF actual_keys IS DISTINCT FROM ARRAY[
            '_server_access_revision', '_server_acl_validated', '_server_audience_kind', '_server_authority',
            '_server_use_context',
            'acl_policy_validation_bytes',
            'commit_kind', 'expected_revision', 'import_package_ref',
            'manifest_digest_input_canonical_bytes_hex', 'object_results', 'operation_ref',
            'processing_claim_ref', 'space_ref'
        ]::text[] THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_commit_fields_invalid';
        END IF;
        p_import_package_ref := (commit ->> 'import_package_ref')::uuid;
        p_operation_ref := (commit ->> 'operation_ref')::uuid;
        p_processing_claim_ref := (commit ->> 'processing_claim_ref')::uuid;
        p_expected_revision := (commit ->> 'expected_revision')::bigint;
        current_access_revision := (commit ->> '_server_access_revision')::bigint;
        server_audience_kind := commit ->> '_server_audience_kind';
        server_use_context := commit ->> '_server_use_context';
        IF (commit ->> '_server_acl_validated')::boolean IS DISTINCT FROM true
           OR current_access_revision <= 0
           OR server_audience_kind NOT IN ('organization_private', 'platform_public')
           OR server_use_context IS NULL OR server_use_context !~ '^[a-z][a-z0-9_]{0,63}$'
           OR pg_catalog.jsonb_typeof(commit -> 'object_results') IS DISTINCT FROM 'array'
           OR pg_catalog.jsonb_typeof(commit -> 'acl_policy_validation_bytes') IS DISTINCT FROM 'array'
           OR commit ->> 'manifest_digest_input_canonical_bytes_hex' IS NULL
           OR commit ->> 'manifest_digest_input_canonical_bytes_hex' !~ '^[0-9a-f]+$'
           OR pg_catalog.length(commit ->> 'manifest_digest_input_canonical_bytes_hex') % 2 <> 0 THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_commit_internal_envelope_invalid';
        END IF;

        SELECT package.* INTO package_row
          FROM kb_catalog.import_package AS package
         WHERE package.space_ref = p_space_ref
           AND package.import_package_ref = p_import_package_ref
           AND package.state = 'processing'
           AND package.processing_stage = 'catalog_commit'
           AND package.processing_revision = p_expected_revision
           AND package.processing_claim_ref = p_processing_claim_ref
           AND package.processing_operation_ref = p_operation_ref
           AND package.processing_claim_expires_at >= pg_catalog.clock_timestamp()
         FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_commit_revision_or_claim_conflict';
        END IF;
        BEGIN
            manifest_document := pg_catalog.convert_from(
                package_row.manifest_canonical_bytes, 'UTF8'
            )::jsonb;
            import_manifest_digest_input_bytes := pg_catalog.decode(
                commit ->> 'manifest_digest_input_canonical_bytes_hex', 'hex'
            );
            import_manifest_digest_input_document := pg_catalog.convert_from(
                import_manifest_digest_input_bytes, 'UTF8'
            )::jsonb;
        EXCEPTION
            WHEN OTHERS THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_manifest_validation_bytes_invalid';
        END;
        IF import_manifest_digest_input_document ? 'manifest_digest'
           OR pg_catalog.sha256(import_manifest_digest_input_bytes)
              IS DISTINCT FROM package_row.manifest_digest
           OR manifest_document IS DISTINCT FROM
              import_manifest_digest_input_document || pg_catalog.jsonb_build_object(
                  'manifest_digest',
                  'sha256:' || pg_catalog.encode(package_row.manifest_digest, 'hex')
              )
           OR (manifest_document ->> 'space_ref')::uuid IS DISTINCT FROM p_space_ref
           OR (manifest_document ->> 'package_ref')::uuid IS DISTINCT FROM p_import_package_ref
           OR pg_catalog.jsonb_array_length(manifest_document -> 'objects')
              IS DISTINCT FROM package_row.object_count THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_manifest_identity_mismatch';
        END IF;

        IF pg_catalog.jsonb_array_length(commit -> 'acl_policy_validation_bytes')
           IS DISTINCT FROM pg_catalog.jsonb_array_length(manifest_document -> 'acl_policies')
           OR (
               SELECT pg_catalog.count(DISTINCT pg_catalog.jsonb_build_array(
                          validation.value ->> 'acl_policy_ref',
                          validation.value ->> 'policy_version'
                      ))
                 FROM pg_catalog.jsonb_array_elements(
                     commit -> 'acl_policy_validation_bytes'
                 ) AS validation(value)
           ) IS DISTINCT FROM pg_catalog.jsonb_array_length(
               commit -> 'acl_policy_validation_bytes'
           )::bigint THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_acl_validation_set_mismatch';
        END IF;
        FOR acl_validation_row IN
            SELECT validation.value
              FROM pg_catalog.jsonb_array_elements(
                  commit -> 'acl_policy_validation_bytes'
              ) AS validation(value)
        LOOP
            SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO actual_keys
              FROM pg_catalog.jsonb_object_keys(acl_validation_row) AS object_key(key);
            IF actual_keys IS DISTINCT FROM ARRAY[
                'acl_policy_ref', 'digest_input_canonical_bytes_hex',
                'full_canonical_bytes_hex', 'policy_version'
            ]::text[]
               OR acl_validation_row ->> 'full_canonical_bytes_hex' !~ '^[0-9a-f]+$'
               OR acl_validation_row ->> 'digest_input_canonical_bytes_hex' !~ '^[0-9a-f]+$'
               OR pg_catalog.length(
                   acl_validation_row ->> 'full_canonical_bytes_hex'
               ) % 2 <> 0
               OR pg_catalog.length(
                   acl_validation_row ->> 'digest_input_canonical_bytes_hex'
               ) % 2 <> 0 THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_acl_validation_envelope_invalid';
            END IF;
            BEGIN
                acl_full_bytes := pg_catalog.decode(
                    acl_validation_row ->> 'full_canonical_bytes_hex', 'hex'
                );
                acl_digest_input_bytes := pg_catalog.decode(
                    acl_validation_row ->> 'digest_input_canonical_bytes_hex', 'hex'
                );
                acl_full_row := pg_catalog.convert_from(acl_full_bytes, 'UTF8')::jsonb;
                acl_digest_input_row := pg_catalog.convert_from(
                    acl_digest_input_bytes, 'UTF8'
                )::jsonb;
            EXCEPTION WHEN OTHERS THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_acl_validation_bytes_invalid';
            END;
            SELECT policy.value INTO acl_manifest_row
              FROM pg_catalog.jsonb_array_elements(
                  manifest_document -> 'acl_policies'
              ) AS policy(value)
             WHERE policy.value ->> 'acl_policy_ref'
                   = acl_validation_row ->> 'acl_policy_ref'
               AND policy.value ->> 'policy_version'
                   = acl_validation_row ->> 'policy_version';
            IF NOT FOUND
               OR acl_full_row IS DISTINCT FROM acl_manifest_row
               OR acl_digest_input_row ? 'canonical_digest'
               OR acl_full_row IS DISTINCT FROM acl_digest_input_row
                  || pg_catalog.jsonb_build_object(
                      'canonical_digest', acl_full_row ->> 'canonical_digest'
                  )
               OR acl_full_row ->> 'canonical_digest' !~ '^sha256:[0-9a-f]{64}$'
               OR pg_catalog.sha256(acl_digest_input_bytes) IS DISTINCT FROM pg_catalog.decode(
                   pg_catalog.substring(acl_full_row ->> 'canonical_digest', 8), 'hex'
               ) THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_acl_manifest_binding_mismatch';
            END IF;
        END LOOP;
        IF server_audience_kind = 'platform_public' AND EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(
                  manifest_document -> 'objects'
              ) AS manifest_object(value)
             WHERE manifest_object.value ->> 'classification_ref' <> 'public'
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'public_space_classification_invalid';
        END IF;
        IF server_audience_kind = 'platform_public' AND EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(
                  manifest_document -> 'acl_policies'
              ) AS policy(value)
             WHERE policy.value ->> 'policy_kind' <> 'space_authenticated'
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'public_space_acl_policy_invalid';
        END IF;
        IF EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(
                  manifest_document -> 'objects'
              ) AS manifest_object(value)
              JOIN LATERAL (
                  SELECT policy.value
                    FROM pg_catalog.jsonb_array_elements(
                        manifest_document -> 'acl_policies'
                    ) AS policy(value)
                   WHERE policy.value ->> 'acl_policy_ref'
                         = manifest_object.value ->> 'acl_policy_ref'
                     AND policy.value ->> 'policy_version'
                         = manifest_object.value ->> 'acl_policy_version'
              ) AS bound_policy ON true
             WHERE manifest_object.value ->> 'classification_ref' = 'internal_confidential'
               AND bound_policy.value ->> 'policy_kind' <> 'restricted'
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'confidential_source_requires_restricted_acl';
        END IF;

        -- 治理数组、对象与结果集合先做完整对象关系校验；在本段结束前不得写任何目录行。
        IF pg_catalog.jsonb_array_length(manifest_document -> 'rights_bases') NOT BETWEEN 0 AND 1000
           OR pg_catalog.jsonb_array_length(manifest_document -> 'rights_declarations') NOT BETWEEN 0 AND 1000
           OR pg_catalog.jsonb_array_length(manifest_document -> 'lineage_declarations') NOT BETWEEN 1 AND 1000
           OR pg_catalog.jsonb_array_length(manifest_document -> 'acl_policies') NOT BETWEEN 1 AND 1000
           OR pg_catalog.jsonb_array_length(commit -> 'object_results')
              IS DISTINCT FROM package_row.object_count THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_graph_cardinality_invalid';
        END IF;
        IF EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'rights_bases') AS basis(value)
             WHERE pg_catalog.jsonb_typeof(basis.value) IS DISTINCT FROM 'object'
                OR (
                    SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8'))
                      FROM pg_catalog.jsonb_object_keys(basis.value) AS object_key(key)
                ) IS DISTINCT FROM ARRAY[
                    'basis_kind', 'basis_ref', 'evidence_digest', 'evidence_location',
                    'permitted_use', 'provider_ref', 'redistribution_mode', 'schema_version',
                    'valid_from', 'valid_until'
                ]::text[]
                OR basis.value ->> 'schema_version' <> 'kb.source-rights-basis/1'
                OR basis.value ->> 'evidence_digest' !~ '^sha256:[0-9a-f]{64}$'
                OR CASE
                    WHEN pg_catalog.jsonb_typeof(basis.value -> 'permitted_use') IS DISTINCT FROM 'array'
                        THEN true
                    ELSE pg_catalog.jsonb_array_length(basis.value -> 'permitted_use') > 32
                        OR EXISTS (
                            SELECT 1
                              FROM (
                                  SELECT entry.value, pg_catalog.lag(
                                             pg_catalog.convert_to(entry.value #>> '{}', 'UTF8')
                                         ) OVER (ORDER BY entry.ordinality) AS previous_use
                                    FROM pg_catalog.jsonb_array_elements(basis.value -> 'permitted_use')
                                         WITH ORDINALITY AS entry(value, ordinality)
                              ) AS usage
                             WHERE pg_catalog.jsonb_typeof(usage.value) IS DISTINCT FROM 'string'
                                OR (usage.value #>> '{}') COLLATE "C" !~ '^[a-z][a-z0-9_]{0,63}$'
                                OR pg_catalog.convert_to(usage.value #>> '{}', 'UTF8') <= usage.previous_use
                        )
                END
                OR NOT (basis.value -> 'permitted_use' ? server_use_context)
                OR basis.value ->> 'basis_kind' NOT IN (
                    'license', 'contract', 'owner_permission', 'publication_terms'
                )
                OR basis.value ->> 'redistribution_mode' NOT IN (
                    'none', 'organization_only',
                    'authenticated_platform_sharing_and_demonstration'
                )
                OR (basis.value ->> 'valid_from')::timestamptz > pg_catalog.clock_timestamp()
                OR (
                    pg_catalog.jsonb_typeof(basis.value -> 'valid_until') <> 'null'
                    AND (basis.value ->> 'valid_until')::timestamptz
                        <= pg_catalog.clock_timestamp()
                )
        ) OR (
            SELECT pg_catalog.count(DISTINCT basis.value ->> 'basis_ref')
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'rights_bases') AS basis(value)
        ) IS DISTINCT FROM pg_catalog.jsonb_array_length(manifest_document -> 'rights_bases')::bigint THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_rights_basis_invalid';
        END IF;
        IF EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'rights_declarations') AS declaration(value)
             WHERE pg_catalog.jsonb_typeof(declaration.value) IS DISTINCT FROM 'object'
                OR (
                    SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8'))
                      FROM pg_catalog.jsonb_object_keys(declaration.value) AS object_key(key)
                ) IS DISTINCT FROM ARRAY[
                    'basis_ref', 'content_owner_ref', 'declaration_ref', 'permitted_use',
                    'rights_expires_at', 'schema_version', 'source_ref', 'source_version_ref',
                    'space_ref'
                ]::text[]
                OR declaration.value ->> 'schema_version' <> 'kb.source-rights-declaration/1'
                OR (declaration.value ->> 'space_ref')::uuid IS DISTINCT FROM p_space_ref
                OR declaration.value ->> 'permitted_use' IS DISTINCT FROM server_use_context
                OR (declaration.value ->> 'rights_expires_at')::timestamptz
                   <= pg_catalog.clock_timestamp()
        ) OR (
            SELECT pg_catalog.count(DISTINCT declaration.value ->> 'source_version_ref')
              FROM pg_catalog.jsonb_array_elements(
                  manifest_document -> 'rights_declarations'
              ) AS declaration(value)
        ) IS DISTINCT FROM pg_catalog.jsonb_array_length(
            manifest_document -> 'rights_declarations'
        )::bigint THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_rights_declaration_invalid';
        END IF;
        IF EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'lineage_declarations') AS lineage(value)
             WHERE pg_catalog.jsonb_typeof(lineage.value) IS DISTINCT FROM 'object'
                OR (
                    SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8'))
                      FROM pg_catalog.jsonb_object_keys(lineage.value) AS object_key(key)
                ) IS DISTINCT FROM ARRAY[
                    'effective_at', 'previous_source_version_ref', 'relation_kind',
                    'schema_version', 'source_lineage_ref', 'source_version_ref', 'space_ref'
                ]::text[]
                OR lineage.value ->> 'schema_version' <> 'kb.source-lineage/1'
                OR (lineage.value ->> 'space_ref')::uuid IS DISTINCT FROM p_space_ref
                OR lineage.value ->> 'relation_kind' NOT IN (
                    'initial', 'replaces', 'corrects', 'supplements', 'reparses'
                )
        ) OR (
            SELECT pg_catalog.count(DISTINCT lineage.value ->> 'source_version_ref')
              FROM pg_catalog.jsonb_array_elements(
                  manifest_document -> 'lineage_declarations'
              ) AS lineage(value)
        ) IS DISTINCT FROM pg_catalog.jsonb_array_length(
            manifest_document -> 'lineage_declarations'
        )::bigint OR (
            SELECT pg_catalog.count(DISTINCT lineage.value ->> 'source_lineage_ref')
              FROM pg_catalog.jsonb_array_elements(
                  manifest_document -> 'lineage_declarations'
              ) AS lineage(value)
        ) IS DISTINCT FROM pg_catalog.jsonb_array_length(
            manifest_document -> 'lineage_declarations'
        )::bigint THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_lineage_declaration_invalid';
        END IF;
        IF EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'acl_policies') AS policy(value)
             WHERE pg_catalog.jsonb_typeof(policy.value) IS DISTINCT FROM 'object'
                OR (
                    SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8'))
                      FROM pg_catalog.jsonb_object_keys(policy.value) AS object_key(key)
                ) IS DISTINCT FROM ARRAY[
                    'acl_policy_ref', 'allow', 'canonical_digest', 'deny', 'effective_at',
                    'expires_at', 'policy_kind', 'policy_version', 'required_scope_refs',
                    'space_ref'
                ]::text[]
                OR (policy.value ->> 'space_ref')::uuid IS DISTINCT FROM p_space_ref
                OR policy.value ->> 'canonical_digest' !~ '^sha256:[0-9a-f]{64}$'
        ) OR (
            SELECT pg_catalog.count(DISTINCT pg_catalog.jsonb_build_array(
                       policy.value ->> 'acl_policy_ref', policy.value ->> 'policy_version'
                   ))
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'acl_policies') AS policy(value)
        ) IS DISTINCT FROM pg_catalog.jsonb_array_length(manifest_document -> 'acl_policies')::bigint THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_acl_policy_manifest_invalid';
        END IF;
        IF EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'objects') AS manifest_object(value)
             WHERE manifest_object.value ->> 'classification_ref' NOT IN (
                       'public', 'internal', 'internal_confidential'
                   )
                OR manifest_object.value ->> 'media_type' NOT IN ('text_pdf', 'docx', 'xlsx', 'png', 'jpeg')
                OR manifest_object.value ->> 'sha256' !~ '^sha256:[0-9a-f]{64}$'
                OR manifest_object.value ->> 'acl_policy_digest' !~ '^sha256:[0-9a-f]{64}$'
                OR (manifest_object.value -> 'rights_basis_ref' <> 'null'::jsonb AND NOT EXISTS (
                    SELECT 1
                      FROM pg_catalog.jsonb_array_elements(
                          manifest_document -> 'rights_declarations'
                      ) AS declaration(value)
                     WHERE declaration.value ->> 'source_ref'
                           = manifest_object.value ->> 'source_ref'
                       AND declaration.value ->> 'source_version_ref'
                           = manifest_object.value ->> 'source_version_ref'
                       AND declaration.value ->> 'basis_ref'
                           = manifest_object.value ->> 'rights_basis_ref'
                ))
                OR (manifest_object.value -> 'rights_basis_ref' = 'null'::jsonb AND (
                    server_audience_kind <> 'organization_private' OR EXISTS (
                        SELECT 1 FROM pg_catalog.jsonb_array_elements(
                            manifest_document -> 'rights_declarations') AS declaration(value)
                         WHERE declaration.value ->> 'source_version_ref'
                               = manifest_object.value ->> 'source_version_ref'
                    )
                ))
                OR NOT EXISTS (
                    SELECT 1
                      FROM pg_catalog.jsonb_array_elements(
                          manifest_document -> 'lineage_declarations'
                      ) AS lineage(value)
                     WHERE lineage.value ->> 'source_version_ref'
                           = manifest_object.value ->> 'source_version_ref'
                       AND lineage.value ->> 'source_lineage_ref'
                           = manifest_object.value ->> 'source_lineage_ref'
                )
                OR NOT EXISTS (
                    SELECT 1
                      FROM pg_catalog.jsonb_array_elements(
                          manifest_document -> 'acl_policies'
                      ) AS policy(value)
                     WHERE policy.value ->> 'acl_policy_ref'
                           = manifest_object.value ->> 'acl_policy_ref'
                       AND policy.value ->> 'policy_version'
                           = manifest_object.value ->> 'acl_policy_version'
                       AND policy.value ->> 'canonical_digest'
                           = manifest_object.value ->> 'acl_policy_digest'
                )
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_manifest_reference_unresolved';
        END IF;
        IF EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(
                  manifest_document -> 'rights_declarations'
              ) AS declaration(value)
             WHERE NOT EXISTS (
                 SELECT 1
                   FROM pg_catalog.jsonb_array_elements(
                       manifest_document -> 'rights_bases'
                   ) AS basis(value)
                  WHERE basis.value ->> 'basis_ref' = declaration.value ->> 'basis_ref'
             )
        ) OR EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'rights_bases') AS basis(value)
             WHERE NOT EXISTS (
                       SELECT 1
                         FROM pg_catalog.jsonb_array_elements(
                             manifest_document -> 'rights_declarations'
                         ) AS declaration(value)
                        WHERE declaration.value ->> 'basis_ref' = basis.value ->> 'basis_ref'
                   )
        ) OR EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'acl_policies') AS policy(value)
             WHERE NOT EXISTS (
                       SELECT 1
                         FROM pg_catalog.jsonb_array_elements(
                             manifest_document -> 'objects'
                         ) AS manifest_object(value)
                        WHERE manifest_object.value ->> 'acl_policy_ref'
                              = policy.value ->> 'acl_policy_ref'
                          AND manifest_object.value ->> 'acl_policy_version'
                              = policy.value ->> 'policy_version'
                          AND manifest_object.value ->> 'acl_policy_digest'
                              = policy.value ->> 'canonical_digest'
                   )
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_manifest_unreferenced_governance_object';
        END IF;
        IF EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(
                  manifest_document -> 'rights_declarations'
              ) AS declaration(value)
              JOIN LATERAL (
                  SELECT basis.value
                    FROM pg_catalog.jsonb_array_elements(
                        manifest_document -> 'rights_bases'
                    ) AS basis(value)
                   WHERE basis.value ->> 'basis_ref' = declaration.value ->> 'basis_ref'
              ) AS matched_basis ON true
             WHERE (declaration.value ->> 'rights_expires_at')::timestamptz
                   <= (matched_basis.value ->> 'valid_from')::timestamptz
                OR (
                    pg_catalog.jsonb_typeof(matched_basis.value -> 'valid_until') <> 'null'
                    AND (declaration.value ->> 'rights_expires_at')::timestamptz
                        > (matched_basis.value ->> 'valid_until')::timestamptz
                )
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_rights_window_invalid';
        END IF;
        IF EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'objects') AS manifest_object(value)
             GROUP BY manifest_object.value ->> 'source_version_ref'
            HAVING pg_catalog.count(DISTINCT pg_catalog.jsonb_build_array(
                       manifest_object.value -> 'source_ref',
                       manifest_object.value -> 'rights_basis_ref',
                       manifest_object.value -> 'classification_ref',
                       manifest_object.value -> 'acl_policy_ref',
                       manifest_object.value -> 'acl_policy_version',
                       manifest_object.value -> 'acl_policy_digest',
                       manifest_object.value -> 'source_lineage_ref',
                       manifest_object.value -> 'citation_source_label',
                       manifest_object.value -> 'citation_version_label',
                       manifest_object.value -> 'citation_as_of_visibility',
                       manifest_object.value -> 'business_effective_at',
                       manifest_object.value -> 'business_timezone'
                   )) <> 1
        ) OR EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'objects') AS manifest_object(value)
             GROUP BY manifest_object.value ->> 'source_ref'
            HAVING pg_catalog.count(DISTINCT pg_catalog.jsonb_build_array(
                       manifest_object.value -> 'citation_source_label',
                       manifest_object.value -> 'classification_ref'
                   )) <> 1
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_source_version_database_row_mismatch';
        END IF;
        IF EXISTS (
            SELECT 1
              FROM kb_catalog.source AS existing_source_identity
              JOIN LATERAL pg_catalog.jsonb_array_elements(
                  manifest_document -> 'objects'
              ) AS manifest_object(value) ON true
             WHERE existing_source_identity.space_ref <> p_space_ref
               AND existing_source_identity.source_ref
                   = (manifest_object.value ->> 'source_ref')::uuid
        ) OR EXISTS (
            SELECT 1
              FROM kb_catalog.source_version AS existing_version_identity
              JOIN LATERAL pg_catalog.jsonb_array_elements(
                  manifest_document -> 'objects'
              ) AS manifest_object(value) ON true
             WHERE existing_version_identity.space_ref <> p_space_ref
               AND existing_version_identity.source_version_ref
                   = (manifest_object.value ->> 'source_version_ref')::uuid
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_cross_space_identity_reuse';
        END IF;
        IF (
            SELECT pg_catalog.count(DISTINCT manifest_object.value ->> 'source_version_ref')
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'objects') AS manifest_object(value)
             WHERE manifest_object.value -> 'rights_basis_ref' <> 'null'::jsonb
        ) IS DISTINCT FROM pg_catalog.jsonb_array_length(
            manifest_document -> 'rights_declarations'
        )::bigint OR (
            SELECT pg_catalog.count(DISTINCT manifest_object.value ->> 'source_version_ref')
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'objects') AS manifest_object(value)
        ) IS DISTINCT FROM pg_catalog.jsonb_array_length(
            manifest_document -> 'lineage_declarations'
        )::bigint THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_source_version_governance_set_mismatch';
        END IF;
        IF (
            SELECT pg_catalog.count(DISTINCT result.value ->> 'source_object_ref')
              FROM pg_catalog.jsonb_array_elements(commit -> 'object_results') AS result(value)
        ) IS DISTINCT FROM package_row.object_count::bigint OR EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(commit -> 'object_results') AS result(value)
             WHERE pg_catalog.jsonb_typeof(result.value) IS DISTINCT FROM 'object'
                OR (
                    SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8'))
                      FROM pg_catalog.jsonb_object_keys(result.value) AS object_key(key)
                ) IS DISTINCT FROM ARRAY[
                    'canonical_document_result', 'canonical_malware_scan_result',
                    'document_parse_result', 'file_format_detection_result', 'material_results',
                    'raw_malware_scan_result', 'source_object_ref'
                ]::text[]
                OR NOT EXISTS (
                    SELECT 1
                      FROM pg_catalog.jsonb_array_elements(
                          manifest_document -> 'objects'
                      ) AS manifest_object(value)
                     WHERE manifest_object.value ->> 'source_object_ref'
                           = result.value ->> 'source_object_ref'
                )
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_object_result_set_mismatch';
        END IF;

        -- 对每个对象验证两阶段扫描和四类带自身摘要的规范字节；所有目录行均从这些
        -- 已验证对象推导，外层调用者不能另交 source/version/material 绑定字段。
        FOR object_row IN
            SELECT manifest_object.value
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'objects') AS manifest_object(value)
             ORDER BY pg_catalog.convert_to(
                 manifest_object.value ->> 'relative_path', 'UTF8'
             )
        LOOP
            SELECT result.value INTO STRICT object_result
              FROM pg_catalog.jsonb_array_elements(commit -> 'object_results') AS result(value)
             WHERE result.value ->> 'source_object_ref' = object_row ->> 'source_object_ref';
            raw_malware_scan_result_row := object_result -> 'raw_malware_scan_result';
            canonical_malware_scan_result_row := object_result -> 'canonical_malware_scan_result';
            file_format_detection_envelope := object_result -> 'file_format_detection_result';
            document_parse_envelope := object_result -> 'document_parse_result';
            canonical_document_envelope := object_result -> 'canonical_document_result';
            IF pg_catalog.jsonb_typeof(raw_malware_scan_result_row) IS DISTINCT FROM 'object'
               OR pg_catalog.jsonb_typeof(canonical_malware_scan_result_row) IS DISTINCT FROM 'object'
               OR pg_catalog.jsonb_typeof(file_format_detection_envelope) IS DISTINCT FROM 'object'
               OR pg_catalog.jsonb_typeof(document_parse_envelope) IS DISTINCT FROM 'object'
               OR pg_catalog.jsonb_typeof(canonical_document_envelope) IS DISTINCT FROM 'object'
               OR pg_catalog.jsonb_typeof(object_result -> 'material_results') IS DISTINCT FROM 'array'
               OR pg_catalog.jsonb_array_length(object_result -> 'material_results') = 0 THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_object_result_shape_invalid';
            END IF;
            FOR item IN SELECT raw_malware_scan_result_row UNION ALL SELECT canonical_malware_scan_result_row
            LOOP
                SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO actual_keys
                  FROM pg_catalog.jsonb_object_keys(item) AS object_key(key);
                IF actual_keys IS DISTINCT FROM ARRAY[
                    'input_digest', 'malware_scan_result_ref',
                    'malware_signature_operation_identity_digest', 'result_code', 'scan_stage',
                    'single_postgresql_observed_at',
                    'source_object_ref', 'state'
                ]::text[]
                   OR item ->> 'source_object_ref' <> object_row ->> 'source_object_ref'
                   OR item ->> 'state' <> 'clean'
                   OR pg_catalog.jsonb_typeof(item -> 'result_code') <> 'null'
                   OR item ->> 'malware_signature_operation_identity_digest'
                      !~ '^sha256:[0-9a-f]{64}$'
                   OR item ->> 'input_digest' !~ '^sha256:[0-9a-f]{64}$'
                   OR pg_catalog.jsonb_typeof(item -> 'single_postgresql_observed_at')
                      IS DISTINCT FROM 'string'
                   OR item ->> 'single_postgresql_observed_at'
                      !~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z$' THEN
                    RAISE EXCEPTION USING MESSAGE = 'import_package_malware_scan_result_invalid';
                END IF;
                IF NOT pg_catalog.pg_input_is_valid(
                    item ->> 'single_postgresql_observed_at',
                    'pg_catalog.timestamptz'
                ) THEN
                    RAISE EXCEPTION USING MESSAGE = 'import_package_malware_scan_result_invalid';
                END IF;
                IF pg_catalog.to_char(
                    pg_catalog.timezone(
                        'UTC', (item ->> 'single_postgresql_observed_at')::timestamptz
                    ),
                    'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'
                ) IS DISTINCT FROM item ->> 'single_postgresql_observed_at' THEN
                    RAISE EXCEPTION USING MESSAGE = 'import_package_malware_scan_result_invalid';
                END IF;
            END LOOP;
            IF raw_malware_scan_result_row ->> 'scan_stage' <> 'raw'
               OR raw_malware_scan_result_row ->> 'input_digest' <> object_row ->> 'sha256'
               OR canonical_malware_scan_result_row ->> 'scan_stage' <> 'canonical' THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_malware_scan_stage_binding_invalid';
            END IF;
            FOR item IN
                SELECT file_format_detection_envelope
                UNION ALL SELECT document_parse_envelope
                UNION ALL SELECT canonical_document_envelope
            LOOP
                SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO actual_keys
                  FROM pg_catalog.jsonb_object_keys(item) AS object_key(key);
                IF actual_keys IS DISTINCT FROM ARRAY[
                    'digest_input_canonical_bytes_hex', 'full_canonical_bytes_hex'
                ]::text[]
                   OR item ->> 'full_canonical_bytes_hex' !~ '^[0-9a-f]+$'
                   OR item ->> 'digest_input_canonical_bytes_hex' !~ '^[0-9a-f]+$'
                   OR pg_catalog.length(item ->> 'full_canonical_bytes_hex') % 2 <> 0
                   OR pg_catalog.length(item ->> 'digest_input_canonical_bytes_hex') % 2 <> 0 THEN
                    RAISE EXCEPTION USING MESSAGE = 'import_package_result_envelope_invalid';
                END IF;
            END LOOP;
            BEGIN
                file_format_detection_bytes := pg_catalog.decode(
                    file_format_detection_envelope ->> 'full_canonical_bytes_hex', 'hex'
                );
                file_format_detection_digest_input_bytes := pg_catalog.decode(
                    file_format_detection_envelope ->> 'digest_input_canonical_bytes_hex', 'hex'
                );
                file_format_detection_result := pg_catalog.convert_from(file_format_detection_bytes, 'UTF8')::jsonb;
                file_format_detection_digest_input := pg_catalog.convert_from(
                    file_format_detection_digest_input_bytes, 'UTF8'
                )::jsonb;
            EXCEPTION WHEN OTHERS THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_file_format_detection_bytes_invalid';
            END;
            IF file_format_detection_digest_input ? 'file_format_detection_result_digest'
               OR file_format_detection_result IS DISTINCT FROM file_format_detection_digest_input
                  || pg_catalog.jsonb_build_object(
                      'file_format_detection_result_digest',
                          file_format_detection_result ->> 'file_format_detection_result_digest'
                  )
               OR file_format_detection_result ->> 'file_format_detection_result_digest'
                  !~ '^sha256:[0-9a-f]{64}$'
               OR pg_catalog.sha256(file_format_detection_digest_input_bytes) IS DISTINCT FROM pg_catalog.decode(
                   pg_catalog.substring(
                       file_format_detection_result ->> 'file_format_detection_result_digest', 8
                   ), 'hex'
               ) THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_format_digest_mismatch';
            END IF;
            SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO actual_keys
              FROM pg_catalog.jsonb_object_keys(file_format_detection_result) AS object_key(key);
            IF actual_keys IS DISTINCT FROM ARRAY[
                'classified_at', 'classifier_identity', 'container_inventory_digest',
                'declared_media_type', 'detected_format', 'detected_media_type',
                'file_format_detection_result_digest', 'file_format_detection_result_ref',
                'finding_codes', 'package_ref', 'probe_inventory_digest', 'reason',
                'source_byte_digest', 'source_object_ref', 'status'
            ]::text[]
               OR file_format_detection_result ->> 'package_ref' <> p_import_package_ref::text
               OR file_format_detection_result ->> 'source_object_ref' <> object_row ->> 'source_object_ref'
               OR file_format_detection_result ->> 'source_byte_digest' <> object_row ->> 'sha256'
               OR file_format_detection_result ->> 'declared_media_type' <> object_row ->> 'media_type'
               OR file_format_detection_result ->> 'detected_media_type' <> object_row ->> 'media_type'
               OR file_format_detection_result ->> 'detected_format' <> object_row ->> 'media_type'
               OR file_format_detection_result ->> 'status' <> 'accepted'
               OR file_format_detection_result ->> 'probe_inventory_digest' !~ '^sha256:[0-9a-f]{64}$'
               OR (
                   pg_catalog.jsonb_typeof(
                       file_format_detection_result -> 'container_inventory_digest'
                   ) <> 'null'
                   AND file_format_detection_result ->> 'container_inventory_digest'
                       !~ '^sha256:[0-9a-f]{64}$'
               ) THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_file_format_detection_result_invalid';
            END IF;
            BEGIN
                document_parse_bytes := pg_catalog.decode(
                    document_parse_envelope ->> 'full_canonical_bytes_hex', 'hex'
                );
                document_parse_digest_input_bytes := pg_catalog.decode(
                    document_parse_envelope ->> 'digest_input_canonical_bytes_hex', 'hex'
                );
                document_parse_result := pg_catalog.convert_from(document_parse_bytes, 'UTF8')::jsonb;
                document_parse_digest_input := pg_catalog.convert_from(
                    document_parse_digest_input_bytes, 'UTF8'
                )::jsonb;
            EXCEPTION WHEN OTHERS THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_document_parse_bytes_invalid';
            END;
            IF document_parse_digest_input ? 'document_parse_result_digest'
               OR document_parse_result IS DISTINCT FROM document_parse_digest_input
                  || pg_catalog.jsonb_build_object(
                      'document_parse_result_digest',
                          document_parse_result ->> 'document_parse_result_digest'
                  )
               OR document_parse_result ->> 'document_parse_result_digest' !~ '^sha256:[0-9a-f]{64}$'
               OR pg_catalog.sha256(document_parse_digest_input_bytes) IS DISTINCT FROM pg_catalog.decode(
                   pg_catalog.substring(document_parse_result ->> 'document_parse_result_digest', 8), 'hex'
               ) THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_parse_digest_mismatch';
            END IF;
            SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO actual_keys
              FROM pg_catalog.jsonb_object_keys(document_parse_result) AS object_key(key);
            IF actual_keys IS DISTINCT FROM ARRAY[
                'block_counts', 'completed_at', 'degradation_codes',
                'document_parse_result_digest', 'document_parse_result_ref',
                'input_inventory_digest', 'locator_reconstruction_count', 'media_counts', 'ocr_status',
                'output_inventory_digest', 'package_ref', 'page_counts', 'parser_identity',
                'parser_policy_digest', 'part_counts',
                'resource_usage', 'schema_version', 'source_object_ref', 'status',
                'table_counts', 'termination_reason'
            ]::text[]
               OR (document_parse_result ->> 'schema_version')::integer IS DISTINCT FROM 1
               OR document_parse_result ->> 'package_ref' <> p_import_package_ref::text
               OR document_parse_result ->> 'source_object_ref' <> object_row ->> 'source_object_ref'
               OR document_parse_result ->> 'status' IS DISTINCT FROM (CASE
                  WHEN (document_parse_result #>> '{media_counts,skipped}')::bigint > 0
                  THEN 'complete_with_known_limitations' ELSE 'complete' END)
               OR NOT COALESCE(CASE
                  WHEN (document_parse_result #>> '{media_counts,parsed}')::bigint > 0
                  THEN document_parse_result ->> 'ocr_status' = 'host_recognized'
                  WHEN (document_parse_result #>> '{media_counts,skipped}')::bigint > 0
                  THEN document_parse_result ->> 'ocr_status' IN ('disabled','host_partial')
                  ELSE document_parse_result ->> 'ocr_status' = 'disabled' END,false)
               OR document_parse_result ->> 'input_inventory_digest' !~ '^sha256:[0-9a-f]{64}$'
               OR document_parse_result ->> 'output_inventory_digest' !~ '^sha256:[0-9a-f]{64}$'
               OR document_parse_result ->> 'parser_policy_digest' !~ '^sha256:[0-9a-f]{64}$'
               OR (CASE WHEN pg_catalog.jsonb_typeof(document_parse_result->'parser_identity')='object' THEN
                    ((document_parse_result->'parser_identity') - ARRAY['artifact_digest','coverage_contract']) <> '{}'::jsonb
                    OR NOT COALESCE(document_parse_result#>>'{parser_identity,artifact_digest}' ~ '^sha256:[0-9a-f]{64}$',false)
                    OR document_parse_result#>>'{parser_identity,coverage_contract}' IS DISTINCT FROM 'text_and_media/v2'
                  ELSE true END)
               OR document_parse_result -> 'degradation_codes' IS DISTINCT FROM (CASE
                  WHEN (document_parse_result #>> '{media_counts,skipped}')::bigint > 0
                  THEN '["images_not_interpreted"]'::jsonb ELSE '[]'::jsonb END)
               OR (document_parse_result ->> 'locator_reconstruction_count')::bigint <> 0 THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_document_parse_result_invalid';
            END IF;
            FOR count_kind IN SELECT pg_catalog.unnest(
                ARRAY['page_counts', 'part_counts', 'block_counts', 'table_counts', 'media_counts']
            )
            LOOP
                count_row := document_parse_result -> count_kind;
                SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO actual_keys
                  FROM pg_catalog.jsonb_object_keys(count_row) AS object_key(key);
                IF actual_keys IS DISTINCT FROM ARRAY[
                    'duplicate', 'empty', 'observed', 'parsed', 'skipped', 'unreadable',
                    'unsupported'
                ]::text[]
                   OR (count_row ->> 'observed')::bigint < 0
                   OR (count_row ->> 'parsed')::bigint < 0
                   OR (count_row ->> 'skipped')::bigint < 0
                   OR (count_row ->> 'unsupported')::bigint < 0
                   OR (count_row ->> 'unreadable')::bigint < 0
                   OR (count_row ->> 'empty')::bigint < 0
                   OR (count_row ->> 'duplicate')::bigint < 0
                   OR (count_row ->> 'observed')::bigint <> (
                       (count_row ->> 'parsed')::bigint + (count_row ->> 'skipped')::bigint
                       + (count_row ->> 'unsupported')::bigint
                       + (count_row ->> 'unreadable')::bigint
                       + (count_row ->> 'empty')::bigint + (count_row ->> 'duplicate')::bigint
                   )
                   OR (count_kind <> 'media_counts' AND (count_row ->> 'skipped')::bigint <> 0)
                   OR (count_kind='media_counts' AND ((count_row->>'empty')::bigint <> 0 OR (count_row->>'duplicate')::bigint <> 0))
                   OR (count_row ->> 'unsupported')::bigint <> 0
                   OR (count_row ->> 'unreadable')::bigint <> 0 THEN
                    RAISE EXCEPTION USING MESSAGE = 'import_package_parse_count_invalid';
                END IF;
            END LOOP;
            SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO actual_keys
              FROM pg_catalog.jsonb_object_keys(document_parse_result -> 'resource_usage') AS object_key(key);
            IF actual_keys IS DISTINCT FROM ARRAY[
                'cpu_time_ms', 'elapsed_ms', 'output_bytes', 'peak_rss_bytes', 'peak_temp_bytes'
            ]::text[]
               OR (document_parse_result -> 'resource_usage' ->> 'cpu_time_ms')::bigint < 0
               OR (document_parse_result -> 'resource_usage' ->> 'elapsed_ms')::bigint < 0
               OR (document_parse_result -> 'resource_usage' ->> 'output_bytes')::bigint < 0
               OR (document_parse_result -> 'resource_usage' ->> 'peak_rss_bytes')::bigint < 0
               OR (document_parse_result -> 'resource_usage' ->> 'peak_temp_bytes')::bigint < 0
               OR (document_parse_result -> 'resource_usage' ->> 'elapsed_ms')::bigint > 600000
               OR (document_parse_result -> 'resource_usage' ->> 'output_bytes')::bigint > 524288000
               OR (document_parse_result -> 'resource_usage' ->> 'peak_rss_bytes')::bigint > 8589934592
               OR (document_parse_result -> 'resource_usage' ->> 'peak_temp_bytes')::bigint > 2147483648 THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_parse_resource_usage_invalid';
            END IF;
            BEGIN
                canonical_document_bytes := pg_catalog.decode(
                    canonical_document_envelope ->> 'full_canonical_bytes_hex', 'hex'
                );
                canonical_document_digest_input_bytes := pg_catalog.decode(
                    canonical_document_envelope ->> 'digest_input_canonical_bytes_hex', 'hex'
                );
                canonical_document_result := pg_catalog.convert_from(
                    canonical_document_bytes, 'UTF8'
                )::jsonb;
                canonical_document_digest_input := pg_catalog.convert_from(
                    canonical_document_digest_input_bytes, 'UTF8'
                )::jsonb;
            EXCEPTION WHEN OTHERS THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_canonical_document_bytes_invalid';
            END;
            IF canonical_document_digest_input ? 'canonical_document_digest'
               OR canonical_document_result IS DISTINCT FROM canonical_document_digest_input
                  || pg_catalog.jsonb_build_object(
                      'canonical_document_digest',
                      canonical_document_result ->> 'canonical_document_digest'
                  )
               OR canonical_document_result ->> 'canonical_document_digest'
                  !~ '^sha256:[0-9a-f]{64}$'
               OR pg_catalog.sha256(canonical_document_digest_input_bytes) IS DISTINCT FROM pg_catalog.decode(
                   pg_catalog.substring(
                       canonical_document_result ->> 'canonical_document_digest', 8
                   ), 'hex'
               ) THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_canonical_digest_mismatch';
            END IF;
            SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO actual_keys
              FROM pg_catalog.jsonb_object_keys(canonical_document_result) AS object_key(key);
            IF actual_keys IS DISTINCT FROM ARRAY[
                'canonical_document_digest', 'canonical_document_ref', 'canonical_schema',
                'canonical_text_bytes', 'canonical_text_digest', 'content_safety_result_digest',
                'document_parse_result_digest', 'locator_map_digest', 'source_byte_digest',
                'source_object_ref', 'structure_digest'
            ]::text[]
               OR canonical_document_result ->> 'source_object_ref' <> object_row ->> 'source_object_ref'
               OR canonical_document_result ->> 'source_byte_digest' <> object_row ->> 'sha256'
               OR canonical_document_result ->> 'document_parse_result_digest'
                  <> document_parse_result ->> 'document_parse_result_digest'
               OR canonical_document_result ->> 'canonical_text_digest' !~ '^sha256:[0-9a-f]{64}$'
               OR canonical_document_result ->> 'structure_digest' !~ '^sha256:[0-9a-f]{64}$'
               OR canonical_document_result ->> 'locator_map_digest' !~ '^sha256:[0-9a-f]{64}$'
               OR canonical_document_result ->> 'content_safety_result_digest' !~ '^sha256:[0-9a-f]{64}$'
               OR canonical_document_result ->> 'canonical_schema' = ''
               OR (canonical_document_result ->> 'canonical_text_bytes')::bigint <= 0
               OR canonical_malware_scan_result_row ->> 'input_digest'
                  <> canonical_document_result ->> 'canonical_text_digest' THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_canonical_document_result_invalid';
            END IF;
            FOR material_result_envelope IN
                SELECT material_item.value
                  FROM pg_catalog.jsonb_array_elements(
                      object_result -> 'material_results'
                  ) AS material_item(value)
            LOOP
                SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO actual_keys
                  FROM pg_catalog.jsonb_object_keys(material_result_envelope) AS object_key(key);
                IF actual_keys IS DISTINCT FROM ARRAY[
                    'digest_input_canonical_bytes_hex', 'full_canonical_bytes_hex',
                    'identifier_aliases'
                ]::text[]
                   OR pg_catalog.jsonb_typeof(
                       material_result_envelope -> 'identifier_aliases'
                   ) IS DISTINCT FROM 'array'
                   OR material_result_envelope ->> 'full_canonical_bytes_hex' !~ '^[0-9a-f]+$'
                   OR material_result_envelope ->> 'digest_input_canonical_bytes_hex'
                      !~ '^[0-9a-f]+$' THEN
                    RAISE EXCEPTION USING MESSAGE = 'import_package_material_result_envelope_invalid';
                END IF;
                BEGIN
                    material_result_bytes := pg_catalog.decode(
                        material_result_envelope ->> 'full_canonical_bytes_hex', 'hex'
                    );
                    material_digest_input_bytes := pg_catalog.decode(
                        material_result_envelope ->> 'digest_input_canonical_bytes_hex', 'hex'
                    );
                    material_result := pg_catalog.convert_from(
                        material_result_bytes, 'UTF8'
                    )::jsonb;
                    material_digest_input := pg_catalog.convert_from(
                        material_digest_input_bytes, 'UTF8'
                    )::jsonb;
                EXCEPTION WHEN OTHERS THEN
                    RAISE EXCEPTION USING MESSAGE = 'import_package_material_result_bytes_invalid';
                END;
                IF material_digest_input ? 'material_digest'
                   OR material_result IS DISTINCT FROM material_digest_input
                      || pg_catalog.jsonb_build_object(
                          'material_digest', material_result ->> 'material_digest'
                      )
                   OR material_result ->> 'material_digest' !~ '^sha256:[0-9a-f]{64}$'
                   OR pg_catalog.sha256(material_digest_input_bytes) IS DISTINCT FROM pg_catalog.decode(
                       pg_catalog.substring(material_result ->> 'material_digest', 8),
                       'hex'
                   ) THEN
                    RAISE EXCEPTION USING MESSAGE = 'import_package_material_digest_mismatch';
                END IF;
                SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO actual_keys
                  FROM pg_catalog.jsonb_object_keys(material_result) AS object_key(key);
                IF actual_keys IS DISTINCT FROM ARRAY[
                    'acl_policy_ref', 'business_effective_at', 'business_timezone',
                    'canonical_document_ref', 'classification_ref', 'content_digest',
                    'material_digest', 'material_kind', 'material_ref', 'parent_locator',
                    'source_version_ref'
                ]::text[]
                   OR material_result ->> 'canonical_document_ref'
                      <> canonical_document_result ->> 'canonical_document_ref'
                   OR material_result ->> 'source_version_ref'
                      <> object_row ->> 'source_version_ref'
                   OR material_result ->> 'classification_ref'
                      <> object_row ->> 'classification_ref'
                   OR material_result ->> 'acl_policy_ref'
                      <> object_row ->> 'acl_policy_ref'
                   OR material_result -> 'business_effective_at'
                      IS DISTINCT FROM object_row -> 'business_effective_at'
                   OR material_result ->> 'business_timezone'
                      <> object_row ->> 'business_timezone'
                   OR material_result ->> 'material_kind' NOT IN ('prose', 'table')
                   OR material_result ->> 'content_digest' !~ '^sha256:[0-9a-f]{64}$'
                   OR pg_catalog.jsonb_typeof(material_result -> 'parent_locator')
                      IS DISTINCT FROM 'object' THEN
                    RAISE EXCEPTION USING MESSAGE = 'import_package_material_result_invalid';
                END IF;
                IF EXISTS (
                    SELECT 1
                      FROM pg_catalog.jsonb_array_elements(
                          material_result_envelope -> 'identifier_aliases'
                      ) AS alias(value)
                     WHERE pg_catalog.jsonb_typeof(alias.value) IS DISTINCT FROM 'object'
                        OR (
                            SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8'))
                              FROM pg_catalog.jsonb_object_keys(alias.value) AS object_key(key)
                        ) IS DISTINCT FROM ARRAY[
                            'alias_ref', 'extraction_rule_ref', 'identifier_type',
                            'normalized_value'
                        ]::text[]
                ) THEN
                    RAISE EXCEPTION USING MESSAGE = 'import_package_identifier_alias_result_invalid';
                END IF;
            END LOOP;
        END LOOP;
        -- 只有所有 material envelope 完成受控解码后才读取内部标识；这一处同时覆盖
        -- 单对象和跨对象重复，避免从 envelope 外层读取不存在的 material_ref。
        IF EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(commit -> 'object_results') AS result(value)
              CROSS JOIN LATERAL pg_catalog.jsonb_array_elements(
                  result.value -> 'material_results'
              ) AS material_item(value)
             GROUP BY (
                 pg_catalog.convert_from(
                     pg_catalog.decode(
                         material_item.value ->> 'full_canonical_bytes_hex', 'hex'
                     ), 'UTF8'
                 )::jsonb ->> 'material_ref'
             )
            HAVING pg_catalog.count(*) <> 1
        ) OR EXISTS (
            SELECT 1
              FROM pg_catalog.jsonb_array_elements(commit -> 'object_results') AS result(value)
              CROSS JOIN LATERAL pg_catalog.jsonb_array_elements(
                  result.value -> 'material_results'
              ) AS material_item(value)
              CROSS JOIN LATERAL pg_catalog.jsonb_array_elements(
                  material_item.value -> 'identifier_aliases'
              ) AS alias(value)
             GROUP BY alias.value ->> 'alias_ref'
            HAVING pg_catalog.count(*) <> 1
        ) THEN
            RAISE EXCEPTION USING MESSAGE = 'import_package_nested_identity_duplicate';
        END IF;

        -- 锁定每个既有来源并验证整条追加链；递归覆盖数必须等于包内版本数，因而
        -- 分叉、环、断链、多个根和多个头部都在任何 INSERT 前失败。
        FOR current_source_ref IN
            SELECT DISTINCT (manifest_object.value ->> 'source_ref')::uuid
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'objects') AS manifest_object(value)
             ORDER BY (manifest_object.value ->> 'source_ref')::uuid
        LOOP
            SELECT source.* INTO existing_source
              FROM kb_catalog.source AS source
             WHERE source.space_ref = p_space_ref
               AND source.source_ref = current_source_ref
             FOR UPDATE;
            IF FOUND THEN
                IF existing_source.access_state <> 'readable'
                   OR existing_source.source_label IS DISTINCT FROM (
                       SELECT manifest_object.value ->> 'citation_source_label'
                         FROM pg_catalog.jsonb_array_elements(
                             manifest_document -> 'objects'
                         ) AS manifest_object(value)
                        WHERE (manifest_object.value ->> 'source_ref')::uuid = current_source_ref
                        LIMIT 1
                   )
                   OR existing_source.classification IS DISTINCT FROM (
                       SELECT manifest_object.value ->> 'classification_ref'
                         FROM pg_catalog.jsonb_array_elements(
                             manifest_document -> 'objects'
                         ) AS manifest_object(value)
                        WHERE (manifest_object.value ->> 'source_ref')::uuid = current_source_ref
                        LIMIT 1
                   ) THEN
                    RAISE EXCEPTION USING MESSAGE = 'import_package_existing_source_state_conflict';
                END IF;
            END IF;
            -- 同字节补建单独绑定当前头版本、整套原件和当前权限。只有实际补全像素覆盖才能推进头指针。
            IF EXISTS (SELECT 1 FROM pg_catalog.jsonb_array_elements(manifest_document->'lineage_declarations') l
                       WHERE l->>'relation_kind'='reparses') THEN
                IF pg_catalog.jsonb_array_length(manifest_document->'lineage_declarations') <> 1
                   OR existing_source.current_source_version_ref IS DISTINCT FROM
                      (manifest_document#>>'{lineage_declarations,0,previous_source_version_ref}')::uuid
                   OR NOT EXISTS (
                       SELECT 1 FROM kb_catalog.source_version v
                       JOIN kb_catalog.import_package p ON (p.space_ref,p.import_package_ref)=(v.space_ref,v.import_package_ref)
                       CROSS JOIN LATERAL (SELECT pg_catalog.convert_from(p.manifest_canonical_bytes,'UTF8')::jsonb AS doc) orig
                       WHERE (v.space_ref,v.source_version_ref)=(p_space_ref,existing_source.current_source_version_ref)
                         AND orig.doc->'producer_ref'=manifest_document->'producer_ref'
                         AND orig.doc->'producer_identity_source'=manifest_document->'producer_identity_source'
                         AND COALESCE(v.rights_basis_record,'null'::jsonb) IS NOT DISTINCT FROM
                             COALESCE(manifest_document#>'{rights_bases,0}','null'::jsonb)
                         AND (v.rights_declaration_record - ARRAY['source_version_ref','declaration_ref']) IS NOT DISTINCT FROM
                             ((manifest_document#>'{rights_declarations,0}') - ARRAY['source_version_ref','declaration_ref'])
                         AND (SELECT pg_catalog.jsonb_agg(x - ARRAY['source_version_ref','source_object_ref',
                                   'source_lineage_ref','citation_version_label','rights_basis_ref'] ORDER BY x->>'relative_path')
                              FROM pg_catalog.jsonb_array_elements(orig.doc->'objects') x
                              WHERE x->>'source_version_ref'=v.source_version_ref::text) =
                             (SELECT pg_catalog.jsonb_agg(x - ARRAY['source_version_ref','source_object_ref',
                                   'source_lineage_ref','citation_version_label','rights_basis_ref'] ORDER BY x->>'relative_path')
                              FROM pg_catalog.jsonb_array_elements(manifest_document->'objects') x)
                   ) OR EXISTS (
                       SELECT 1 FROM kb_catalog.source_object o
                       JOIN LATERAL (SELECT x FROM pg_catalog.jsonb_array_elements(manifest_document->'objects') x
                                     WHERE x->>'relative_path'=o.relative_path) incoming ON true
                       WHERE (o.space_ref,o.source_version_ref)=(p_space_ref,existing_source.current_source_version_ref)
                         AND (o.directory_acl_policy_ref,o.directory_acl_policy_version) IS DISTINCT FROM
                             (COALESCE(existing_source.assigned_acl_policy_ref,(incoming.x->>'acl_policy_ref')::uuid),
                              COALESCE(existing_source.assigned_acl_policy_version,(incoming.x->>'acl_policy_version')::bigint))
                   ) OR EXISTS (
                       SELECT 1 FROM kb_catalog.material m
                       JOIN kb_catalog.material_acl_binding acl USING(space_ref,material_ref)
                       JOIN kb_catalog.canonical_document cd ON (cd.space_ref,cd.canonical_document_ref)=(m.space_ref,m.canonical_document_ref)
                       JOIN kb_catalog.document_parse_result dp ON (dp.space_ref,dp.document_parse_result_ref)=(cd.space_ref,cd.document_parse_result_ref)
                       JOIN kb_catalog.source_object o ON (o.space_ref,o.source_object_ref)=(dp.space_ref,dp.source_object_ref)
                       WHERE (m.space_ref,m.source_version_ref)=(p_space_ref,existing_source.current_source_version_ref)
                         AND (acl.acl_policy_ref,acl.acl_policy_version) IS DISTINCT FROM
                             (o.directory_acl_policy_ref,o.directory_acl_policy_version)
                   ) THEN
                    RAISE EXCEPTION USING MESSAGE='visual_backfill_source_changed';
                END IF;
                IF NOT EXISTS (
                       SELECT 1 FROM kb_catalog.document_parse_result dp JOIN kb_catalog.source_object o USING(space_ref,source_object_ref)
                       WHERE (o.space_ref,o.source_version_ref)=(p_space_ref,existing_source.current_source_version_ref)
                         AND (dp.parser_identity->>'coverage_contract' IS DISTINCT FROM 'text_and_media/v2'
                           OR COALESCE((dp.structure_counts#>>'{media_counts,skipped}')::bigint,0)>0)
                   ) OR EXISTS (
                       SELECT 1 FROM pg_catalog.jsonb_array_elements(commit->'object_results') r
                       JOIN pg_catalog.jsonb_array_elements(manifest_document->'objects') incoming
                         ON incoming->>'source_object_ref'=r->>'source_object_ref'
                       JOIN kb_catalog.source_object o ON (o.space_ref,o.source_version_ref,o.relative_path)=
                           (p_space_ref,existing_source.current_source_version_ref,incoming->>'relative_path')
                       JOIN kb_catalog.document_parse_result prior USING (space_ref,source_object_ref)
                       CROSS JOIN LATERAL (SELECT pg_catalog.convert_from(pg_catalog.decode(
                           r#>>'{document_parse_result,full_canonical_bytes_hex}','hex'),'UTF8')::jsonb AS value) dp
                       WHERE dp.value->>'status' IS DISTINCT FROM 'complete'
                          OR ((prior.structure_counts#>>'{media_counts,observed}')::bigint>0
                              AND (dp.value#>>'{media_counts,parsed}')::bigint=0)
                   ) THEN
                    RAISE EXCEPTION USING MESSAGE='visual_backfill_coverage_incomplete';
                END IF;
            ELSIF existing_source.source_ref IS NOT NULL AND EXISTS (
                SELECT 1
                  FROM pg_catalog.jsonb_array_elements(manifest_document -> 'objects') AS incoming(value)
                  JOIN kb_catalog.source_version AS version
                    ON version.space_ref=p_space_ref AND version.source_ref=current_source_ref
                  JOIN kb_catalog.source_object AS original
                    ON (original.space_ref,original.source_version_ref)=(version.space_ref,version.source_version_ref)
                   AND original.object_digest=pg_catalog.decode(pg_catalog.substr(incoming.value->>'sha256',8),'hex')
                 WHERE (incoming.value->>'source_ref')::uuid=current_source_ref
                   AND incoming.value->'rights_basis_ref'='null'::jsonb
            ) THEN
                RAISE EXCEPTION USING MESSAGE = 'import_content_already_exists';
            END IF;
            SELECT pg_catalog.count(DISTINCT manifest_object.value ->> 'source_version_ref')
              INTO source_version_count
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'objects') AS manifest_object(value)
             WHERE (manifest_object.value ->> 'source_ref')::uuid = current_source_ref;
            IF source_version_count NOT BETWEEN 1 AND 1000 THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_source_version_count_invalid';
            END IF;
            WITH RECURSIVE package_lineage AS (
                SELECT (lineage.value ->> 'source_version_ref')::uuid AS version_ref,
                       CASE WHEN pg_catalog.jsonb_typeof(
                                     lineage.value -> 'previous_source_version_ref'
                                 ) = 'null'
                            THEN NULL
                            ELSE (lineage.value ->> 'previous_source_version_ref')::uuid
                       END AS previous_version_ref,
                       lineage.value ->> 'relation_kind' AS relation_kind
                  FROM pg_catalog.jsonb_array_elements(
                      manifest_document -> 'lineage_declarations'
                  ) AS lineage(value)
                 WHERE EXISTS (
                     SELECT 1
                       FROM pg_catalog.jsonb_array_elements(
                           manifest_document -> 'objects'
                       ) AS manifest_object(value)
                      WHERE (manifest_object.value ->> 'source_ref')::uuid = current_source_ref
                        AND manifest_object.value ->> 'source_version_ref'
                            = lineage.value ->> 'source_version_ref'
                 )
            ), walk(version_ref) AS (
                SELECT lineage.version_ref
                  FROM package_lineage AS lineage
                 WHERE (
                     existing_source.source_ref IS NULL
                     AND lineage.previous_version_ref IS NULL
                     AND lineage.relation_kind = 'initial'
                 ) OR (
                     existing_source.source_ref IS NOT NULL
                     AND lineage.previous_version_ref = existing_source.current_source_version_ref
                     AND lineage.relation_kind <> 'initial'
                 )
                UNION
                SELECT child.version_ref
                  FROM package_lineage AS child
                  JOIN walk AS parent ON child.previous_version_ref = parent.version_ref
            )
            SELECT pg_catalog.count(*) INTO reached_source_version_count FROM walk;
            IF reached_source_version_count IS DISTINCT FROM source_version_count
               OR (
                   SELECT pg_catalog.count(*)
                     FROM (
                         SELECT lineage.previous_version_ref
                           FROM (
                               SELECT CASE WHEN pg_catalog.jsonb_typeof(
                                                    declaration.value -> 'previous_source_version_ref'
                                                ) = 'null'
                                           THEN NULL
                                           ELSE (
                                               declaration.value ->> 'previous_source_version_ref'
                                           )::uuid
                                      END AS previous_version_ref
                                 FROM pg_catalog.jsonb_array_elements(
                                     manifest_document -> 'lineage_declarations'
                                 ) AS declaration(value)
                                WHERE EXISTS (
                                    SELECT 1
                                      FROM pg_catalog.jsonb_array_elements(
                                          manifest_document -> 'objects'
                                      ) AS manifest_object(value)
                                     WHERE (manifest_object.value ->> 'source_ref')::uuid
                                           = current_source_ref
                                       AND manifest_object.value ->> 'source_version_ref'
                                           = declaration.value ->> 'source_version_ref'
                                )
                           ) AS lineage
                          GROUP BY lineage.previous_version_ref
                         HAVING pg_catalog.count(*) > 1
                     ) AS branch
               ) <> 0 THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_source_append_chain_invalid';
            END IF;
            SELECT (manifest_object.value ->> 'source_version_ref')::uuid
              INTO final_source_version_ref
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'objects') AS manifest_object(value)
             WHERE (manifest_object.value ->> 'source_ref')::uuid = current_source_ref
               AND NOT EXISTS (
                   SELECT 1
                     FROM pg_catalog.jsonb_array_elements(
                         manifest_document -> 'lineage_declarations'
                     ) AS child(value)
                    WHERE child.value ->> 'previous_source_version_ref'
                          = manifest_object.value ->> 'source_version_ref'
               )
             GROUP BY manifest_object.value ->> 'source_version_ref';
            IF NOT FOUND THEN
                RAISE EXCEPTION USING MESSAGE = 'import_package_source_final_head_missing';
            END IF;
            IF existing_source.source_ref IS NULL THEN
                INSERT INTO kb_catalog.source (
                    space_ref, source_ref, source_label, classification, access_state,
                    current_source_version_ref, created_operation_ref, owner_identity_source, owner_ref
                )
                SELECT p_space_ref, current_source_ref,
                       manifest_object.value ->> 'citation_source_label',
                       manifest_object.value ->> 'classification_ref', 'readable',
                       final_source_version_ref, p_operation_ref, package_row.producer_identity_source,
                       package_row.producer_ref
                  FROM pg_catalog.jsonb_array_elements(
                      manifest_document -> 'objects'
                  ) AS manifest_object(value)
                 WHERE (manifest_object.value ->> 'source_ref')::uuid = current_source_ref
                 LIMIT 1;
            END IF;
        END LOOP;

        -- 既有来源已锁定、新来源已登记；每包一次核验，不能按来源反复扫描整份清单。
        PERFORM kb_catalog.require_import_source_ownership_v1(
            p_space_ref,manifest_document,server_audience_kind,NULLIF(commit->'_server_authority','null'::jsonb));
        FOR current_source_version_ref IN
            SELECT DISTINCT (manifest_object.value ->> 'source_version_ref')::uuid
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'objects') AS manifest_object(value)
             ORDER BY (manifest_object.value ->> 'source_version_ref')::uuid
        LOOP
            SELECT manifest_object.value INTO STRICT object_row
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'objects') AS manifest_object(value)
             WHERE (manifest_object.value ->> 'source_version_ref')::uuid
                   = current_source_version_ref
             LIMIT 1;
            SELECT declaration.value INTO declaration_row
              FROM pg_catalog.jsonb_array_elements(
                  manifest_document -> 'rights_declarations'
              ) AS declaration(value)
             WHERE declaration.value ->> 'source_version_ref' = current_source_version_ref::text;
            SELECT lineage.value INTO STRICT lineage_row
              FROM pg_catalog.jsonb_array_elements(
                  manifest_document -> 'lineage_declarations'
              ) AS lineage(value)
             WHERE lineage.value ->> 'source_version_ref' = current_source_version_ref::text;
            SELECT basis.value INTO basis_row
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'rights_bases') AS basis(value)
             WHERE basis.value ->> 'basis_ref' = object_row ->> 'rights_basis_ref';
            INSERT INTO kb_catalog.source_version (
                space_ref, source_version_ref, source_ref, import_package_ref, version_label,
                rights_basis_ref, rights_declaration_ref, source_lineage_ref, rights_expires_at,
                business_as_of, source_version_digest, rights_basis_record, rights_declaration_record
            ) VALUES (
                p_space_ref, current_source_version_ref, (object_row ->> 'source_ref')::uuid,
                p_import_package_ref, object_row ->> 'citation_version_label',
                (basis_row ->> 'basis_ref')::uuid,
                (declaration_row ->> 'declaration_ref')::uuid,
                (lineage_row ->> 'source_lineage_ref')::uuid,
                (declaration_row ->> 'rights_expires_at')::timestamptz,
                CASE WHEN pg_catalog.jsonb_typeof(object_row -> 'business_effective_at') = 'null'
                     THEN NULL ELSE (object_row ->> 'business_effective_at')::timestamptz END,
                pg_catalog.sha256(
                    pg_catalog.convert_to('kb_source_version_v1', 'UTF8')
                    || pg_catalog.uuid_send(current_source_version_ref)
                    || package_row.manifest_digest
                ), basis_row, declaration_row
            );
        END LOOP;

        FOR current_source_ref IN
            SELECT DISTINCT (manifest_object.value ->> 'source_ref')::uuid
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'objects') AS manifest_object(value)
             ORDER BY (manifest_object.value ->> 'source_ref')::uuid
        LOOP
            SELECT (manifest_object.value ->> 'source_version_ref')::uuid
              INTO STRICT final_source_version_ref
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'objects') AS manifest_object(value)
             WHERE (manifest_object.value ->> 'source_ref')::uuid = current_source_ref
               AND NOT EXISTS (
                   SELECT 1
                     FROM pg_catalog.jsonb_array_elements(
                         manifest_document -> 'lineage_declarations'
                     ) AS child(value)
                    WHERE child.value ->> 'previous_source_version_ref'
                          = manifest_object.value ->> 'source_version_ref'
               )
             GROUP BY manifest_object.value ->> 'source_version_ref';
            UPDATE kb_catalog.source AS source
               SET current_source_version_ref = final_source_version_ref
             WHERE source.space_ref = p_space_ref AND source.source_ref = current_source_ref;
        END LOOP;

        FOR object_row IN
            SELECT manifest_object.value
              FROM pg_catalog.jsonb_array_elements(manifest_document -> 'objects') AS manifest_object(value)
             ORDER BY pg_catalog.convert_to(
                 manifest_object.value ->> 'relative_path', 'UTF8'
             )
        LOOP
            SELECT result.value INTO STRICT object_result
              FROM pg_catalog.jsonb_array_elements(commit -> 'object_results') AS result(value)
             WHERE result.value ->> 'source_object_ref' = object_row ->> 'source_object_ref';
            raw_malware_scan_result_row := object_result -> 'raw_malware_scan_result';
            canonical_malware_scan_result_row := object_result -> 'canonical_malware_scan_result';
            file_format_detection_envelope := object_result -> 'file_format_detection_result';
            document_parse_envelope := object_result -> 'document_parse_result';
            canonical_document_envelope := object_result -> 'canonical_document_result';
            file_format_detection_result := pg_catalog.convert_from(
                pg_catalog.decode(file_format_detection_envelope ->> 'full_canonical_bytes_hex', 'hex'),
                'UTF8'
            )::jsonb;
            document_parse_result := pg_catalog.convert_from(
                pg_catalog.decode(document_parse_envelope ->> 'full_canonical_bytes_hex', 'hex'),
                'UTF8'
            )::jsonb;
            canonical_document_result := pg_catalog.convert_from(
                pg_catalog.decode(canonical_document_envelope ->> 'full_canonical_bytes_hex', 'hex'),
                'UTF8'
            )::jsonb;
            current_source_object_ref := (object_row ->> 'source_object_ref')::uuid;
            SELECT source.assigned_acl_policy_ref,source.assigned_acl_policy_version
              INTO assigned_policy_ref,assigned_policy_version FROM kb_catalog.source source
             WHERE source.space_ref=p_space_ref AND source.source_ref=(object_row->>'source_ref')::uuid;
            INSERT INTO kb_catalog.source_object (
                space_ref, source_object_ref, source_version_ref, relative_path, original_filename, media_type,
                size_bytes, object_digest, content_object_ref, directory_acl_policy_ref, directory_acl_policy_version
            ) VALUES (
                p_space_ref, current_source_object_ref,
                (object_row ->> 'source_version_ref')::uuid, object_row ->> 'relative_path', object_row ->> 'original_filename',
                object_row ->> 'media_type', (object_row ->> 'size_bytes')::bigint,
                pg_catalog.decode(pg_catalog.substring(object_row ->> 'sha256', 8), 'hex'),
                object_row ->> 'sha256', COALESCE(assigned_policy_ref,(object_row->>'acl_policy_ref')::uuid),
                COALESCE(assigned_policy_version,(object_row->>'acl_policy_version')::bigint)
            );

            FOR item IN SELECT raw_malware_scan_result_row UNION ALL SELECT canonical_malware_scan_result_row
            LOOP
                INSERT INTO kb_catalog.malware_scan_result (
                    space_ref, malware_scan_result_ref, source_object_ref, scan_stage,
                    scanner_identity_digest, input_digest, state, result_code, scanned_at
                ) VALUES (
                    p_space_ref, (item ->> 'malware_scan_result_ref')::uuid,
                    current_source_object_ref, item ->> 'scan_stage',
                    pg_catalog.decode(
                        pg_catalog.substring(
                            item ->> 'malware_signature_operation_identity_digest', 8
                        ), 'hex'
                    ),
                    pg_catalog.decode(
                        pg_catalog.substring(item ->> 'input_digest', 8), 'hex'
                    ),
                    item ->> 'state', NULL,
                    (item ->> 'single_postgresql_observed_at')::timestamptz
                );
            END LOOP;

            INSERT INTO kb_catalog.document_parse_result (
                space_ref, document_parse_result_ref, source_object_ref, parser_identity_digest, parser_identity,
                input_inventory_digest, output_inventory_digest, structure_counts,
                locator_rebuild_failure_count, resource_usage, termination_code, state
            ) VALUES (
                p_space_ref, (document_parse_result ->> 'document_parse_result_ref')::uuid,
                current_source_object_ref,
                pg_catalog.sha256(
                    pg_catalog.convert_to((document_parse_result -> 'parser_identity')::text, 'UTF8')
                ),
                document_parse_result -> 'parser_identity',
                pg_catalog.decode(
                    pg_catalog.substring(document_parse_result ->> 'input_inventory_digest', 8),
                    'hex'
                ),
                pg_catalog.decode(
                    pg_catalog.substring(document_parse_result ->> 'output_inventory_digest', 8),
                    'hex'
                ),
                pg_catalog.jsonb_build_object(
                    'page_counts', document_parse_result -> 'page_counts',
                    'part_counts', document_parse_result -> 'part_counts',
                    'block_counts', document_parse_result -> 'block_counts',
                    'table_counts', document_parse_result -> 'table_counts',
                    'media_counts', document_parse_result -> 'media_counts'
                ),
                (document_parse_result ->> 'locator_reconstruction_count')::integer,
                document_parse_result -> 'resource_usage', document_parse_result ->> 'termination_reason',
                document_parse_result ->> 'status'
            );

            INSERT INTO kb_catalog.canonical_document (
                space_ref, canonical_document_ref, source_version_ref, document_parse_result_ref,
                content_object_ref, canonical_digest, structural_inventory_digest, size_bytes
            ) VALUES (
                p_space_ref, (canonical_document_result ->> 'canonical_document_ref')::uuid,
                (object_row ->> 'source_version_ref')::uuid,
                (document_parse_result ->> 'document_parse_result_ref')::uuid,
                canonical_document_result ->> 'canonical_text_digest',
                pg_catalog.decode(
                    pg_catalog.substring(
                        canonical_document_result ->> 'canonical_document_digest', 8
                    ), 'hex'
                ),
                pg_catalog.decode(
                    pg_catalog.substring(canonical_document_result ->> 'structure_digest', 8),
                    'hex'
                ),
                (canonical_document_result ->> 'canonical_text_bytes')::bigint
            );

            FOR material_result_envelope IN
                SELECT material_item.value
                  FROM pg_catalog.jsonb_array_elements(
                      object_result -> 'material_results'
                  ) AS material_item(value)
            LOOP
                material_result := pg_catalog.convert_from(
                    pg_catalog.decode(
                        material_result_envelope ->> 'full_canonical_bytes_hex', 'hex'
                    ), 'UTF8'
                )::jsonb;
                current_material_ref := (material_result ->> 'material_ref')::uuid;
                INSERT INTO kb_catalog.material (
                    space_ref, material_ref, source_version_ref, canonical_document_ref,
                    material_kind, stable_locator_ref, content_digest, derivation_digest,
                    metadata
                ) VALUES (
                    p_space_ref, current_material_ref,
                    (object_row ->> 'source_version_ref')::uuid,
                    (canonical_document_result ->> 'canonical_document_ref')::uuid,
                    material_result ->> 'material_kind',
                    (material_result -> 'parent_locator')::text,
                    pg_catalog.decode(
                        pg_catalog.substring(material_result ->> 'content_digest', 8),
                        'hex'
                    ),
                    pg_catalog.decode(
                        pg_catalog.substring(material_result ->> 'material_digest', 8),
                        'hex'
                    ),
                    pg_catalog.jsonb_build_object(
                        'parent_locator', material_result -> 'parent_locator',
                        'classification_ref', material_result -> 'classification_ref',
                        'business_effective_at', material_result -> 'business_effective_at',
                        'business_timezone', material_result -> 'business_timezone'
                    )
                );
                INSERT INTO kb_catalog.material_acl_binding (
                    space_ref, material_ref, acl_policy_ref, acl_policy_version,
                    effective_access_revision, updated_operation_ref
                ) VALUES (
                    p_space_ref, current_material_ref,
                    COALESCE(assigned_policy_ref,(material_result ->> 'acl_policy_ref')::uuid),
                    COALESCE(assigned_policy_version,(object_row ->> 'acl_policy_version')::bigint),
                    current_access_revision, p_operation_ref
                );
                FOR alias_row IN
                    SELECT alias.value
                      FROM pg_catalog.jsonb_array_elements(
                          material_result_envelope -> 'identifier_aliases'
                      ) AS alias(value)
                LOOP
                    INSERT INTO kb_catalog.identifier_alias (
                        space_ref, alias_ref, source_version_ref, material_ref,
                        identifier_type, normalized_value, extraction_rule_ref
                    ) VALUES (
                        p_space_ref, (alias_row ->> 'alias_ref')::uuid,
                        (object_row ->> 'source_version_ref')::uuid, current_material_ref,
                        alias_row ->> 'identifier_type', alias_row ->> 'normalized_value',
                        alias_row ->> 'extraction_rule_ref'
                    );
                END LOOP;
            END LOOP;
        END LOOP;

        SELECT pg_catalog.jsonb_build_object(
            'schema_version', 1,
            'domain', 'kb_catalog_graph_v1',
            'manifest_digest', 'sha256:' || pg_catalog.encode(package_row.manifest_digest, 'hex'),
            'source_versions', (
                SELECT pg_catalog.jsonb_agg(
                           pg_catalog.jsonb_build_object(
                               'source_version_ref', version.source_version_ref,
                               'source_version_digest',
                                   'sha256:' || pg_catalog.encode(
                                       version.source_version_digest, 'hex'
                                   )
                           ) ORDER BY version.source_version_ref
                       )
                  FROM kb_catalog.source_version AS version
                 WHERE version.space_ref = p_space_ref
                   AND version.import_package_ref = p_import_package_ref
            ),
            'object_results', (
                SELECT pg_catalog.jsonb_agg(
                           pg_catalog.jsonb_build_object(
                               'source_object_ref', result.value ->> 'source_object_ref',
                               'raw_malware_scan_result_digest', 'sha256:' || pg_catalog.encode(
                                   pg_catalog.sha256(pg_catalog.convert_to(
                                       (result.value -> 'raw_malware_scan_result')::text, 'UTF8'
                                   )), 'hex'
                               ),
                               'file_format_detection_result_digest', pg_catalog.convert_from(
                                   pg_catalog.decode(
                                       result.value -> 'file_format_detection_result'
                                           ->> 'full_canonical_bytes_hex', 'hex'
                                   ), 'UTF8'
                               )::jsonb ->> 'file_format_detection_result_digest',
                               'document_parse_result_digest', pg_catalog.convert_from(
                                   pg_catalog.decode(
                                       result.value -> 'document_parse_result'
                                           ->> 'full_canonical_bytes_hex', 'hex'
                                   ), 'UTF8'
                               )::jsonb ->> 'document_parse_result_digest',
                               'canonical_malware_scan_result_digest', 'sha256:' || pg_catalog.encode(
                                   pg_catalog.sha256(pg_catalog.convert_to(
                                       (result.value -> 'canonical_malware_scan_result')::text, 'UTF8'
                                   )), 'hex'
                               ),
                               'canonical_document_digest', pg_catalog.convert_from(
                                   pg_catalog.decode(
                                       result.value -> 'canonical_document_result'
                                           ->> 'full_canonical_bytes_hex', 'hex'
                                   ), 'UTF8'
                               )::jsonb ->> 'canonical_document_digest',
                               'material_results', (
                                   SELECT pg_catalog.jsonb_agg(
                                              pg_catalog.jsonb_build_object(
                                                  'material_ref', material_full.value
                                                      ->> 'material_ref',
                                                  'material_digest', material_full.value
                                                      ->> 'material_digest',
                                                  'identifier_aliases', (
                                                      SELECT COALESCE(
                                                          pg_catalog.jsonb_agg(
                                                              alias.value
                                                              ORDER BY (
                                                                  alias.value ->> 'alias_ref'
                                                              )::uuid
                                                          ),
                                                          '[]'::jsonb
                                                      )
                                                        FROM pg_catalog.jsonb_array_elements(
                                                            material_item.value
                                                                -> 'identifier_aliases'
                                                        ) AS alias(value)
                                                  )
                                              ) ORDER BY (
                                                  material_full.value ->> 'material_ref'
                                              )::uuid
                                          )
                                     FROM pg_catalog.jsonb_array_elements(
                                         result.value -> 'material_results'
                                     ) AS material_item(value)
                                     CROSS JOIN LATERAL (
                                         SELECT pg_catalog.convert_from(
                                                    pg_catalog.decode(
                                                        material_item.value
                                                            ->> 'full_canonical_bytes_hex',
                                                        'hex'
                                                    ), 'UTF8'
                                                )::jsonb AS value
                                     ) AS material_full
                               )
                           ) ORDER BY (result.value ->> 'source_object_ref')::uuid
                       )
                  FROM pg_catalog.jsonb_array_elements(commit -> 'object_results') AS result(value)
            ),
            'acl_policies', (
                SELECT pg_catalog.jsonb_agg(
                           pg_catalog.jsonb_build_object(
                               'acl_policy_ref', policy.value ->> 'acl_policy_ref',
                               'policy_version', policy.value ->> 'policy_version',
                               'canonical_digest', policy.value ->> 'canonical_digest'
                           ) ORDER BY (policy.value ->> 'acl_policy_ref')::uuid,
                                      (policy.value ->> 'policy_version')::bigint
                       )
                  FROM pg_catalog.jsonb_array_elements(
                      manifest_document -> 'acl_policies'
                  ) AS policy(value)
            )
        ) INTO catalog_graph_document;
        catalog_graph_digest := pg_catalog.sha256(
            pg_catalog.convert_to(catalog_graph_document::text, 'UTF8')
        );
        UPDATE kb_catalog.import_package AS package
           SET state = 'accepted', processing_stage = NULL, processing_revision = package.processing_revision + 1,
               processing_claim_ref = NULL, processing_claim_expires_at = NULL,
               processing_last_heartbeat_at = NULL, processing_operation_ref = NULL,
               terminal_failure_codes = ARRAY[]::text[],
               finished_at = pg_catalog.clock_timestamp(), terminal_operation_ref = p_operation_ref
         WHERE package.space_ref = p_space_ref AND package.import_package_ref = p_import_package_ref;
        RETURN pg_catalog.jsonb_build_object(
            'commit_kind', 'import_package', 'space_ref', p_space_ref,
            'import_package_ref', p_import_package_ref, 'state', 'accepted',
            'catalog_graph_digest',
                'sha256:' || pg_catalog.encode(catalog_graph_digest, 'hex'),
            'source_refs', (
                SELECT pg_catalog.jsonb_agg(source_ref::text ORDER BY source_ref)
                  FROM (
                      SELECT DISTINCT (manifest_object.value ->> 'source_ref')::uuid AS source_ref
                        FROM pg_catalog.jsonb_array_elements(
                            manifest_document -> 'objects'
                        ) AS manifest_object(value)
                  ) AS sources
            ),
            'source_version_refs', (
                SELECT pg_catalog.jsonb_agg(source_version_ref::text ORDER BY source_version_ref)
                  FROM (
                      SELECT DISTINCT (
                                 manifest_object.value ->> 'source_version_ref'
                             )::uuid AS source_version_ref
                        FROM pg_catalog.jsonb_array_elements(
                            manifest_document -> 'objects'
                        ) AS manifest_object(value)
                  ) AS versions
            )
        );
    ELSIF commit_kind = 'build' THEN
        build_phase := commit ->> 'phase';
        p_attempt_ref := (commit ->> 'attempt_ref')::uuid;
        p_knowledge_version_ref := (commit ->> 'knowledge_version_ref')::uuid;

        -- 该内部字段只来自 control owner，仍逐项核材料、权利和当前性；
        -- 同空间其他未选入本次评审的来源不属于本次构建的预期材料全集。
        IF build_phase IN ('append_evidence_batch', 'request_success_revoke', 'finalize_success')
           AND (pg_catalog.jsonb_typeof(commit->'_server_source_version_refs') IS DISTINCT FROM 'array'
                OR pg_catalog.jsonb_array_length(commit->'_server_source_version_refs') = 0) THEN
            RAISE EXCEPTION USING MESSAGE = 'build_source_inventory_binding_missing';
        END IF;

        IF build_phase = 'append_evidence_batch' THEN
            SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO actual_keys
              FROM pg_catalog.jsonb_object_keys(commit) AS object_key(key);
            IF actual_keys IS DISTINCT FROM ARRAY[
                '_server_build_input_digest_hex', '_server_source_version_refs', 'attempt_ref', 'batch_canonical_bytes_hex',
                'batch_digest_hex', 'commit_kind', 'evidence_units', 'knowledge_version_ref',
                'phase', 'space_ref', 'worker_start_ref'
            ]::text[]
               OR pg_catalog.jsonb_typeof(commit -> 'evidence_units') IS DISTINCT FROM 'array' THEN
                RAISE EXCEPTION USING MESSAGE = 'build_evidence_batch_fields_invalid';
            END IF;
            BEGIN
                batch_canonical_bytes := pg_catalog.decode(
                    commit ->> 'batch_canonical_bytes_hex', 'hex'
                );
                batch_digest := pg_catalog.decode(commit ->> 'batch_digest_hex', 'hex');
                server_build_input_digest := pg_catalog.decode(
                    commit ->> '_server_build_input_digest_hex', 'hex'
                );
                batch_row_count := pg_catalog.jsonb_array_length(commit -> 'evidence_units');
            EXCEPTION
                WHEN OTHERS THEN
                    RAISE EXCEPTION USING MESSAGE = 'build_evidence_batch_encoding_invalid';
            END;
            IF batch_row_count NOT BETWEEN 1 AND 16
               OR pg_catalog.octet_length(batch_canonical_bytes) > 1048576
               OR pg_catalog.octet_length(batch_digest) IS DISTINCT FROM 32
               OR pg_catalog.octet_length(server_build_input_digest) IS DISTINCT FROM 32
               OR pg_catalog.sha256(batch_canonical_bytes) IS DISTINCT FROM batch_digest THEN
                RAISE EXCEPTION USING MESSAGE = 'build_evidence_batch_digest_or_size_invalid';
            END IF;
            BEGIN
                IF pg_catalog.convert_from(batch_canonical_bytes, 'UTF8')::jsonb
                   IS DISTINCT FROM commit -> 'evidence_units' THEN
                    RAISE EXCEPTION USING MESSAGE = 'build_evidence_batch_database_rows_mismatch';
                END IF;
            EXCEPTION
                WHEN invalid_text_representation OR untranslatable_character THEN
                    RAISE EXCEPTION USING MESSAGE = 'build_evidence_batch_canonical_bytes_invalid';
            END;

            previous_evidence_ref_bytes := NULL;
            FOR item IN
                SELECT element.value
                  FROM pg_catalog.jsonb_array_elements(commit -> 'evidence_units') AS element(value)
            LOOP
                IF pg_catalog.jsonb_typeof(item) IS DISTINCT FROM 'object' THEN
                    RAISE EXCEPTION USING MESSAGE = 'build_evidence_unit_not_object';
                END IF;
                SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO actual_keys
                  FROM pg_catalog.jsonb_object_keys(item) AS object_key(key);
                BEGIN
                    IF pg_catalog.jsonb_typeof(item -> 'content_byte_range')
                           IS DISTINCT FROM 'object'
                       OR pg_catalog.jsonb_typeof(item -> 'token_range')
                          IS DISTINCT FROM 'object' THEN
                        RAISE EXCEPTION USING MESSAGE = 'build_evidence_unit_fields_invalid';
                    END IF;
                    IF NOT actual_keys @> ARRAY[
                            'content_byte_range', 'content_digest_hex', 'content_object_ref',
                            'evidence_unit_ref', 'material_ref', 'parent_stable_locator_ref',
                            'point_write_digest_hex', 'required_relations_digest_hex', 'retrieval_input_digest_hex',
                            'stable_locator_ref', 'token_count',
                            'token_range', 'unit_identity_digest_hex', 'unit_kind', 'unit_ordinal'
                        ]::text[]
                       OR NOT actual_keys <@ ARRAY[
                            'content_byte_range', 'content_digest_hex', 'content_object_ref',
                            'evidence_unit_ref', 'material_ref', 'parent_stable_locator_ref',
                            'parent_unit_ref', 'point_write_digest_hex', 'required_relations_digest_hex',
                            'retrieval_input_digest_hex',
                            'stable_locator_ref', 'token_count', 'token_range',
                            'unit_identity_digest_hex', 'unit_kind', 'unit_ordinal'
                        ]::text[]
                       OR pg_catalog.jsonb_typeof(item -> 'content_digest_hex')
                          IS DISTINCT FROM 'string'
                       OR pg_catalog.jsonb_typeof(item -> 'content_object_ref')
                          IS DISTINCT FROM 'string'
                       OR pg_catalog.jsonb_typeof(item -> 'evidence_unit_ref')
                          IS DISTINCT FROM 'string'
                       OR pg_catalog.jsonb_typeof(item -> 'material_ref')
                          IS DISTINCT FROM 'string'
                       OR pg_catalog.jsonb_typeof(item -> 'parent_stable_locator_ref')
                          IS DISTINCT FROM 'string'
                       OR pg_catalog.jsonb_typeof(item -> 'required_relations_digest_hex')
                          IS DISTINCT FROM 'string'
                       OR pg_catalog.jsonb_typeof(item -> 'stable_locator_ref')
                          IS DISTINCT FROM 'string'
                       OR pg_catalog.jsonb_typeof(item -> 'unit_identity_digest_hex')
                          IS DISTINCT FROM 'string'
                       OR pg_catalog.jsonb_typeof(item -> 'point_write_digest_hex')
                          IS DISTINCT FROM 'string'
                       OR pg_catalog.jsonb_typeof(item -> 'retrieval_input_digest_hex')
                          IS DISTINCT FROM 'string'
                       OR pg_catalog.jsonb_typeof(item -> 'unit_kind')
                          IS DISTINCT FROM 'string'
                       OR (
                           SELECT pg_catalog.array_agg(
                                      key ORDER BY pg_catalog.convert_to(key, 'UTF8')
                                  )
                             FROM pg_catalog.jsonb_object_keys(
                                      item -> 'content_byte_range'
                                  ) AS range_key(key)
                       ) IS DISTINCT FROM ARRAY['end_byte_exclusive', 'start_byte']::text[]
                       OR (
                           SELECT pg_catalog.array_agg(
                                      key ORDER BY pg_catalog.convert_to(key, 'UTF8')
                                  )
                             FROM pg_catalog.jsonb_object_keys(
                                      item -> 'token_range'
                                  ) AS range_key(key)
                       ) IS DISTINCT FROM ARRAY[
                           'end_token_exclusive', 'start_token'
                       ]::text[]
                       OR pg_catalog.jsonb_typeof(item -> 'unit_ordinal')
                          IS DISTINCT FROM 'number'
                       OR pg_catalog.jsonb_typeof(item -> 'token_count')
                          IS DISTINCT FROM 'number'
                       OR pg_catalog.jsonb_typeof(item #> '{token_range,start_token}')
                          IS DISTINCT FROM 'number'
                       OR pg_catalog.jsonb_typeof(
                              item #> '{token_range,end_token_exclusive}'
                          ) IS DISTINCT FROM 'number'
                       OR pg_catalog.jsonb_typeof(item #> '{content_byte_range,start_byte}')
                          IS DISTINCT FROM 'number'
                       OR pg_catalog.jsonb_typeof(
                              item #> '{content_byte_range,end_byte_exclusive}'
                          ) IS DISTINCT FROM 'number'
                       OR (
                           item ? 'parent_unit_ref'
                           AND pg_catalog.jsonb_typeof(item -> 'parent_unit_ref')
                               NOT IN ('null', 'string')
                       )
                       OR NOT COALESCE(
                           item ->> 'unit_identity_digest_hex' ~ '^[0-9a-f]{64}$', false
                       )
                       OR NOT COALESCE(
                           item ->> 'content_digest_hex' ~ '^[0-9a-f]{64}$', false
                       )
                       OR NOT COALESCE(
                           item ->> 'required_relations_digest_hex' ~ '^[0-9a-f]{64}$', false
                       )
                       OR item ->> 'unit_kind' IS NULL
                       OR item ->> 'unit_kind' = ''
                       OR item ->> 'unit_kind' ~ '[[:cntrl:]]'
                       OR item ->> 'stable_locator_ref' IS NULL
                       OR item ->> 'stable_locator_ref' = ''
                       OR item ->> 'stable_locator_ref' ~ '[[:cntrl:]]'
                       OR NOT COALESCE(
                           item ->> 'point_write_digest_hex' ~ '^[0-9a-f]{64}$', false
                       )
                       OR NOT COALESCE(
                           item ->> 'retrieval_input_digest_hex' ~ '^[0-9a-f]{64}$', false
                       )
                       OR item ->> 'parent_stable_locator_ref' IS NULL
                       OR item ->> 'parent_stable_locator_ref' = ''
                       OR item ->> 'parent_stable_locator_ref' ~ '[[:cntrl:]]'
                       OR (item ->> 'unit_ordinal')::bigint < 0
                       OR (item #>> '{token_range,start_token}')::bigint < 0
                       OR (item #>> '{token_range,end_token_exclusive}')::bigint
                          <= (item #>> '{token_range,start_token}')::bigint
                       OR (item #>> '{content_byte_range,start_byte}')::bigint < 0
                       OR (item #>> '{content_byte_range,end_byte_exclusive}')::bigint
                          <= (item #>> '{content_byte_range,start_byte}')::bigint
                       OR (item ->> 'token_count')::bigint <= 0
                       OR (item ->> 'token_count')::bigint IS DISTINCT FROM
                          (item #>> '{token_range,end_token_exclusive}')::bigint
                          - (item #>> '{token_range,start_token}')::bigint
                       OR item ->> 'content_object_ref' IS DISTINCT FROM
                          'sha256:' || (item ->> 'content_digest_hex') THEN
                        RAISE EXCEPTION USING MESSAGE = 'build_evidence_unit_fields_invalid';
                    END IF;

                    IF NOT EXISTS (SELECT 1 FROM kb_catalog.material mat
                          JOIN kb_catalog.file_evidence_member m ON (m.space_ref,m.source_version_ref)=(mat.space_ref,mat.source_version_ref)
                         WHERE mat.space_ref=p_space_ref AND mat.material_ref=(item->>'material_ref')::uuid
                           AND (m.knowledge_version_ref,m.attempt_ref,m.origin_attempt_ref)=
                               (p_knowledge_version_ref,p_attempt_ref,p_attempt_ref)) THEN
                        RAISE EXCEPTION USING MESSAGE='build_evidence_file_membership_invalid';
                    END IF;
                    authoritative_required_relations_digest := pg_catalog.sha256(
                        pg_catalog.convert_to(
                            'knowledge_evidence_required_relations_v1', 'UTF8'
                        )
                        || server_build_input_digest
                        || pg_catalog.uuid_send((item ->> 'material_ref')::uuid)
                    );
                    IF pg_catalog.decode(
                           item ->> 'required_relations_digest_hex', 'hex'
                       ) IS DISTINCT FROM authoritative_required_relations_digest THEN
                        RAISE EXCEPTION USING
                            MESSAGE = 'build_evidence_unit_required_relations_digest_invalid';
                    END IF;
                    IF pg_catalog.decode(item ->> 'unit_identity_digest_hex', 'hex')
                       IS DISTINCT FROM pg_catalog.sha256(
                           pg_catalog.convert_to('knowledge_evidence_unit_identity_v3', 'UTF8')
                           || pg_catalog.uuid_send(p_knowledge_version_ref)
                           || pg_catalog.uuid_send(p_attempt_ref)
                           || pg_catalog.uuid_send((item ->> 'material_ref')::uuid)
                           || CASE
                                  WHEN item ? 'parent_unit_ref'
                                       AND pg_catalog.jsonb_typeof(item -> 'parent_unit_ref') = 'string'
                                  THEN pg_catalog.uuid_send((item ->> 'parent_unit_ref')::uuid)
                                  ELSE pg_catalog.decode(
                                      '00000000000000000000000000000000', 'hex'
                                  )
                              END
                           || pg_catalog.int8send((item ->> 'unit_ordinal')::bigint)
                           || pg_catalog.sha256(pg_catalog.convert_to(item ->> 'unit_kind', 'UTF8'))
                           || pg_catalog.sha256(
                               pg_catalog.convert_to(item ->> 'stable_locator_ref', 'UTF8')
                           )
                           || pg_catalog.sha256(
                               pg_catalog.convert_to(
                                   item ->> 'parent_stable_locator_ref', 'UTF8'
                               )
                           )
                           || pg_catalog.int8send(
                               (item #>> '{token_range,start_token}')::bigint
                           )
                           || pg_catalog.int8send(
                               (item #>> '{token_range,end_token_exclusive}')::bigint
                           )
                           || pg_catalog.int8send(
                               (item #>> '{content_byte_range,start_byte}')::bigint
                           )
                           || pg_catalog.int8send(
                               (item #>> '{content_byte_range,end_byte_exclusive}')::bigint
                           )
                           || pg_catalog.sha256(
                               pg_catalog.convert_to(item ->> 'content_object_ref', 'UTF8')
                           )
                           || pg_catalog.decode(item ->> 'content_digest_hex', 'hex')
                           || authoritative_required_relations_digest
                           || pg_catalog.int8send((item ->> 'token_count')::bigint)
                       ) THEN
                        RAISE EXCEPTION USING MESSAGE = 'build_evidence_unit_fields_invalid';
                    END IF;
                EXCEPTION
                    WHEN invalid_text_representation OR numeric_value_out_of_range THEN
                        RAISE EXCEPTION USING MESSAGE = 'build_evidence_unit_fields_invalid';
                END;
                current_evidence_ref_bytes := pg_catalog.uuid_send(
                    (item ->> 'evidence_unit_ref')::uuid
                );
                IF previous_evidence_ref_bytes IS NOT NULL
                   AND current_evidence_ref_bytes <= previous_evidence_ref_bytes THEN
                    RAISE EXCEPTION USING MESSAGE = 'build_evidence_batch_out_of_order';
                END IF;
                previous_evidence_ref_bytes := current_evidence_ref_bytes;
            END LOOP;

            -- 先按本批 UUID 取材料，再核当前来源图和冻结成员。缺少任一材料都拒绝整批。
            SELECT pg_catalog.array_agg(DISTINCT (unit.value->>'material_ref')::uuid)
              INTO batch_material_refs FROM pg_catalog.jsonb_array_elements(commit->'evidence_units') AS unit(value);
            IF EXISTS (
                WITH materials AS MATERIALIZED (
                    SELECT material_ref,source_version_ref,canonical_document_ref FROM kb_catalog.material
                     WHERE space_ref=p_space_ref AND material_ref=ANY(batch_material_refs)
                ), authorized AS MATERIALIZED (
                    SELECT material.material_ref
                      FROM materials AS material
                      JOIN kb_catalog.source_version AS version
                        ON version.space_ref=p_space_ref AND version.source_version_ref=material.source_version_ref
                      JOIN kb_catalog.canonical_document AS document
                        ON document.space_ref=p_space_ref AND document.source_version_ref=material.source_version_ref
                       AND document.canonical_document_ref=material.canonical_document_ref
                      JOIN kb_catalog.source AS source
                        ON source.space_ref=p_space_ref AND source.source_ref=version.source_ref
                       AND source.access_state='readable'
                      JOIN kb_catalog.import_package AS package
                        ON package.space_ref=p_space_ref AND package.import_package_ref=version.import_package_ref
                       AND package.state='accepted'
                      JOIN kb_catalog.resolve_source_currentness_v1(
                          p_space_ref,pg_catalog.statement_timestamp()) AS resolved
                        ON resolved.source_version_ref=version.source_version_ref
                       AND resolved.currentness='current' AND resolved.access_state='readable'
                     WHERE (commit->'_server_source_version_refs') ? version.source_version_ref::text
                )
                SELECT pg_catalog.unnest(batch_material_refs)
                EXCEPT SELECT authorized.material_ref FROM authorized
            ) THEN
                RAISE EXCEPTION USING
                    MESSAGE = 'build_evidence_material_outside_source_inventory';
            END IF;
            IF EXISTS (
                SELECT 1
                  FROM pg_catalog.jsonb_array_elements(
                           commit -> 'evidence_units'
                       ) AS submitted(value)
                  JOIN kb_catalog.material AS material
                    ON material.space_ref = p_space_ref
                   AND material.material_ref = (submitted.value ->> 'material_ref')::uuid
                 WHERE submitted.value ->> 'parent_stable_locator_ref'
                       IS DISTINCT FROM material.stable_locator_ref
            ) THEN
                RAISE EXCEPTION USING
                    MESSAGE = 'build_evidence_parent_stable_locator_mismatch';
            END IF;
            IF EXISTS (
                SELECT 1
                  FROM pg_catalog.jsonb_array_elements(
                           commit -> 'evidence_units'
                       ) AS submitted(value)
                  JOIN kb_catalog.material AS material
                    ON material.space_ref = p_space_ref
                   AND material.material_ref = (submitted.value ->> 'material_ref')::uuid
                  JOIN kb_catalog.canonical_document AS document
                    ON (
                        document.space_ref,
                        document.source_version_ref,
                        document.canonical_document_ref
                    ) = (
                        material.space_ref,
                        material.source_version_ref,
                        material.canonical_document_ref
                    )
                 WHERE (submitted.value #>> '{content_byte_range,end_byte_exclusive}')::bigint
                       > document.size_bytes
            ) THEN
                RAISE EXCEPTION USING
                    MESSAGE = 'build_evidence_unit_content_range_out_of_bounds';
            END IF;

            SELECT pg_catalog.count(*) INTO existing_batch_row_count
              FROM kb_catalog.evidence_unit AS evidence
             WHERE evidence.space_ref = p_space_ref
               AND evidence.evidence_unit_ref IN (
                   SELECT (element.value ->> 'evidence_unit_ref')::uuid
                     FROM pg_catalog.jsonb_array_elements(commit -> 'evidence_units') AS element(value)
               );
            IF existing_batch_row_count NOT IN (0, batch_row_count) THEN
                RAISE EXCEPTION USING MESSAGE = 'build_evidence_batch_partial_overlap';
            END IF;
            IF existing_batch_row_count = batch_row_count THEN
                FOR item IN
                    SELECT element.value
                      FROM pg_catalog.jsonb_array_elements(commit -> 'evidence_units') AS element(value)
                LOOP
                    SELECT evidence.* INTO existing_evidence
                      FROM kb_catalog.evidence_unit AS evidence
                     WHERE evidence.space_ref = p_space_ref
                       AND evidence.evidence_unit_ref = (item ->> 'evidence_unit_ref')::uuid;
                    IF existing_evidence.knowledge_version_ref <> p_knowledge_version_ref
                       OR existing_evidence.attempt_ref <> p_attempt_ref
                       OR existing_evidence.material_ref <> (item ->> 'material_ref')::uuid
                       OR existing_evidence.parent_unit_ref IS DISTINCT FROM (
                              CASE WHEN item ? 'parent_unit_ref'
                                   THEN (item ->> 'parent_unit_ref')::uuid
                                   ELSE NULL::uuid
                              END
                          )
                       OR existing_evidence.unit_kind <> item ->> 'unit_kind'
                       OR existing_evidence.stable_locator_ref <> item ->> 'stable_locator_ref'
                       OR existing_evidence.unit_ordinal <> (item ->> 'unit_ordinal')::bigint
                       OR existing_evidence.parent_stable_locator_ref
                          <> item ->> 'parent_stable_locator_ref'
                       OR existing_evidence.start_token
                          <> (item #>> '{token_range,start_token}')::bigint
                       OR existing_evidence.end_token_exclusive
                          <> (item #>> '{token_range,end_token_exclusive}')::bigint
                       OR existing_evidence.start_byte
                          <> (item #>> '{content_byte_range,start_byte}')::bigint
                       OR existing_evidence.end_byte_exclusive
                          <> (item #>> '{content_byte_range,end_byte_exclusive}')::bigint
                       OR existing_evidence.unit_identity_digest <> pg_catalog.decode(
                              item ->> 'unit_identity_digest_hex', 'hex'
                          )
                       OR existing_evidence.content_object_ref <> item ->> 'content_object_ref'
                       OR existing_evidence.content_digest <> pg_catalog.decode(
                              item ->> 'content_digest_hex', 'hex'
                          )
                       OR existing_evidence.required_relations_digest <> pg_catalog.decode(
                              item ->> 'required_relations_digest_hex', 'hex'
                          )
                       OR existing_evidence.retrieval_input_digest IS DISTINCT FROM pg_catalog.decode(
                              item ->> 'retrieval_input_digest_hex', 'hex'
                          )
                       OR existing_evidence.point_write_digest IS DISTINCT FROM pg_catalog.decode(
                              item ->> 'point_write_digest_hex', 'hex'
                          )
                       OR existing_evidence.token_count <> (item ->> 'token_count')::integer THEN
                        RAISE EXCEPTION USING MESSAGE = 'build_evidence_batch_digest_mismatch';
                    END IF;
                END LOOP;
                RETURN pg_catalog.jsonb_build_object(
                    'commit_kind', 'build', 'phase', build_phase, 'space_ref', p_space_ref,
                    'attempt_ref', p_attempt_ref, 'batch_digest_hex',
                    pg_catalog.encode(batch_digest, 'hex'), 'batch_replayed', true
                );
            END IF;

            IF EXISTS (
                WITH submitted AS MATERIALIZED (
                    SELECT evidence_unit_ref, material_ref, unit_ordinal, stable_locator_ref,
                           pg_catalog.decode(unit_identity_digest_hex,'hex') AS identity_digest
                      FROM pg_catalog.jsonb_to_recordset(commit->'evidence_units') AS unit(
                          evidence_unit_ref uuid, material_ref uuid, unit_ordinal bigint,
                          stable_locator_ref text, unit_identity_digest_hex text)
                )
                SELECT 1 FROM submitted AS unit WHERE EXISTS (
                    SELECT 1 FROM kb_catalog.evidence_unit AS evidence
                     WHERE evidence.space_ref=p_space_ref AND evidence.unit_identity_digest=unit.identity_digest
                       AND evidence.evidence_unit_ref<>unit.evidence_unit_ref
                ) OR EXISTS (
                    SELECT 1 FROM kb_catalog.evidence_unit AS evidence
                     WHERE (evidence.space_ref,evidence.knowledge_version_ref,evidence.attempt_ref,evidence.material_ref)
                         = (p_space_ref,p_knowledge_version_ref,p_attempt_ref,unit.material_ref)
                       AND (evidence.stable_locator_ref=unit.stable_locator_ref OR evidence.unit_ordinal=unit.unit_ordinal)
                       AND evidence.evidence_unit_ref<>unit.evidence_unit_ref
                )
            ) THEN
                RAISE EXCEPTION USING MESSAGE = 'build_evidence_cross_attempt_data';
            END IF;

            IF EXISTS (
                SELECT 1
                  FROM pg_catalog.jsonb_array_elements(
                           commit -> 'evidence_units'
                       ) AS child(value)
                  JOIN pg_catalog.jsonb_array_elements(
                           commit -> 'evidence_units'
                       ) AS parent(value)
                    ON parent.value ->> 'evidence_unit_ref'
                       = child.value ->> 'parent_unit_ref'
                 WHERE child.value ? 'parent_unit_ref'
                   AND pg_catalog.jsonb_typeof(child.value -> 'parent_unit_ref') = 'string'
                   AND parent.value ->> 'material_ref'
                       IS DISTINCT FROM child.value ->> 'material_ref'
            ) THEN
                RAISE EXCEPTION USING
                    MESSAGE = 'build_evidence_parent_missing_or_cross_attempt';
            END IF;
            IF EXISTS (
                SELECT 1
                  FROM pg_catalog.jsonb_array_elements(
                           commit -> 'evidence_units'
                       ) AS child(value)
                 WHERE child.value ? 'parent_unit_ref'
                   AND pg_catalog.jsonb_typeof(child.value -> 'parent_unit_ref') = 'string'
                   AND NOT EXISTS (
                       SELECT 1
                         FROM pg_catalog.jsonb_array_elements(
                                  commit -> 'evidence_units'
                              ) AS parent(value)
                        WHERE parent.value ->> 'evidence_unit_ref'
                              = child.value ->> 'parent_unit_ref'
                          AND parent.value ->> 'material_ref'
                              = child.value ->> 'material_ref'
                   )
                   AND NOT EXISTS (
                       SELECT 1
                         FROM kb_catalog.evidence_unit AS parent
                        WHERE parent.space_ref = p_space_ref
                          AND parent.evidence_unit_ref
                              = (child.value ->> 'parent_unit_ref')::uuid
                          AND parent.material_ref = (child.value ->> 'material_ref')::uuid
                          AND parent.knowledge_version_ref = p_knowledge_version_ref
                          AND parent.attempt_ref = p_attempt_ref
                   )
            ) THEN
                RAISE EXCEPTION USING
                    MESSAGE = 'build_evidence_parent_missing_or_cross_attempt';
            END IF;
            IF EXISTS (
                WITH RECURSIVE submitted AS (
                    SELECT (element.value ->> 'evidence_unit_ref')::uuid AS evidence_unit_ref,
                           CASE
                               WHEN element.value ? 'parent_unit_ref'
                                    AND pg_catalog.jsonb_typeof(
                                        element.value -> 'parent_unit_ref'
                                    ) = 'string'
                               THEN (element.value ->> 'parent_unit_ref')::uuid
                               ELSE NULL::uuid
                           END AS parent_unit_ref
                      FROM pg_catalog.jsonb_array_elements(
                               commit -> 'evidence_units'
                           ) AS element(value)
                ), walk(origin_ref, current_ref, path_refs, cycle_found) AS (
                    SELECT evidence.evidence_unit_ref,
                           evidence.parent_unit_ref,
                           ARRAY[evidence.evidence_unit_ref]::uuid[],
                           evidence.parent_unit_ref = evidence.evidence_unit_ref
                      FROM submitted AS evidence
                     WHERE evidence.parent_unit_ref IS NOT NULL
                    UNION ALL
                    SELECT walk.origin_ref,
                           parent.parent_unit_ref,
                           walk.path_refs || parent.evidence_unit_ref,
                           parent.evidence_unit_ref = ANY (walk.path_refs)
                      FROM walk
                      JOIN submitted AS parent
                        ON parent.evidence_unit_ref = walk.current_ref
                     WHERE NOT walk.cycle_found
                )
                SELECT 1 FROM walk WHERE walk.cycle_found
            ) THEN
                RAISE EXCEPTION USING MESSAGE = 'build_evidence_parent_cycle';
            END IF;

            FOR item IN
                SELECT element.value
                  FROM pg_catalog.jsonb_array_elements(commit -> 'evidence_units') AS element(value)
            LOOP
                INSERT INTO kb_catalog.evidence_unit (
                    space_ref, evidence_unit_ref, material_ref, parent_unit_ref, attempt_ref, unit_kind,
                    stable_locator_ref, knowledge_version_ref, unit_identity_digest,
                    content_object_ref, content_digest, token_count, unit_ordinal,
                    parent_stable_locator_ref, start_token, end_token_exclusive,
                    start_byte, end_byte_exclusive, required_relations_digest, point_write_digest,
                    retrieval_input_digest
                ) VALUES (
                    p_space_ref, (item ->> 'evidence_unit_ref')::uuid,
                    (item ->> 'material_ref')::uuid, NULL, p_attempt_ref, item ->> 'unit_kind',
                    item ->> 'stable_locator_ref', p_knowledge_version_ref,
                    pg_catalog.decode(item ->> 'unit_identity_digest_hex', 'hex'),
                    item ->> 'content_object_ref',
                    pg_catalog.decode(item ->> 'content_digest_hex', 'hex'),
                    (item ->> 'token_count')::integer,
                    (item ->> 'unit_ordinal')::bigint,
                    item ->> 'parent_stable_locator_ref',
                    (item #>> '{token_range,start_token}')::bigint,
                    (item #>> '{token_range,end_token_exclusive}')::bigint,
                    (item #>> '{content_byte_range,start_byte}')::bigint,
                    (item #>> '{content_byte_range,end_byte_exclusive}')::bigint,
                    pg_catalog.sha256(
                        pg_catalog.convert_to(
                            'knowledge_evidence_required_relations_v1', 'UTF8'
                        )
                        || server_build_input_digest
                        || pg_catalog.uuid_send((item ->> 'material_ref')::uuid)
                    ),
                    pg_catalog.decode(item ->> 'point_write_digest_hex', 'hex'),
                    pg_catalog.decode(item ->> 'retrieval_input_digest_hex', 'hex')
                );
            END LOOP;
            FOR item IN
                SELECT element.value
                  FROM pg_catalog.jsonb_array_elements(commit -> 'evidence_units') AS element(value)
                 WHERE element.value ? 'parent_unit_ref'
                   AND pg_catalog.jsonb_typeof(element.value -> 'parent_unit_ref') <> 'null'
            LOOP
                IF NOT EXISTS (
                    SELECT 1 FROM kb_catalog.evidence_unit AS parent
                     WHERE parent.space_ref = p_space_ref
                       AND parent.evidence_unit_ref = (item ->> 'parent_unit_ref')::uuid
                        AND parent.material_ref = (item ->> 'material_ref')::uuid
                        AND parent.knowledge_version_ref = p_knowledge_version_ref
                        AND parent.attempt_ref = p_attempt_ref
                ) THEN
                    RAISE EXCEPTION USING MESSAGE = 'build_evidence_parent_missing_or_cross_attempt';
                END IF;
                UPDATE kb_catalog.evidence_unit AS evidence
                   SET parent_unit_ref = (item ->> 'parent_unit_ref')::uuid
                 WHERE evidence.space_ref = p_space_ref
                    AND evidence.evidence_unit_ref = (item ->> 'evidence_unit_ref')::uuid
                    AND evidence.knowledge_version_ref = p_knowledge_version_ref
                    AND evidence.attempt_ref = p_attempt_ref;
            END LOOP;
            RETURN pg_catalog.jsonb_build_object(
                'commit_kind', 'build', 'phase', build_phase, 'space_ref', p_space_ref,
                'attempt_ref', p_attempt_ref, 'batch_digest_hex',
                pg_catalog.encode(batch_digest, 'hex'), 'batch_replayed', false,
                'row_count', batch_row_count
            );
        ELSIF build_phase = 'request_success_revoke' THEN
            SELECT pg_catalog.array_agg(
                       key ORDER BY pg_catalog.convert_to(key, 'UTF8')
                   ) INTO actual_keys
              FROM pg_catalog.jsonb_object_keys(commit) AS object_key(key);
            IF actual_keys IS DISTINCT FROM ARRAY[
                '_server_source_version_refs', 'attempt_ref', 'commit_kind', 'knowledge_version_ref',
                'non_retrievable_segments_canonical_bytes_hex', 'phase',
                'space_ref', 'worker_start_ref'
            ]::text[] THEN
                RAISE EXCEPTION USING MESSAGE = 'build_inventory_validation_fields_invalid';
            END IF;
            non_retrievable_bytes:=pg_catalog.decode(commit->>'non_retrievable_segments_canonical_bytes_hex','hex');
            non_retrievable_document:=kb_catalog.validate_non_retrievable_segments_v1(p_space_ref,non_retrievable_bytes);
            IF EXISTS (SELECT 1 FROM kb_catalog.published_file_evidence_v1 e
                        WHERE (e.space_ref,e.knowledge_version_ref,e.attempt_ref)=(p_space_ref,p_knowledge_version_ref,p_attempt_ref)
                          AND e.point_write_digest IS NULL) THEN
                RAISE EXCEPTION USING MESSAGE='build_file_receipt_missing';
            END IF;
            IF EXISTS (
                WITH resolved_currentness AS MATERIALIZED (
                    SELECT * FROM kb_catalog.resolve_source_currentness_v1(
                        p_space_ref, pg_catalog.statement_timestamp())
                ), expected_materials AS (
                    SELECT material.material_ref
                      FROM kb_catalog.material AS material
                      JOIN kb_catalog.source_version AS version
                        ON (version.space_ref, version.source_version_ref)
                         = (material.space_ref, material.source_version_ref)
                      JOIN kb_catalog.source AS source_row
                        ON (source_row.space_ref, source_row.source_ref)
                         = (version.space_ref, version.source_ref)
                       AND EXISTS (SELECT 1 FROM resolved_currentness AS resolved WHERE resolved.source_version_ref=version.source_version_ref
                          AND resolved.currentness='current' AND resolved.access_state='readable')
                       AND source_row.access_state = 'readable'
                      JOIN kb_catalog.import_package AS package
                        ON (package.space_ref, package.import_package_ref)
                         = (version.space_ref, version.import_package_ref)
                       AND package.state = 'accepted'
                     WHERE material.space_ref = p_space_ref
                       AND (commit->'_server_source_version_refs') ? version.source_version_ref::text
                ), actual_materials AS (
                    SELECT DISTINCT evidence.material_ref
                      FROM kb_catalog.published_file_evidence_v1 AS evidence
                     WHERE evidence.space_ref = p_space_ref
                       AND evidence.knowledge_version_ref = p_knowledge_version_ref
                       AND evidence.attempt_ref = p_attempt_ref
                    UNION
                    SELECT (item.value->>'material_ref')::uuid
                      FROM pg_catalog.jsonb_array_elements(non_retrievable_document->'segments') AS item(value)
                ), difference AS (
                    (SELECT material_ref FROM expected_materials
                     EXCEPT SELECT material_ref FROM actual_materials)
                    UNION ALL
                    (SELECT material_ref FROM actual_materials
                     EXCEPT SELECT material_ref FROM expected_materials)
                )
                SELECT 1 FROM difference
            ) THEN
                RAISE EXCEPTION USING
                    MESSAGE = 'build_evidence_material_inventory_incomplete';
            END IF;
            IF EXISTS (
                SELECT evidence.material_ref
                  FROM kb_catalog.published_file_evidence_v1 AS evidence
                 WHERE evidence.space_ref = p_space_ref
                   AND evidence.knowledge_version_ref = p_knowledge_version_ref
                   AND evidence.attempt_ref = p_attempt_ref
                 GROUP BY evidence.material_ref
                HAVING pg_catalog.min(evidence.unit_ordinal) <> 0
                    OR pg_catalog.max(evidence.unit_ordinal)
                       <> pg_catalog.count(*)::bigint - 1
            ) THEN
                RAISE EXCEPTION USING
                    MESSAGE = 'build_evidence_material_ordinal_incomplete';
            END IF;
            RETURN pg_catalog.jsonb_build_object(
                'commit_kind', 'build', 'phase', build_phase, 'space_ref', p_space_ref,
                'attempt_ref', p_attempt_ref, 'knowledge_version_ref', p_knowledge_version_ref,
                'inventory_complete', true
            );
        ELSIF build_phase = 'finalize_success' THEN
            SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO actual_keys
              FROM pg_catalog.jsonb_object_keys(commit) AS object_key(key);
            IF actual_keys IS DISTINCT FROM ARRAY[
                '_server_source_version_refs', 'attempt_ref', 'commit_kind', 'freshness_snapshot', 'index_finalization_record',
                'knowledge_version_ref', 'phase', 'retrieval_manifest', 'space_ref',
                'worker_start_ref'
            ]::text[] THEN
                RAISE EXCEPTION USING MESSAGE = 'build_finalize_fields_invalid';
            END IF;
            manifest_row := commit -> 'retrieval_manifest';
            freshness_row := commit -> 'freshness_snapshot';
            index_finalization_row := commit -> 'index_finalization_record';
            IF pg_catalog.jsonb_typeof(manifest_row) IS DISTINCT FROM 'object'
               OR pg_catalog.jsonb_typeof(freshness_row) IS DISTINCT FROM 'object'
               OR pg_catalog.jsonb_typeof(index_finalization_row) IS DISTINCT FROM 'object' THEN
                RAISE EXCEPTION USING MESSAGE = 'build_finalize_payload_missing';
            END IF;
            SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO actual_keys
              FROM pg_catalog.jsonb_object_keys(manifest_row) AS object_key(key);
            IF actual_keys IS DISTINCT FROM ARRAY[
                'collection_ref', 'collection_schema_digest_hex', 'evidence_unit_count',
                'index_finalization_record_digest_hex',
                'manifest_digest_hex', 'manifest_digest_input_canonical_bytes_hex',
                'non_retrievable_segments_canonical_bytes_hex',
                'point_count', 'point_evidence_inventory_digest_hex',
                'qdrant_record_inventory_digest_hex', 'retrieval_manifest_ref'
            ]::text[] THEN
                RAISE EXCEPTION USING MESSAGE = 'retrieval_manifest_fields_invalid';
            END IF;
            non_retrievable_bytes:=pg_catalog.decode(manifest_row->>'non_retrievable_segments_canonical_bytes_hex','hex');
            non_retrievable_document:=kb_catalog.validate_non_retrievable_segments_v1(p_space_ref,non_retrievable_bytes);
            SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO actual_keys
              FROM pg_catalog.jsonb_object_keys(index_finalization_row) AS object_key(key);
            IF actual_keys IS DISTINCT FROM ARRAY[
                'expected_record_count', 'expected_record_inventory_digest_hex',
                'index_finalization_record_canonical_bytes_hex',
                'postgres_evidence_inventory_digest_hex', 'qdrant_record_count',
                'qdrant_record_inventory_digest_hex',
                'temporary_attempt_resources_zero', 'writer_credential_negative_probe_verified'
            ]::text[] THEN
                RAISE EXCEPTION USING MESSAGE = 'build_index_finalization_record_fields_invalid';
            END IF;
            IF EXISTS (
                WITH resolved_currentness AS MATERIALIZED (
                    SELECT * FROM kb_catalog.resolve_source_currentness_v1(
                        p_space_ref, pg_catalog.statement_timestamp())
                ), expected_materials AS (
                    SELECT material.material_ref
                      FROM kb_catalog.material AS material
                      JOIN kb_catalog.source_version AS version
                        ON (version.space_ref, version.source_version_ref)
                         = (material.space_ref, material.source_version_ref)
                      JOIN kb_catalog.source AS source_row
                        ON (source_row.space_ref, source_row.source_ref)
                         = (version.space_ref, version.source_ref)
                       AND EXISTS (SELECT 1 FROM resolved_currentness AS resolved WHERE resolved.source_version_ref=version.source_version_ref
                          AND resolved.currentness='current' AND resolved.access_state='readable')
                       AND source_row.access_state = 'readable'
                      JOIN kb_catalog.import_package AS package
                        ON (package.space_ref, package.import_package_ref)
                         = (version.space_ref, version.import_package_ref)
                       AND package.state = 'accepted'
                     WHERE material.space_ref = p_space_ref
                       AND (commit->'_server_source_version_refs') ? version.source_version_ref::text
                ), actual_materials AS (
                    SELECT DISTINCT evidence.material_ref
                      FROM kb_catalog.published_file_evidence_v1 AS evidence
                     WHERE evidence.space_ref = p_space_ref
                       AND evidence.knowledge_version_ref = p_knowledge_version_ref
                       AND evidence.attempt_ref = p_attempt_ref
                    UNION
                    SELECT (item.value->>'material_ref')::uuid
                      FROM pg_catalog.jsonb_array_elements(non_retrievable_document->'segments') AS item(value)
                ), difference AS (
                    (SELECT material_ref FROM expected_materials
                     EXCEPT SELECT material_ref FROM actual_materials)
                    UNION ALL
                    (SELECT material_ref FROM actual_materials
                     EXCEPT SELECT material_ref FROM expected_materials)
                )
                SELECT 1 FROM difference
            ) THEN
                RAISE EXCEPTION USING
                    MESSAGE = 'build_evidence_material_inventory_incomplete';
            END IF;
            IF EXISTS (
                SELECT evidence.material_ref
                  FROM kb_catalog.published_file_evidence_v1 AS evidence
                 WHERE evidence.space_ref = p_space_ref
                   AND evidence.knowledge_version_ref = p_knowledge_version_ref
                   AND evidence.attempt_ref = p_attempt_ref
                 GROUP BY evidence.material_ref
                HAVING pg_catalog.min(evidence.unit_ordinal) <> 0
                    OR pg_catalog.max(evidence.unit_ordinal)
                       <> pg_catalog.count(*)::bigint - 1
            ) THEN
                RAISE EXCEPTION USING
                    MESSAGE = 'build_evidence_material_ordinal_incomplete';
            END IF;

            postgres_inventory_digest := pg_catalog.sha256(
                pg_catalog.convert_to('knowledge_evidence_inventory_chain_v2', 'UTF8')
                || pg_catalog.uuid_send(p_space_ref)
                || pg_catalog.uuid_send(p_knowledge_version_ref)
                || pg_catalog.uuid_send(p_attempt_ref)
            );
            projected_evidence_digest := pg_catalog.sha256(
                pg_catalog.convert_to('knowledge_qdrant_point_evidence_inventory_v3', 'UTF8')
                || pg_catalog.sha256(pg_catalog.convert_to(manifest_row ->> 'collection_ref', 'UTF8'))
            );
            expected_write_inventory_digest := pg_catalog.sha256(
                pg_catalog.convert_to('knowledge_qdrant_point_write_inventory_v2', 'UTF8')
                || pg_catalog.sha256(pg_catalog.convert_to(manifest_row ->> 'collection_ref', 'UTF8'))
            );
            postgres_inventory_count := 0;
            FOR inventory_evidence IN
                SELECT evidence.*, source_version.source_ref
                  FROM kb_catalog.published_file_evidence_v1 AS evidence
                  JOIN kb_catalog.material AS material
                    ON (material.space_ref,material.material_ref)=(evidence.space_ref,evidence.material_ref)
                  JOIN kb_catalog.source_version AS source_version
                    ON (source_version.space_ref,source_version.source_version_ref)
                     =(material.space_ref,material.source_version_ref)
                 WHERE evidence.space_ref = p_space_ref
                   AND evidence.knowledge_version_ref = p_knowledge_version_ref
                   AND evidence.attempt_ref = p_attempt_ref
                 ORDER BY evidence.evidence_unit_ref
            LOOP
                postgres_inventory_digest := pg_catalog.sha256(
                    postgres_inventory_digest
                    || pg_catalog.uuid_send(inventory_evidence.evidence_unit_ref)
                    || pg_catalog.uuid_send(inventory_evidence.attempt_ref)
                    || pg_catalog.uuid_send(inventory_evidence.material_ref)
                    || COALESCE(
                        pg_catalog.uuid_send(inventory_evidence.parent_unit_ref),
                        pg_catalog.decode('00000000000000000000000000000000', 'hex')
                    )
                    || pg_catalog.int8send(inventory_evidence.unit_ordinal)
                    || pg_catalog.sha256(pg_catalog.convert_to(inventory_evidence.unit_kind, 'UTF8'))
                    || pg_catalog.sha256(
                        pg_catalog.convert_to(inventory_evidence.stable_locator_ref, 'UTF8')
                    )
                    || pg_catalog.sha256(
                        pg_catalog.convert_to(
                            inventory_evidence.parent_stable_locator_ref, 'UTF8'
                        )
                    )
                    || pg_catalog.int8send(inventory_evidence.start_token)
                    || pg_catalog.int8send(inventory_evidence.end_token_exclusive)
                    || pg_catalog.int8send(inventory_evidence.start_byte)
                    || pg_catalog.int8send(inventory_evidence.end_byte_exclusive)
                    || inventory_evidence.unit_identity_digest
                    || pg_catalog.sha256(
                        pg_catalog.convert_to(inventory_evidence.content_object_ref, 'UTF8')
                    )
                    || inventory_evidence.content_digest
                    || inventory_evidence.required_relations_digest
                    || pg_catalog.int8send(inventory_evidence.token_count::bigint)
                );
                projected_evidence_digest := pg_catalog.sha256(
                    projected_evidence_digest
                    || pg_catalog.uuid_send(inventory_evidence.evidence_unit_ref)
                    || pg_catalog.uuid_send(inventory_evidence.material_ref)
                    || pg_catalog.uuid_send(inventory_evidence.source_ref)
                    || inventory_evidence.unit_identity_digest
                    || inventory_evidence.retrieval_input_digest
                    || inventory_evidence.retrieval_input_digest
                    || inventory_evidence.required_relations_digest
                );
                expected_write_inventory_digest := pg_catalog.sha256(
                    expected_write_inventory_digest
                    || pg_catalog.uuid_send(inventory_evidence.evidence_unit_ref)
                    || inventory_evidence.point_write_digest
                );
                postgres_inventory_count := postgres_inventory_count + 1;
            END LOOP;
            postgres_inventory_digest := pg_catalog.sha256(
                postgres_inventory_digest || pg_catalog.int8send(postgres_inventory_count)
            );
            projected_evidence_digest := pg_catalog.sha256(
                projected_evidence_digest || pg_catalog.int8send(postgres_inventory_count)
            );
            expected_write_inventory_digest := pg_catalog.sha256(
                expected_write_inventory_digest || pg_catalog.int8send(postgres_inventory_count)
            );
            IF postgres_inventory_count <= 0
               OR (manifest_row ->> 'point_count')::bigint <> postgres_inventory_count
               OR (manifest_row ->> 'evidence_unit_count')::bigint <> postgres_inventory_count
               OR (index_finalization_row ->> 'expected_record_count')::bigint <> postgres_inventory_count
               OR (index_finalization_row ->> 'qdrant_record_count')::bigint <> postgres_inventory_count
               OR pg_catalog.decode(
                   manifest_row ->> 'point_evidence_inventory_digest_hex', 'hex'
               ) <> projected_evidence_digest
               OR pg_catalog.decode(
                   manifest_row ->> 'qdrant_record_inventory_digest_hex', 'hex'
               ) <> expected_write_inventory_digest
               OR pg_catalog.decode(
                   index_finalization_row ->> 'postgres_evidence_inventory_digest_hex', 'hex'
               ) <> postgres_inventory_digest
               OR pg_catalog.decode(
                   index_finalization_row ->> 'qdrant_record_inventory_digest_hex', 'hex'
               ) <> expected_write_inventory_digest
               OR pg_catalog.decode(
                   index_finalization_row ->> 'expected_record_inventory_digest_hex', 'hex'
               ) <> expected_write_inventory_digest THEN
                RAISE EXCEPTION USING MESSAGE = 'build_three_way_inventory_mismatch';
            END IF;
            IF (index_finalization_row ->> 'writer_credential_negative_probe_verified')::boolean IS NOT TRUE
               OR (index_finalization_row ->> 'temporary_attempt_resources_zero')::boolean IS NOT TRUE
               OR pg_catalog.sha256(pg_catalog.decode(
                   index_finalization_row ->> 'index_finalization_record_canonical_bytes_hex', 'hex'
               )) <> pg_catalog.decode(manifest_row ->> 'index_finalization_record_digest_hex', 'hex') THEN
                RAISE EXCEPTION USING MESSAGE = 'index_finalization_precondition_invalid';
            END IF;

            manifest_digest_input_bytes := pg_catalog.decode(
                manifest_row ->> 'manifest_digest_input_canonical_bytes_hex', 'hex'
            );
            BEGIN
                manifest_digest_input_document := pg_catalog.convert_from(
                    manifest_digest_input_bytes, 'UTF8'
                )::jsonb;
            EXCEPTION
                WHEN OTHERS THEN
                    RAISE EXCEPTION USING MESSAGE = 'retrieval_manifest_digest_input_invalid';
            END;
            manifest_digest_document := pg_catalog.jsonb_build_object(
                'schema_version', 1, 'space_ref', p_space_ref,
                'retrieval_manifest_ref', manifest_row ->> 'retrieval_manifest_ref',
                'attempt_ref', p_attempt_ref, 'knowledge_version_ref', p_knowledge_version_ref,
                'collection_ref', manifest_row ->> 'collection_ref',
                'point_count', postgres_inventory_count,
                'evidence_unit_count', postgres_inventory_count,
                'point_evidence_inventory_digest',
                    'sha256:' || pg_catalog.encode(projected_evidence_digest, 'hex'),
                'qdrant_record_inventory_digest',
                    'sha256:' || pg_catalog.encode(expected_write_inventory_digest, 'hex'),
                'collection_schema_digest',
                    'sha256:' || (manifest_row ->> 'collection_schema_digest_hex'),
                'index_finalization_record_digest',
                    'sha256:' || (manifest_row ->> 'index_finalization_record_digest_hex'),
                'non_retrievable_segments', non_retrievable_document
            );
            IF manifest_digest_input_document IS DISTINCT FROM manifest_digest_document
               OR pg_catalog.sha256(manifest_digest_input_bytes)
                  <> pg_catalog.decode(manifest_row ->> 'manifest_digest_hex', 'hex') THEN
                RAISE EXCEPTION USING MESSAGE = 'retrieval_manifest_digest_mismatch';
            END IF;

            SELECT pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8')) INTO actual_keys
              FROM pg_catalog.jsonb_object_keys(freshness_row) AS object_key(key);
            IF actual_keys IS DISTINCT FROM ARRAY[
                'access_revision', 'evaluated_at', 'freshness_policy_digest_hex',
                'freshness_snapshot_ref', 'snapshot_digest_hex',
                'snapshot_digest_input_canonical_bytes_hex', 'source_items',
                'source_version_universe_digest_hex', 'supersession_digest_hex', 'valid_through'
            ]::text[]
               OR pg_catalog.jsonb_typeof(freshness_row -> 'source_items') IS DISTINCT FROM 'array'
               OR pg_catalog.jsonb_typeof(freshness_row -> 'valid_through') NOT IN ('null','string')
            THEN
                RAISE EXCEPTION USING MESSAGE = 'freshness_snapshot_fields_invalid';
            END IF;
            IF pg_catalog.jsonb_array_length(freshness_row -> 'source_items') = 0
               OR (freshness_row ->> 'evaluated_at')::timestamptz > pg_catalog.clock_timestamp()
               OR (freshness_row ->> 'valid_through')::timestamptz <= pg_catalog.clock_timestamp() THEN
                RAISE EXCEPTION USING MESSAGE = 'freshness_snapshot_fields_invalid';
            END IF;
            IF EXISTS (
                SELECT 1
                  FROM pg_catalog.jsonb_array_elements(
                      freshness_row -> 'source_items'
                  ) AS source_item(value)
                 WHERE pg_catalog.jsonb_typeof(source_item.value) IS DISTINCT FROM 'object'
            ) THEN
                RAISE EXCEPTION USING MESSAGE = 'freshness_source_item_fields_invalid';
            END IF;
            IF EXISTS (
                SELECT 1
                  FROM pg_catalog.jsonb_array_elements(
                      freshness_row -> 'source_items'
                  ) AS source_item(value)
                 WHERE ARRAY(
                        SELECT key
                          FROM pg_catalog.jsonb_object_keys(source_item.value) AS item_key(key)
                         ORDER BY pg_catalog.convert_to(key, 'UTF8')
                    ) IS DISTINCT FROM ARRAY[
                        'access_state', 'business_effective_at', 'business_timezone',
                        'conflict_group_ref', 'currentness', 'rights_effective_at',
                        'rights_expires_at', 'source_ref', 'source_version_ref'
                    ]::text[]
                    OR pg_catalog.jsonb_typeof(source_item.value -> 'access_state')
                       IS DISTINCT FROM 'string'
                    OR pg_catalog.jsonb_typeof(source_item.value -> 'business_effective_at')
                       NOT IN ('null', 'string')
                    OR pg_catalog.jsonb_typeof(source_item.value -> 'business_timezone')
                       IS DISTINCT FROM 'string'
                    OR source_item.value ->> 'business_timezone' = ''
                    OR pg_catalog.jsonb_typeof(source_item.value -> 'conflict_group_ref')
                       NOT IN ('null', 'string')
                    OR (pg_catalog.jsonb_typeof(source_item.value -> 'conflict_group_ref') = 'string'
                        AND NOT COALESCE(
                            source_item.value ->> 'conflict_group_ref' ~
                                '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$',
                            false
                        ))
                    OR pg_catalog.jsonb_typeof(source_item.value -> 'currentness')
                       IS DISTINCT FROM 'string'
                    OR pg_catalog.jsonb_typeof(source_item.value -> 'rights_effective_at')
                       IS DISTINCT FROM 'string'
                    OR pg_catalog.jsonb_typeof(source_item.value -> 'rights_expires_at')
                       NOT IN ('null','string')
                    OR NOT COALESCE(
                        source_item.value ->> 'source_ref' ~
                            '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$',
                        false
                    )
                    OR NOT COALESCE(
                        source_item.value ->> 'source_version_ref' ~
                            '^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$',
                        false
                    )
            ) THEN
                RAISE EXCEPTION USING MESSAGE = 'freshness_source_item_fields_invalid';
            END IF;
            BEGIN
                WITH resolved_currentness AS MATERIALIZED (
                    SELECT * FROM kb_catalog.resolve_source_currentness_v1(
                        p_space_ref, (freshness_row ->> 'evaluated_at')::timestamptz)
                ), provided AS (
                    SELECT source_item.ordinality,
                           source_item.value,
                           (source_item.value ->> 'source_ref')::uuid AS source_ref,
                           (source_item.value ->> 'source_version_ref')::uuid
                               AS source_version_ref,
                           pg_catalog.uuid_send(
                               (source_item.value ->> 'source_ref')::uuid
                           ) || pg_catalog.uuid_send(
                               (source_item.value ->> 'source_version_ref')::uuid
                           ) AS sort_key
                      FROM pg_catalog.jsonb_array_elements(
                          freshness_row -> 'source_items'
                      ) WITH ORDINALITY AS source_item(value, ordinality)
                ),
                ordered_provided AS (
                    SELECT provided.*,
                           pg_catalog.lag(provided.sort_key) OVER (
                               ORDER BY provided.ordinality
                           ) AS previous_sort_key
                      FROM provided
                ),
                authoritative AS (
                    SELECT DISTINCT version.source_ref,
                           version.source_version_ref,
                           source_row.access_state,
                           source_row.current_source_version_ref,
                           resolved.currentness,
                           version.business_as_of,
                           manifest_object.value ->> 'business_timezone'
                               AS business_timezone,
                           (rights_basis.value ->> 'valid_from')::timestamptz
                               AS rights_effective_at,
                           version.rights_expires_at
                      FROM kb_catalog.source_version AS version
                      JOIN kb_catalog.source AS source_row
                        ON (source_row.space_ref, source_row.source_ref)
                         = (version.space_ref, version.source_ref)
                      JOIN resolved_currentness AS resolved ON resolved.source_version_ref=version.source_version_ref
                      JOIN kb_catalog.import_package AS package
                        ON (package.space_ref, package.import_package_ref)
                         = (version.space_ref, version.import_package_ref)
                      JOIN LATERAL (
                          SELECT manifest_member.value
                            FROM pg_catalog.jsonb_array_elements(
                                pg_catalog.convert_from(
                                    package.manifest_canonical_bytes, 'UTF8'
                                )::jsonb -> 'objects'
                            ) AS manifest_member(value)
                           WHERE manifest_member.value ->> 'source_version_ref'
                                 = version.source_version_ref::text
                           ORDER BY (
                               manifest_member.value ->> 'source_object_ref'
                           )::uuid
                           LIMIT 1
                      ) AS manifest_object ON true
                      JOIN LATERAL (SELECT version.rights_basis_record AS value) AS rights_basis
                        ON version.rights_basis_ref IS NOT NULL
                     WHERE version.space_ref = p_space_ref
                       AND (commit->'_server_source_version_refs') ? version.source_version_ref::text
                )
                SELECT EXISTS (
                           SELECT 1
                             FROM ordered_provided AS provided_row
                            WHERE provided_row.previous_sort_key IS NOT NULL
                              AND provided_row.previous_sort_key >= provided_row.sort_key
                       )
                    OR EXISTS (
                           SELECT 1
                             FROM provided AS provided_row
                             LEFT JOIN authoritative AS catalog_row
                               ON (catalog_row.source_ref, catalog_row.source_version_ref)
                                = (provided_row.source_ref, provided_row.source_version_ref)
                            WHERE catalog_row.source_version_ref IS NULL
                               OR provided_row.value ->> 'access_state'
                                  IS DISTINCT FROM catalog_row.access_state
                               OR catalog_row.access_state <> 'readable'
                               OR provided_row.value ->> 'currentness' <> 'current'
                               OR catalog_row.currentness <> 'current'
                               OR (provided_row.value ->> 'business_effective_at')::timestamptz
                                  IS DISTINCT FROM catalog_row.business_as_of
                               OR provided_row.value ->> 'business_timezone'
                                  IS DISTINCT FROM catalog_row.business_timezone
                               OR (provided_row.value ->> 'rights_effective_at')::timestamptz
                                  IS DISTINCT FROM catalog_row.rights_effective_at
                               OR (provided_row.value ->> 'rights_expires_at')::timestamptz
                                  IS DISTINCT FROM catalog_row.rights_expires_at
                               OR (freshness_row ->> 'evaluated_at')::timestamptz
                                  < catalog_row.rights_effective_at
                               OR (freshness_row ->> 'evaluated_at')::timestamptz
                                  >= catalog_row.rights_expires_at
                               OR (catalog_row.rights_expires_at IS NOT NULL AND (
                                   freshness_row->'valid_through'='null'::jsonb
                                   OR (freshness_row ->> 'valid_through')::timestamptz > catalog_row.rights_expires_at))
                       )
                    OR EXISTS (
                           SELECT 1
                             FROM authoritative AS catalog_row
                             LEFT JOIN provided AS provided_row
                               ON (provided_row.source_ref, provided_row.source_version_ref)
                                = (catalog_row.source_ref, catalog_row.source_version_ref)
                            WHERE provided_row.source_version_ref IS NULL
                       )
                  INTO freshness_source_mismatch;
            EXCEPTION
                WHEN OTHERS THEN
                    RAISE EXCEPTION USING MESSAGE = 'freshness_source_item_invalid';
            END;
            IF freshness_source_mismatch THEN
                RAISE EXCEPTION USING MESSAGE = 'freshness_source_universe_mismatch';
            END IF;
            -- control owner 已独立重算 v010 三个固定规范输入及已认证评审；
            -- 此 owner 再按材料权威目录双向核验全集、权利和未来关系截止。
            snapshot_digest_input_bytes := pg_catalog.decode(
                freshness_row ->> 'snapshot_digest_input_canonical_bytes_hex', 'hex'
            );
            BEGIN
                snapshot_digest_input_document := pg_catalog.convert_from(
                    snapshot_digest_input_bytes, 'UTF8'
                )::jsonb;
            EXCEPTION
                WHEN OTHERS THEN
                    RAISE EXCEPTION USING MESSAGE = 'freshness_snapshot_digest_input_invalid';
            END;
            snapshot_digest_document := pg_catalog.jsonb_build_object(
                'schema_version', 1, 'space_ref', p_space_ref,
                'freshness_snapshot_ref', freshness_row ->> 'freshness_snapshot_ref',
                'access_revision', (freshness_row ->> 'access_revision')::bigint,
                'knowledge_version_ref', p_knowledge_version_ref,
                'source_version_universe_digest',
                    'sha256:' || (freshness_row ->> 'source_version_universe_digest_hex'),
                'source_items', freshness_row -> 'source_items',
                'supersession_digest',
                    'sha256:' || (freshness_row ->> 'supersession_digest_hex'),
                'freshness_policy_digest',
                    'sha256:' || (freshness_row ->> 'freshness_policy_digest_hex'),
                'evaluated_at', freshness_row ->> 'evaluated_at',
                'valid_through', freshness_row ->> 'valid_through'
            );
            IF snapshot_digest_input_document IS DISTINCT FROM snapshot_digest_document
               OR pg_catalog.sha256(snapshot_digest_input_bytes)
                  <> pg_catalog.decode(freshness_row ->> 'snapshot_digest_hex', 'hex') THEN
                RAISE EXCEPTION USING MESSAGE = 'freshness_snapshot_digest_mismatch';
            END IF;

            INSERT INTO kb_catalog.retrieval_manifest (
                space_ref, retrieval_manifest_ref, attempt_ref, knowledge_version_ref,
                collection_ref, point_count, evidence_unit_count,
                point_evidence_inventory_digest, qdrant_record_inventory_digest,
                collection_schema_digest, index_finalization_record_digest, manifest_digest, non_retrievable_segments
            ) VALUES (
                p_space_ref, (manifest_row ->> 'retrieval_manifest_ref')::uuid,
                p_attempt_ref, p_knowledge_version_ref, manifest_row ->> 'collection_ref',
                postgres_inventory_count, postgres_inventory_count, projected_evidence_digest,
                expected_write_inventory_digest,
                pg_catalog.decode(manifest_row ->> 'collection_schema_digest_hex', 'hex'),
                pg_catalog.decode(manifest_row ->> 'index_finalization_record_digest_hex', 'hex'),
                pg_catalog.decode(manifest_row ->> 'manifest_digest_hex', 'hex'), non_retrievable_bytes
            );
            INSERT INTO kb_catalog.freshness_snapshot (
                space_ref, freshness_snapshot_ref, access_revision, knowledge_version_ref,
                source_version_universe_digest, source_items, supersession_digest,
                freshness_policy_digest, evaluated_at, valid_through, snapshot_digest
            ) VALUES (
                p_space_ref, (freshness_row ->> 'freshness_snapshot_ref')::uuid,
                (freshness_row ->> 'access_revision')::bigint, p_knowledge_version_ref,
                pg_catalog.decode(freshness_row ->> 'source_version_universe_digest_hex', 'hex'),
                freshness_row -> 'source_items',
                pg_catalog.decode(freshness_row ->> 'supersession_digest_hex', 'hex'),
                pg_catalog.decode(freshness_row ->> 'freshness_policy_digest_hex', 'hex'),
                (freshness_row ->> 'evaluated_at')::timestamptz,
                (freshness_row ->> 'valid_through')::timestamptz,
                pg_catalog.decode(freshness_row ->> 'snapshot_digest_hex', 'hex')
            );
            RETURN pg_catalog.jsonb_build_object(
                'commit_kind', 'build', 'phase', build_phase, 'space_ref', p_space_ref,
                'attempt_ref', p_attempt_ref,
                'retrieval_manifest_ref', manifest_row ->> 'retrieval_manifest_ref',
                'inventory_count', postgres_inventory_count,
                'inventory_digest_hex', pg_catalog.encode(postgres_inventory_digest, 'hex')
            );
        ELSE
            RAISE EXCEPTION USING MESSAGE = 'catalog_build_phase_invalid';
        END IF;
    ELSE
        RAISE EXCEPTION USING MESSAGE = 'catalog_commit_kind_invalid';
    END IF;
END;
$_$;


ALTER FUNCTION kb_catalog.finish_import_package_processing(commit jsonb) OWNER TO kb_catalog_owner;

--
