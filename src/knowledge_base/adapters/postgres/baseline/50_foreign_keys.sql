-- Name: canonical_document canonical_document_space_ref_document_parse_result_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE kb_catalog.file_evidence_member
    ADD FOREIGN KEY (space_ref,attempt_ref,knowledge_version_ref)
        REFERENCES kb_control.build_attempt(space_ref,attempt_ref,knowledge_version_ref),
    ADD FOREIGN KEY (space_ref,origin_attempt_ref,origin_version_ref)
        REFERENCES kb_control.build_attempt(space_ref,attempt_ref,knowledge_version_ref),
    ADD FOREIGN KEY (space_ref,source_version_ref) REFERENCES kb_catalog.source_version(space_ref,source_version_ref);

ALTER TABLE kb_catalog.file_point_receipt
    ADD FOREIGN KEY (space_ref,knowledge_version_ref,attempt_ref,source_version_ref)
        REFERENCES kb_catalog.file_evidence_member(space_ref,knowledge_version_ref,attempt_ref,source_version_ref) ON DELETE CASCADE,
    ADD FOREIGN KEY (space_ref,origin_point_ref) REFERENCES kb_catalog.evidence_unit(space_ref,evidence_unit_ref);

ALTER TABLE ONLY kb_catalog.canonical_document
    ADD CONSTRAINT canonical_document_space_ref_document_parse_result_ref_fkey FOREIGN KEY (space_ref, document_parse_result_ref) REFERENCES kb_catalog.document_parse_result(space_ref, document_parse_result_ref);


--
-- Name: canonical_document canonical_document_space_ref_source_version_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.canonical_document
    ADD CONSTRAINT canonical_document_space_ref_source_version_ref_fkey FOREIGN KEY (space_ref, source_version_ref) REFERENCES kb_catalog.source_version(space_ref, source_version_ref);


--
-- Name: document_parse_result document_parse_result_space_ref_source_object_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.document_parse_result
    ADD CONSTRAINT document_parse_result_space_ref_source_object_ref_fkey FOREIGN KEY (space_ref, source_object_ref) REFERENCES kb_catalog.source_object(space_ref, source_object_ref);


--
-- Name: evidence_unit evidence_unit_space_ref_attempt_ref_knowledge_version_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.evidence_unit
    ADD CONSTRAINT evidence_unit_space_ref_attempt_ref_knowledge_version_ref_fkey FOREIGN KEY (space_ref, attempt_ref, knowledge_version_ref) REFERENCES kb_control.build_attempt(space_ref, attempt_ref, knowledge_version_ref);


--
-- Name: evidence_unit evidence_unit_space_ref_knowledge_version_ref_attempt_ref__fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.evidence_unit
    ADD CONSTRAINT evidence_unit_space_ref_knowledge_version_ref_attempt_ref__fkey FOREIGN KEY (space_ref, knowledge_version_ref, attempt_ref, material_ref, parent_unit_ref) REFERENCES kb_catalog.evidence_unit(space_ref, knowledge_version_ref, attempt_ref, material_ref, evidence_unit_ref);


--
-- Name: evidence_unit evidence_unit_space_ref_material_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.evidence_unit
    ADD CONSTRAINT evidence_unit_space_ref_material_ref_fkey FOREIGN KEY (space_ref, material_ref) REFERENCES kb_catalog.material(space_ref, material_ref);


--
-- Name: freshness_snapshot freshness_snapshot_space_ref_knowledge_version_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.freshness_snapshot
    ADD CONSTRAINT freshness_snapshot_space_ref_knowledge_version_ref_fkey FOREIGN KEY (space_ref, knowledge_version_ref) REFERENCES kb_control.knowledge_version(space_ref, knowledge_version_ref);


--
-- Name: identifier_alias identifier_alias_space_ref_material_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.identifier_alias
    ADD CONSTRAINT identifier_alias_space_ref_material_ref_fkey FOREIGN KEY (space_ref, material_ref) REFERENCES kb_catalog.material(space_ref, material_ref);


