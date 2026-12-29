-- Name: canonical_document canonical_document_pkey; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.canonical_document
    ADD CONSTRAINT canonical_document_pkey PRIMARY KEY (space_ref, canonical_document_ref);


--
-- Name: canonical_document canonical_document_space_ref_source_version_ref_canonical_d_key; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.canonical_document
    ADD CONSTRAINT canonical_document_space_ref_source_version_ref_canonical_d_key UNIQUE (space_ref, source_version_ref, canonical_digest);


--
-- Name: document_parse_result document_parse_result_pkey; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.document_parse_result
    ADD CONSTRAINT document_parse_result_pkey PRIMARY KEY (space_ref, document_parse_result_ref);


--
-- Name: evidence_unit evidence_unit_attempt_material_ordinal_unique; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.evidence_unit
    ADD CONSTRAINT evidence_unit_attempt_material_ordinal_unique UNIQUE (space_ref, knowledge_version_ref, attempt_ref, material_ref, unit_ordinal);


--
-- Name: evidence_unit evidence_unit_pkey; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.evidence_unit
    ADD CONSTRAINT evidence_unit_pkey PRIMARY KEY (space_ref, evidence_unit_ref);


--
-- Name: evidence_unit evidence_unit_space_ref_knowledge_version_ref_attempt_ref__key1; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.evidence_unit
    ADD CONSTRAINT evidence_unit_space_ref_knowledge_version_ref_attempt_ref__key1 UNIQUE (space_ref, knowledge_version_ref, attempt_ref, material_ref, stable_locator_ref);


--
-- Name: evidence_unit evidence_unit_space_ref_knowledge_version_ref_attempt_ref_m_key; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.evidence_unit
    ADD CONSTRAINT evidence_unit_space_ref_knowledge_version_ref_attempt_ref_m_key UNIQUE (space_ref, knowledge_version_ref, attempt_ref, material_ref, evidence_unit_ref);


--
-- Name: evidence_unit evidence_unit_space_ref_unit_identity_digest_key; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.evidence_unit
    ADD CONSTRAINT evidence_unit_space_ref_unit_identity_digest_key UNIQUE (space_ref, unit_identity_digest);


--
-- Name: freshness_snapshot freshness_snapshot_pkey; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.freshness_snapshot
    ADD CONSTRAINT freshness_snapshot_pkey PRIMARY KEY (space_ref, freshness_snapshot_ref);


--
-- Name: freshness_snapshot freshness_snapshot_space_ref_snapshot_digest_key; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.freshness_snapshot
    ADD CONSTRAINT freshness_snapshot_space_ref_snapshot_digest_key UNIQUE (space_ref, snapshot_digest);


--
-- Name: identifier_alias identifier_alias_pkey; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.identifier_alias
    ADD CONSTRAINT identifier_alias_pkey PRIMARY KEY (space_ref, alias_ref);


--
-- Name: identifier_alias identifier_alias_space_ref_identifier_type_normalized_value_key; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.identifier_alias
    ADD CONSTRAINT identifier_alias_space_ref_identifier_type_normalized_value_key UNIQUE (space_ref, identifier_type, normalized_value, material_ref);


--
-- Name: import_package import_package_pkey; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.import_package
    ADD CONSTRAINT import_package_pkey PRIMARY KEY (space_ref, import_package_ref);


--
-- Name: import_package import_package_space_ref_manifest_digest_key; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.import_package
    ADD CONSTRAINT import_package_space_ref_manifest_digest_key UNIQUE (space_ref, manifest_digest);


--
-- Name: malware_scan_result malware_scan_result_pkey; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.malware_scan_result
    ADD CONSTRAINT malware_scan_result_pkey PRIMARY KEY (space_ref, malware_scan_result_ref);


--
-- Name: material_acl_binding material_acl_binding_pkey; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.material_acl_binding
    ADD CONSTRAINT material_acl_binding_pkey PRIMARY KEY (space_ref, material_ref);


--
-- Name: material material_pkey; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.material
    ADD CONSTRAINT material_pkey PRIMARY KEY (space_ref, material_ref);