--
-- Name: identifier_alias identifier_alias_space_ref_source_version_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.identifier_alias
    ADD CONSTRAINT identifier_alias_space_ref_source_version_ref_fkey FOREIGN KEY (space_ref, source_version_ref) REFERENCES kb_catalog.source_version(space_ref, source_version_ref);


--
-- Name: import_package import_package_space_ref_processing_operation_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.import_package
    ADD CONSTRAINT import_package_space_ref_processing_operation_ref_fkey FOREIGN KEY (space_ref, processing_operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref);


--
-- Name: import_package import_package_space_ref_terminal_operation_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.import_package
    ADD CONSTRAINT import_package_space_ref_terminal_operation_ref_fkey FOREIGN KEY (space_ref, terminal_operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref);


--
-- Name: malware_scan_result malware_scan_result_space_ref_source_object_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.malware_scan_result
    ADD CONSTRAINT malware_scan_result_space_ref_source_object_ref_fkey FOREIGN KEY (space_ref, source_object_ref) REFERENCES kb_catalog.source_object(space_ref, source_object_ref);


--
-- Name: material_acl_binding material_acl_binding_space_ref_acl_policy_ref_acl_policy_v_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.material_acl_binding
    ADD CONSTRAINT material_acl_binding_space_ref_acl_policy_ref_acl_policy_v_fkey FOREIGN KEY (space_ref, acl_policy_ref, acl_policy_version) REFERENCES kb_control.acl_policy(space_ref, acl_policy_ref, policy_version);


--
-- Name: material_acl_binding material_acl_binding_space_ref_material_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.material_acl_binding
    ADD CONSTRAINT material_acl_binding_space_ref_material_ref_fkey FOREIGN KEY (space_ref, material_ref) REFERENCES kb_catalog.material(space_ref, material_ref);


--
-- Name: material_acl_binding material_acl_binding_space_ref_updated_operation_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.material_acl_binding
    ADD CONSTRAINT material_acl_binding_space_ref_updated_operation_ref_fkey FOREIGN KEY (space_ref, updated_operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref);


--
-- Name: material material_space_ref_canonical_document_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.material
    ADD CONSTRAINT material_space_ref_canonical_document_ref_fkey FOREIGN KEY (space_ref, canonical_document_ref) REFERENCES kb_catalog.canonical_document(space_ref, canonical_document_ref);


--
-- Name: material material_space_ref_source_version_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.material
    ADD CONSTRAINT material_space_ref_source_version_ref_fkey FOREIGN KEY (space_ref, source_version_ref) REFERENCES kb_catalog.source_version(space_ref, source_version_ref);


--
-- Name: retrieval_manifest retrieval_manifest_space_ref_attempt_ref_knowledge_version_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.retrieval_manifest
    ADD CONSTRAINT retrieval_manifest_space_ref_attempt_ref_knowledge_version_fkey FOREIGN KEY (space_ref, attempt_ref, knowledge_version_ref) REFERENCES kb_control.build_attempt(space_ref, attempt_ref, knowledge_version_ref);


--
-- Name: retrieval_manifest retrieval_manifest_space_ref_knowledge_version_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.retrieval_manifest
    ADD CONSTRAINT retrieval_manifest_space_ref_knowledge_version_ref_fkey FOREIGN KEY (space_ref, knowledge_version_ref) REFERENCES kb_control.knowledge_version(space_ref, knowledge_version_ref);


--
-- Name: source source_current_version_same_source_fk; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.source
    ADD CONSTRAINT source_current_version_same_source_fk FOREIGN KEY (space_ref, source_ref, current_source_version_ref) REFERENCES kb_catalog.source_version(space_ref, source_ref, source_version_ref) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: source_object source_object_space_ref_source_version_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.source_object
    ADD CONSTRAINT source_object_space_ref_source_version_ref_fkey FOREIGN KEY (space_ref, source_version_ref) REFERENCES kb_catalog.source_version(space_ref, source_version_ref);

ALTER TABLE ONLY kb_catalog.source_object
    ADD CONSTRAINT source_object_directory_policy_fkey
    FOREIGN KEY (space_ref, directory_acl_policy_ref, directory_acl_policy_version)
    REFERENCES kb_control.acl_policy(space_ref, acl_policy_ref, policy_version);