--
-- Name: material material_space_ref_canonical_document_ref_stable_locator_re_key; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.material
    ADD CONSTRAINT material_space_ref_canonical_document_ref_stable_locator_re_key UNIQUE (space_ref, canonical_document_ref, stable_locator_ref);


--
-- Name: material material_space_ref_derivation_digest_key; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.material
    ADD CONSTRAINT material_space_ref_derivation_digest_key UNIQUE (space_ref, derivation_digest);


--
-- Name: retrieval_manifest retrieval_manifest_pkey; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.retrieval_manifest
    ADD CONSTRAINT retrieval_manifest_pkey PRIMARY KEY (space_ref, retrieval_manifest_ref);


--
-- Name: retrieval_manifest retrieval_manifest_space_ref_attempt_ref_key; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.retrieval_manifest
    ADD CONSTRAINT retrieval_manifest_space_ref_attempt_ref_key UNIQUE (space_ref, attempt_ref);


--
-- Name: retrieval_manifest retrieval_manifest_space_ref_manifest_digest_key; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.retrieval_manifest
    ADD CONSTRAINT retrieval_manifest_space_ref_manifest_digest_key UNIQUE (space_ref, manifest_digest);


--
-- Name: source_object source_object_pkey; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.source_object
    ADD CONSTRAINT source_object_pkey PRIMARY KEY (space_ref, source_object_ref);


--
-- Name: source_object source_object_space_ref_source_version_ref_relative_path_key; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.source_object
    ADD CONSTRAINT source_object_space_ref_source_version_ref_relative_path_key UNIQUE (space_ref, source_version_ref, relative_path);


--
-- Name: source source_pkey; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.source
    ADD CONSTRAINT source_pkey PRIMARY KEY (space_ref, source_ref);


--
-- Name: source_version source_version_pkey; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.source_version
    ADD CONSTRAINT source_version_pkey PRIMARY KEY (space_ref, source_version_ref);


--
-- Name: source_version source_version_space_ref_source_ref_source_version_ref_key; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.source_version
    ADD CONSTRAINT source_version_space_ref_source_ref_source_version_ref_key UNIQUE (space_ref, source_ref, source_version_ref);


--
-- Name: source_version source_version_space_ref_source_ref_version_label_key; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.source_version
    ADD CONSTRAINT source_version_space_ref_source_ref_version_label_key UNIQUE (space_ref, source_ref, version_label);


--
-- Name: source_version source_version_space_ref_source_version_digest_key; Type: CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.source_version
    ADD CONSTRAINT source_version_space_ref_source_version_digest_key UNIQUE (space_ref, source_version_digest);



SET LOCAL ROLE kb_control_owner;
--
-- Name: access_change access_change_change_digest_key; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.access_change
    ADD CONSTRAINT access_change_change_digest_key UNIQUE (change_digest);


--
-- Name: access_change access_change_change_ref_key; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.access_change
    ADD CONSTRAINT access_change_change_ref_key UNIQUE (change_ref);


--
-- Name: access_change access_change_pkey; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.access_change
    ADD CONSTRAINT access_change_pkey PRIMARY KEY (space_ref, access_revision);


--
-- Name: acl_policy acl_policy_pkey; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.acl_policy
    ADD CONSTRAINT acl_policy_pkey PRIMARY KEY (space_ref, acl_policy_ref, policy_version);


--
-- Name: acl_policy acl_policy_space_ref_canonical_digest_key; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.acl_policy
    ADD CONSTRAINT acl_policy_space_ref_canonical_digest_key UNIQUE (space_ref, canonical_digest);


--
-- Name: backup_set backup_set_created_operation_ref_key; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.backup_set
    ADD CONSTRAINT backup_set_created_operation_ref_key UNIQUE (created_operation_ref);


--
-- Name: backup_set backup_set_pkey; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.backup_set
    ADD CONSTRAINT backup_set_pkey PRIMARY KEY (backup_set_ref);


--
-- Name: build_attempt build_attempt_collection_ref_key; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.build_attempt
    ADD CONSTRAINT build_attempt_collection_ref_key UNIQUE (collection_ref);


--
-- Name: build_attempt build_attempt_pkey; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.build_attempt
    ADD CONSTRAINT build_attempt_pkey PRIMARY KEY (space_ref, attempt_ref);


--
-- Name: build_attempt build_attempt_space_ref_attempt_ref_knowledge_version_ref_key; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.build_attempt
    ADD CONSTRAINT build_attempt_space_ref_attempt_ref_knowledge_version_ref_key UNIQUE (space_ref, attempt_ref, knowledge_version_ref);


--
-- Name: build_attempt build_attempt_writer_credential_ref_key; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.build_attempt
    ADD CONSTRAINT build_attempt_writer_credential_ref_key UNIQUE (writer_credential_ref);


--
-- Name: deletion_obligation deletion_obligation_outbox_ref_key; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.deletion_obligation
    ADD CONSTRAINT deletion_obligation_outbox_ref_key UNIQUE (outbox_ref);


--
-- Name: deletion_obligation deletion_obligation_pkey; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.deletion_obligation
    ADD CONSTRAINT deletion_obligation_pkey PRIMARY KEY (obligation_ref);


--
-- Name: deletion_obligation deletion_obligation_space_ref_obligation_ref_key; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.deletion_obligation
    ADD CONSTRAINT deletion_obligation_space_ref_obligation_ref_key UNIQUE (space_ref, obligation_ref);


--
-- Name: knowledge_version knowledge_version_pkey; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.knowledge_version
    ADD CONSTRAINT knowledge_version_pkey PRIMARY KEY (space_ref, knowledge_version_ref);


--
-- Name: operation operation_operation_ref_request_digest_key; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.operation
    ADD CONSTRAINT operation_operation_ref_request_digest_key UNIQUE (operation_ref, request_digest);


--
-- Name: operation operation_pkey; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.operation
    ADD CONSTRAINT operation_pkey PRIMARY KEY (operation_ref);


--
-- Name: operation operation_space_ref_operation_ref_key; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.operation
    ADD CONSTRAINT operation_space_ref_operation_ref_key UNIQUE (space_ref, operation_ref);


--
-- Name: outbox outbox_pkey; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.outbox
    ADD CONSTRAINT outbox_pkey PRIMARY KEY (outbox_ref);


--
-- Name: outbox outbox_space_ref_outbox_ref_key; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.outbox
    ADD CONSTRAINT outbox_space_ref_outbox_ref_key UNIQUE (space_ref, outbox_ref);


--
-- Name: recovery_check recovery_check_pkey; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.recovery_check
    ADD CONSTRAINT recovery_check_pkey PRIMARY KEY (recovery_check_ref);


--
-- Name: space_registry space_registry_created_operation_ref_key; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.space_registry
    ADD CONSTRAINT space_registry_created_operation_ref_key UNIQUE (created_operation_ref);


--
-- Name: space_registry space_registry_pkey; Type: CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.space_registry
    ADD CONSTRAINT space_registry_pkey PRIMARY KEY (space_ref);



SET LOCAL ROLE kb_catalog_owner;
--
-- Name: evidence_unit_version_inventory; Type: INDEX; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE INDEX evidence_unit_version_inventory ON kb_catalog.evidence_unit USING btree (space_ref, knowledge_version_ref, attempt_ref, evidence_unit_ref);


--
-- Name: identifier_alias_lookup; Type: INDEX; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE INDEX identifier_alias_lookup ON kb_catalog.identifier_alias USING btree (space_ref, identifier_type, normalized_value);


--
-- Name: import_package_processing_operation_unique; Type: INDEX; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE UNIQUE INDEX import_package_processing_operation_unique ON kb_catalog.import_package USING btree (processing_operation_ref) WHERE (state = 'processing'::text);


--
-- Name: import_package_processing_claim_unique; Type: INDEX; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE UNIQUE INDEX import_package_processing_claim_unique ON kb_catalog.import_package USING btree (processing_claim_ref) WHERE (state = 'processing'::text);