--
-- Name: source source_space_ref_created_operation_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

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



--
-- Name: source_version source_version_space_ref_import_package_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.source_version
    ADD CONSTRAINT source_version_rights_confirmation_fkey FOREIGN KEY (space_ref, rights_confirmation_operation_ref)
        REFERENCES kb_control.operation(space_ref, operation_ref);
ALTER TABLE ONLY kb_catalog.source_version
    ADD CONSTRAINT source_version_space_ref_import_package_ref_fkey FOREIGN KEY (space_ref, import_package_ref) REFERENCES kb_catalog.import_package(space_ref, import_package_ref);


--
-- Name: source_version source_version_space_ref_source_ref_fkey; Type: FK CONSTRAINT; Schema: kb_catalog; Owner: kb_catalog_owner
--

ALTER TABLE ONLY kb_catalog.source_version
    ADD CONSTRAINT source_version_space_ref_source_ref_fkey FOREIGN KEY (space_ref, source_ref) REFERENCES kb_catalog.source(space_ref, source_ref) DEFERRABLE INITIALLY DEFERRED;



SET LOCAL ROLE kb_control_owner;
--
-- Name: access_change access_change_space_ref_fkey; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.access_change
    ADD CONSTRAINT access_change_space_ref_fkey FOREIGN KEY (space_ref) REFERENCES kb_control.space_registry(space_ref);


--
-- Name: access_change access_change_space_ref_operation_ref_fkey; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.access_change
    ADD CONSTRAINT access_change_space_ref_operation_ref_fkey FOREIGN KEY (space_ref, operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref);


--
-- Name: acl_policy acl_policy_space_ref_fkey; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.acl_policy
    ADD CONSTRAINT acl_policy_space_ref_fkey FOREIGN KEY (space_ref) REFERENCES kb_control.space_registry(space_ref);


--
-- Name: backup_set backup_set_created_operation_ref_fkey; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.backup_set
    ADD CONSTRAINT backup_set_created_operation_ref_fkey FOREIGN KEY (created_operation_ref) REFERENCES kb_control.operation(operation_ref);


--
-- Name: build_attempt build_attempt_retrieval_manifest_same_space_fk; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.build_attempt
    ADD CONSTRAINT build_attempt_retrieval_manifest_same_space_fk FOREIGN KEY (space_ref, retrieval_manifest_ref) REFERENCES kb_catalog.retrieval_manifest(space_ref, retrieval_manifest_ref) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: build_attempt build_attempt_space_ref_created_operation_ref_fkey; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.build_attempt
    ADD CONSTRAINT build_attempt_space_ref_created_operation_ref_fkey FOREIGN KEY (space_ref, created_operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref);


--
-- Name: build_attempt build_attempt_space_ref_knowledge_version_ref_fkey; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.build_attempt
    ADD CONSTRAINT build_attempt_space_ref_knowledge_version_ref_fkey FOREIGN KEY (space_ref, knowledge_version_ref) REFERENCES kb_control.knowledge_version(space_ref, knowledge_version_ref);


--
-- Name: deletion_obligation deletion_obligation_outbox_ref_fkey; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.deletion_obligation
    ADD CONSTRAINT deletion_obligation_outbox_ref_fkey FOREIGN KEY (outbox_ref) REFERENCES kb_control.outbox(outbox_ref);


--
-- Name: deletion_obligation deletion_obligation_space_ref_created_operation_ref_fkey; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.deletion_obligation
    ADD CONSTRAINT deletion_obligation_space_ref_created_operation_ref_fkey FOREIGN KEY (space_ref, created_operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref);


--
-- Name: knowledge_version knowledge_version_accepted_attempt_same_space_fk; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.knowledge_version
    ADD CONSTRAINT knowledge_version_accepted_attempt_same_space_fk FOREIGN KEY (space_ref, accepted_attempt_ref, knowledge_version_ref) REFERENCES kb_control.build_attempt(space_ref, attempt_ref, knowledge_version_ref) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: knowledge_version knowledge_version_space_ref_created_operation_ref_fkey; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.knowledge_version
    ADD CONSTRAINT knowledge_version_space_ref_created_operation_ref_fkey FOREIGN KEY (space_ref, created_operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref);


--
-- Name: knowledge_version knowledge_version_space_ref_fkey; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.knowledge_version
    ADD CONSTRAINT knowledge_version_space_ref_fkey FOREIGN KEY (space_ref) REFERENCES kb_control.space_registry(space_ref);


--
-- Name: operation operation_import_retry_previous_fk; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.operation
    ADD CONSTRAINT operation_import_retry_previous_fk FOREIGN KEY (space_ref, import_retry_previous_operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref) ON DELETE RESTRICT;


--
-- Name: operation operation_space_fk; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.operation
    ADD CONSTRAINT operation_space_fk FOREIGN KEY (space_ref) REFERENCES kb_control.space_registry(space_ref) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: outbox outbox_operation_ref_fkey; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.outbox
    ADD CONSTRAINT outbox_operation_ref_fkey FOREIGN KEY (operation_ref) REFERENCES kb_control.operation(operation_ref);


--
-- Name: outbox outbox_space_ref_operation_ref_fkey; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.outbox
    ADD CONSTRAINT outbox_space_ref_operation_ref_fkey FOREIGN KEY (space_ref, operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: recovery_check recovery_check_backup_set_ref_fkey; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.recovery_check
    ADD CONSTRAINT recovery_check_backup_set_ref_fkey FOREIGN KEY (backup_set_ref) REFERENCES kb_control.backup_set(backup_set_ref);


--
-- Name: recovery_check recovery_check_created_operation_ref_fkey; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.recovery_check
    ADD CONSTRAINT recovery_check_created_operation_ref_fkey FOREIGN KEY (created_operation_ref) REFERENCES kb_control.operation(operation_ref);


--
-- Name: space_registry space_active_version_same_space_fk; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.space_registry
    ADD CONSTRAINT space_active_version_same_space_fk FOREIGN KEY (space_ref, active_knowledge_version_ref) REFERENCES kb_control.knowledge_version(space_ref, knowledge_version_ref) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: space_registry space_created_operation_same_space_fk; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.space_registry
    ADD CONSTRAINT space_created_operation_same_space_fk FOREIGN KEY (space_ref, created_operation_ref) REFERENCES kb_control.operation(space_ref, operation_ref) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: space_registry space_predecessor_fk; Type: FK CONSTRAINT; Schema: kb_control; Owner: kb_control_owner
--

ALTER TABLE ONLY kb_control.space_registry
    ADD CONSTRAINT space_predecessor_fk FOREIGN KEY (predecessor_space_ref) REFERENCES kb_control.space_registry(space_ref);



SET LOCAL ROLE kb_catalog_owner;
--

SET LOCAL ROLE kb_control_owner;
ALTER TABLE kb_control.cas_publication ADD CONSTRAINT cas_publication_operation_fkey
    FOREIGN KEY(space_ref,operation_ref) REFERENCES kb_control.operation(space_ref,operation_ref);
ALTER TABLE kb_control.cas_object_lifecycle ADD CONSTRAINT cas_object_lifecycle_space_fkey
    FOREIGN KEY(space_ref) REFERENCES kb_control.space_registry(space_ref);
ALTER TABLE kb_control.cas_object_lifecycle ADD CONSTRAINT cas_object_lifecycle_outbox_fkey
    FOREIGN KEY(space_ref,reclaim_outbox_ref) REFERENCES kb_control.outbox(space_ref,outbox_ref);
ALTER TABLE kb_control.cas_publication_object ADD CONSTRAINT cas_publication_object_publication_fkey
    FOREIGN KEY(publication_ref,space_ref) REFERENCES kb_control.cas_publication(publication_ref,space_ref);
ALTER TABLE kb_control.cas_publication_object ADD CONSTRAINT cas_publication_object_lifecycle_fkey
    FOREIGN KEY(space_ref,object_digest,size_bytes) REFERENCES kb_control.cas_object_lifecycle(space_ref,object_digest,size_bytes);
RESET ROLE;

SET LOCAL ROLE kb_catalog_owner;