--
-- Name: import_package_terminal_operation_unique; Type: INDEX; Schema: kb_catalog; Owner: kb_catalog_owner
--

CREATE UNIQUE INDEX import_package_terminal_operation_unique ON kb_catalog.import_package USING btree (terminal_operation_ref) WHERE (terminal_operation_ref IS NOT NULL);



SET LOCAL ROLE kb_control_owner;
--
-- Name: deletion_one_open_target_unique; Type: INDEX; Schema: kb_control; Owner: kb_control_owner
--

CREATE UNIQUE INDEX deletion_one_open_target_unique ON kb_control.deletion_obligation USING btree (space_ref, trigger_object_kind, trigger_object_ref, target_kind, target_ref) NULLS NOT DISTINCT WHERE (state = ANY (ARRAY['pending'::text, 'running'::text, 'failed'::text]));


--
-- Name: deletion_one_postgres_relation_action_per_trigger; Type: INDEX; Schema: kb_control; Owner: kb_control_owner
--

CREATE UNIQUE INDEX deletion_one_postgres_relation_action_per_trigger ON kb_control.deletion_obligation USING btree (space_ref, trigger_object_kind, trigger_object_ref) NULLS NOT DISTINCT WHERE (target_kind = 'postgres_relation'::text);


--
-- Name: deletion_operation_status_lookup_v1; Type: INDEX; Schema: kb_control; Owner: kb_control_owner
--

CREATE INDEX deletion_operation_status_lookup_v1 ON kb_control.deletion_obligation USING btree (created_operation_ref, due_at) INCLUDE (state);


--
-- Name: outbox_backup_stage_once_per_operation; Type: INDEX; Schema: kb_control; Owner: kb_control_owner
--

CREATE UNIQUE INDEX outbox_backup_stage_once_per_operation ON kb_control.outbox USING btree (operation_ref, task_type) WHERE (task_type = ANY (ARRAY['kb-postgres-backup-once'::text, 'kb-qdrant-snapshot-once'::text, 'kb-backup-once'::text, 'kb-backup-retention-once'::text]));


--
-- Name: outbox_deletion_obligation_once; Type: INDEX; Schema: kb_control; Owner: kb_control_owner
--

CREATE UNIQUE INDEX outbox_deletion_obligation_once ON kb_control.outbox USING btree (((payload ->> 'obligation_ref'::text))) WHERE (task_type = 'kb-deletion-once'::text);


--
-- Name: outbox_operation_status_lookup_v1; Type: INDEX; Schema: kb_control; Owner: kb_control_owner
--

CREATE INDEX outbox_operation_status_lookup_v1 ON kb_control.outbox USING btree (operation_ref, outbox_ref);

CREATE INDEX outbox_space_unfinished_lookup_v1 ON kb_control.outbox (space_ref,operation_ref,next_attempt_at)
    INCLUDE(state) WHERE state<>'succeeded';
CREATE INDEX operation_space_unfinished_lookup_v1 ON kb_control.operation (space_ref,operation_ref)
    WHERE state IN ('accepted','running','result_unknown');

CREATE INDEX operation_import_retry_previous_lookup_v1
    ON kb_control.operation (space_ref,import_retry_previous_operation_ref)
    WHERE import_retry_previous_operation_ref IS NOT NULL;


--
-- Name: outbox_release_evaluation_once_per_operation; Type: INDEX; Schema: kb_control; Owner: kb_control_owner
--

CREATE UNIQUE INDEX outbox_release_evaluation_once_per_operation ON kb_control.outbox USING btree (operation_ref, task_type) WHERE (task_type = 'kb-release-evaluation-once'::text);


--
-- Name: outbox_restore_stage_once_per_operation; Type: INDEX; Schema: kb_control; Owner: kb_control_owner
--

CREATE UNIQUE INDEX outbox_restore_stage_once_per_operation ON kb_control.outbox USING btree (operation_ref, task_type) WHERE (task_type = ANY (ARRAY['kb-restic-restore-once'::text, 'kb-postgres-restore-verify-once'::text, 'kb-qdrant-restore-verify-once'::text, 'kb-recovery-verify-once'::text]));


--
-- Name: outbox_scheduled_backup_verify_trigger_slot_backup_set; Type: INDEX; Schema: kb_control; Owner: kb_control_owner
--

CREATE UNIQUE INDEX outbox_scheduled_backup_verify_trigger_slot_backup_set ON kb_control.outbox USING btree (((payload #>> '{server_context,trigger_code}'::text[])), ((payload #>> '{server_context,schedule_slot_utc}'::text[])), ((payload #>> '{server_context,backup_set_ref}'::text[]))) WHERE ((task_type = 'kb-restic-restore-once'::text) AND ((payload #>> '{server_context,trigger_code}'::text[]) = 'weekly_latest_complete_backup_verification'::text) AND ((payload #>> '{server_context,schedule_slot_utc}'::text[]) IS NOT NULL) AND ((payload #>> '{server_context,backup_set_ref}'::text[]) IS NOT NULL));


--
-- Name: space_active_private_mapping_unique; Type: INDEX; Schema: kb_control; Owner: kb_control_owner
--

CREATE UNIQUE INDEX space_active_private_mapping_unique ON kb_control.space_registry USING btree (organization_context_ref, use_context) WHERE ((audience_kind = 'organization_private'::text) AND (state = ANY (ARRAY['active'::text, 'closing'::text])));


--
-- Name: space_active_public_mapping_unique; Type: INDEX; Schema: kb_control; Owner: kb_control_owner
--

CREATE UNIQUE INDEX space_active_public_mapping_unique ON kb_control.space_registry USING btree (use_context) WHERE ((audience_kind = 'platform_public'::text) AND (state = ANY (ARRAY['active'::text, 'closing'::text])));


--
-- Name: uq_kb_control_build_attempt_single_active; Type: INDEX; Schema: kb_control; Owner: kb_control_owner
--

CREATE UNIQUE INDEX uq_kb_control_build_attempt_single_active ON kb_control.build_attempt USING btree ((1)) WHERE (state = ANY (ARRAY['running'::text, 'revoking'::text]));


--
-- Name: operation operation_import_retry_identity_immutable; Type: TRIGGER; Schema: kb_control; Owner: kb_control_owner
--

CREATE TRIGGER operation_import_retry_identity_immutable BEFORE UPDATE OF import_retry_previous_operation_ref ON kb_control.operation FOR EACH ROW EXECUTE FUNCTION kb_control.require_import_retry_identity_immutable_v1();


--
-- Name: operation preserve_build_request_identity_v1; Type: TRIGGER; Schema: kb_control; Owner: kb_control_owner
--

CREATE TRIGGER preserve_build_request_identity_v1 BEFORE INSERT OR UPDATE ON kb_control.operation FOR EACH ROW EXECUTE FUNCTION kb_control.preserve_build_request_identity_v1();


--
-- Name: deletion_obligation preserve_postgres_retirement_identity_v1; Type: TRIGGER; Schema: kb_control; Owner: kb_control_owner
--

CREATE TRIGGER preserve_postgres_retirement_identity_v1 BEFORE INSERT OR UPDATE ON kb_control.deletion_obligation FOR EACH ROW EXECUTE FUNCTION kb_control.preserve_postgres_retirement_identity_v1();



SET LOCAL ROLE kb_catalog_owner;
--
SET LOCAL ROLE kb_control_owner;
GRANT REFERENCES(space_ref) ON TABLE kb_control.build_attempt TO kb_catalog_owner;
SET LOCAL ROLE kb_control_owner;
GRANT REFERENCES(attempt_ref) ON TABLE kb_control.build_attempt TO kb_catalog_owner;
SET LOCAL ROLE kb_control_owner;
GRANT REFERENCES(knowledge_version_ref) ON TABLE kb_control.build_attempt TO kb_catalog_owner;
SET LOCAL ROLE kb_catalog_owner;
GRANT REFERENCES(space_ref) ON TABLE kb_catalog.retrieval_manifest TO kb_control_owner;
SET LOCAL ROLE kb_catalog_owner;
GRANT REFERENCES(retrieval_manifest_ref) ON TABLE kb_catalog.retrieval_manifest TO kb_control_owner;
SET LOCAL ROLE kb_control_owner;
GRANT REFERENCES(space_ref) ON TABLE kb_control.acl_policy TO kb_catalog_owner;
SET LOCAL ROLE kb_control_owner;
GRANT REFERENCES(acl_policy_ref) ON TABLE kb_control.acl_policy TO kb_catalog_owner;
SET LOCAL ROLE kb_control_owner;
GRANT REFERENCES(policy_version) ON TABLE kb_control.acl_policy TO kb_catalog_owner;
SET LOCAL ROLE kb_control_owner;
GRANT REFERENCES(space_ref) ON TABLE kb_control.knowledge_version TO kb_catalog_owner;
SET LOCAL ROLE kb_control_owner;
GRANT REFERENCES(knowledge_version_ref) ON TABLE kb_control.knowledge_version TO kb_catalog_owner;
SET LOCAL ROLE kb_control_owner;
GRANT REFERENCES(operation_ref) ON TABLE kb_control.operation TO kb_catalog_owner;
SET LOCAL ROLE kb_control_owner;
GRANT REFERENCES(space_ref) ON TABLE kb_control.operation TO kb_catalog_owner;
SET LOCAL ROLE kb_catalog_owner;

SET LOCAL ROLE kb_control_owner;
ALTER TABLE kb_control.cas_publication ADD CONSTRAINT cas_publication_pkey PRIMARY KEY(publication_ref);
ALTER TABLE kb_control.cas_publication ADD CONSTRAINT cas_publication_space_identity UNIQUE(publication_ref,space_ref);
ALTER TABLE kb_control.cas_object_lifecycle ADD CONSTRAINT cas_object_lifecycle_pkey PRIMARY KEY(space_ref,object_digest);
ALTER TABLE kb_control.cas_object_lifecycle ADD CONSTRAINT cas_object_lifecycle_size_identity UNIQUE(space_ref,object_digest,size_bytes);
ALTER TABLE kb_control.cas_publication_object ADD CONSTRAINT cas_publication_object_pkey PRIMARY KEY(publication_ref,object_digest);
CREATE INDEX cas_publication_object_protection ON kb_control.cas_publication_object(space_ref,object_digest,publication_ref);
CREATE INDEX cas_publication_unsettled ON kb_control.cas_publication(publication_ref) WHERE reclaim_prepared_at IS NULL;
CREATE TRIGGER cas_publication_identity_immutable BEFORE UPDATE OR DELETE ON kb_control.cas_publication
    FOR EACH ROW EXECUTE FUNCTION kb_control.preserve_cas_publication_identity_v1();
CREATE TRIGGER cas_publication_object_immutable BEFORE UPDATE OR DELETE ON kb_control.cas_publication_object
    FOR EACH ROW EXECUTE FUNCTION kb_control.preserve_cas_publication_identity_v1();
RESET ROLE;

SET LOCAL ROLE kb_catalog_owner;
CREATE INDEX source_object_cas_reference_lookup ON kb_catalog.source_object(space_ref,content_object_ref);
CREATE INDEX canonical_document_cas_reference_lookup ON kb_catalog.canonical_document(space_ref,content_object_ref);
CREATE INDEX material_cas_reference_lookup ON kb_catalog.material(space_ref,content_digest);
CREATE INDEX evidence_unit_cas_reference_lookup ON kb_catalog.evidence_unit(space_ref,content_digest);
RESET ROLE;

SET LOCAL ROLE kb_control_owner;
CREATE INDEX cas_object_lifecycle_reclaim_lookup ON kb_control.cas_object_lifecycle(reclaim_outbox_ref) WHERE reclaim_outbox_ref IS NOT NULL;
RESET ROLE;

SET LOCAL ROLE kb_catalog_owner;
