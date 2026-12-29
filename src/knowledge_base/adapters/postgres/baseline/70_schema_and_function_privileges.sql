-- Name: SCHEMA kb_catalog; Type: ACL; Schema: -; Owner: kb_catalog_owner
--




SET LOCAL ROLE kb_control_owner;
--
-- Name: SCHEMA kb_control; Type: ACL; Schema: -; Owner: kb_control_owner
--




SET LOCAL ROLE kb_catalog_owner;
--
-- Name: TABLE import_package; Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

GRANT MAINTAIN ON TABLE kb_catalog.import_package TO kb_control_service;


--
-- Name: FUNCTION advance_import_package_processing(p_space_ref uuid, p_import_package_ref uuid, p_expected_revision bigint, p_processing_claim_ref uuid, p_next_stage text, p_processing_claim_expires_at timestamp with time zone, p_terminal_state text, p_failure_codes text[]); Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

REVOKE ALL ON FUNCTION kb_catalog.advance_import_package_processing(p_space_ref uuid, p_import_package_ref uuid, p_expected_revision bigint, p_processing_claim_ref uuid, p_next_stage text, p_processing_claim_expires_at timestamp with time zone, p_terminal_state text, p_failure_codes text[]) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_catalog.advance_import_package_processing(p_space_ref uuid, p_import_package_ref uuid, p_expected_revision bigint, p_processing_claim_ref uuid, p_next_stage text, p_processing_claim_expires_at timestamp with time zone, p_terminal_state text, p_failure_codes text[]) TO kb_control_owner;


--
-- Name: TABLE source; Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

GRANT MAINTAIN ON TABLE kb_catalog.source TO kb_control_service;


--
-- Name: FUNCTION apply_source_access_state(p_space_ref uuid, p_source_ref uuid, p_new_access_state text); Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

REVOKE ALL ON FUNCTION kb_catalog.apply_source_access_state(p_space_ref uuid, p_source_ref uuid, p_new_access_state text) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_catalog.apply_source_access_state(p_space_ref uuid, p_source_ref uuid, p_new_access_state text) TO kb_control_owner;


--
-- Name: TABLE material_acl_binding; Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

GRANT MAINTAIN ON TABLE kb_catalog.material_acl_binding TO kb_control_service;


--
-- Name: FUNCTION assign_material_policy(p_space_ref uuid, p_material_ref uuid, p_acl_policy_ref uuid, p_acl_policy_version bigint, p_effective_access_revision bigint, p_operation_ref uuid); Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

REVOKE ALL ON FUNCTION kb_catalog.assign_material_policy(p_space_ref uuid, p_material_ref uuid, p_acl_policy_ref uuid, p_acl_policy_version bigint, p_effective_access_revision bigint, p_operation_ref uuid) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_catalog.assign_material_policy(p_space_ref uuid, p_material_ref uuid, p_acl_policy_ref uuid, p_acl_policy_version bigint, p_effective_access_revision bigint, p_operation_ref uuid) TO kb_control_owner;


--
-- Name: FUNCTION begin_import_package_processing(p_space_ref uuid, p_import_package_ref uuid, p_manifest_canonical_bytes bytea, p_manifest_digest_input_canonical_bytes bytea, p_manifest_digest bytea, p_processing_claim_ref uuid, p_processing_claim_expires_at timestamp with time zone, p_processing_operation_ref uuid); Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

REVOKE ALL ON FUNCTION kb_catalog.begin_import_package_processing(p_space_ref uuid, p_import_package_ref uuid, p_manifest_canonical_bytes bytea, p_manifest_digest_input_canonical_bytes bytea, p_manifest_digest bytea, p_processing_claim_ref uuid, p_processing_claim_expires_at timestamp with time zone, p_processing_operation_ref uuid) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_catalog.begin_import_package_processing(p_space_ref uuid, p_import_package_ref uuid, p_manifest_canonical_bytes bytea, p_manifest_digest_input_canonical_bytes bytea, p_manifest_digest bytea, p_processing_claim_ref uuid, p_processing_claim_expires_at timestamp with time zone, p_processing_operation_ref uuid) TO kb_control_owner;


--
-- Name: FUNCTION canonical_json_v1(document jsonb); Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

REVOKE ALL ON FUNCTION kb_catalog.canonical_json_v1(document jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_catalog.canonical_json_v1(document jsonb) TO kb_control_owner;


--
-- Name: FUNCTION finish_import_package_processing(commit jsonb); Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

REVOKE ALL ON FUNCTION kb_catalog.finish_import_package_processing(commit jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_catalog.finish_import_package_processing(commit jsonb) TO kb_control_owner;


--
-- Name: FUNCTION process_catalog_deletion_v1(p_operation_code text, p_space_ref uuid, p_trigger_object_kind text, p_trigger_object_ref text, p_outbox_ref uuid, p_obligation_ref uuid, p_target_kind text, p_target_ref text); Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

REVOKE ALL ON FUNCTION kb_catalog.process_catalog_deletion_v1(p_operation_code text, p_space_ref uuid, p_trigger_object_kind text, p_trigger_object_ref text, p_outbox_ref uuid, p_obligation_ref uuid, p_target_kind text, p_target_ref text) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_catalog.process_catalog_deletion_v1(p_operation_code text, p_space_ref uuid, p_trigger_object_kind text, p_trigger_object_ref text, p_outbox_ref uuid, p_obligation_ref uuid, p_target_kind text, p_target_ref text) TO kb_control_owner;


--
-- Name: FUNCTION read_backup_import_manifest_v1(p_space_ref uuid, p_import_package_ref uuid); Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

REVOKE ALL ON FUNCTION kb_catalog.read_backup_import_manifest_v1(p_space_ref uuid, p_import_package_ref uuid) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_catalog.read_backup_import_manifest_v1(p_space_ref uuid, p_import_package_ref uuid) TO kb_control_owner;


--
-- Name: FUNCTION read_deletion_content_references_v1(p_space_ref uuid, p_digests bytea[]); Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

REVOKE ALL ON FUNCTION kb_catalog.read_deletion_content_references_v1(p_space_ref uuid, p_digests bytea[]) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_catalog.read_deletion_content_references_v1(p_space_ref uuid, p_digests bytea[]) TO kb_control_owner;


--
-- Name: FUNCTION read_import_retry_candidate_v1(p_space_ref uuid, p_manifest_digest bytea); Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

REVOKE ALL ON FUNCTION kb_catalog.read_import_retry_candidate_v1(p_space_ref uuid, p_manifest_digest bytea) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_catalog.read_import_retry_candidate_v1(p_space_ref uuid, p_manifest_digest bytea) TO kb_control_owner;


--
-- Name: FUNCTION resolve_source_currentness_v1(p_space_ref uuid, p_observed_at timestamp with time zone); Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

REVOKE ALL ON FUNCTION kb_catalog.resolve_source_currentness_v1(p_space_ref uuid, p_observed_at timestamp with time zone) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_catalog.resolve_source_currentness_v1(p_space_ref uuid, p_observed_at timestamp with time zone) TO kb_control_owner;


--
-- Name: FUNCTION validate_non_retrievable_segments_v1(p_space_ref uuid, p_raw bytea); Type: ACL; Schema: kb_catalog; Owner: kb_catalog_owner
--

REVOKE ALL ON FUNCTION kb_catalog.validate_non_retrievable_segments_v1(p_space_ref uuid, p_raw bytea) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_catalog.validate_non_retrievable_segments_v1(p_space_ref uuid, p_raw bytea) TO kb_control_owner;



SET LOCAL ROLE kb_control_owner;
--
-- Name: FUNCTION advance_import_package(p_space_ref uuid, p_import_package_ref uuid, p_expected_revision bigint, p_processing_claim_ref uuid, p_next_stage text, p_processing_claim_expires_at timestamp with time zone, p_terminal_state text, p_failure_codes text[], p_failure_details jsonb); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.advance_import_package(p_space_ref uuid, p_import_package_ref uuid, p_expected_revision bigint, p_processing_claim_ref uuid, p_next_stage text, p_processing_claim_expires_at timestamp with time zone, p_terminal_state text, p_failure_codes text[], p_failure_details jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.advance_import_package(p_space_ref uuid, p_import_package_ref uuid, p_expected_revision bigint, p_processing_claim_ref uuid, p_next_stage text, p_processing_claim_expires_at timestamp with time zone, p_terminal_state text, p_failure_codes text[], p_failure_details jsonb) TO kb_import_build_service;


--
-- Name: FUNCTION application_deletion_pending_v1(p_space_ref uuid); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.application_deletion_pending_v1(p_space_ref uuid) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.application_deletion_pending_v1(p_space_ref uuid) TO kb_query_reader;


--
-- Name: FUNCTION apply_administrative_command_v1(p_action_code text, p_operation_ref uuid, p_space_ref uuid, p_command_type text, p_request_digest bytea, p_caller_uid bigint, p_expected_access_revision bigint, p_payload jsonb, p_verified_internal_context jsonb, p_space_inventory_canonical_bytes bytea, p_source_inventory_canonical_bytes bytea, p_artifact_inventory_canonical_bytes bytea, p_build_request_canonical_bytes bytea, p_vector_profile_digest bytea, p_authority jsonb, p_model_binding jsonb); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.apply_administrative_command_v1(p_action_code text, p_operation_ref uuid, p_space_ref uuid, p_command_type text, p_request_digest bytea, p_caller_uid bigint, p_expected_access_revision bigint, p_payload jsonb, p_verified_internal_context jsonb, p_space_inventory_canonical_bytes bytea, p_source_inventory_canonical_bytes bytea, p_artifact_inventory_canonical_bytes bytea, p_build_request_canonical_bytes bytea, p_vector_profile_digest bytea, p_authority jsonb, p_model_binding jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.apply_administrative_command_v1(p_action_code text, p_operation_ref uuid, p_space_ref uuid, p_command_type text, p_request_digest bytea, p_caller_uid bigint, p_expected_access_revision bigint, p_payload jsonb, p_verified_internal_context jsonb, p_space_inventory_canonical_bytes bytea, p_source_inventory_canonical_bytes bytea, p_artifact_inventory_canonical_bytes bytea, p_build_request_canonical_bytes bytea, p_vector_profile_digest bytea, p_authority jsonb, p_model_binding jsonb) TO kb_control_service;


--
-- Name: FUNCTION canonical_access_change_record_v1(document jsonb); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.canonical_access_change_record_v1(document jsonb) FROM PUBLIC;


--
-- Name: FUNCTION canonical_application_deletion_result_v1(document jsonb); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.canonical_application_deletion_result_v1(document jsonb) FROM PUBLIC;


--
-- Name: FUNCTION canonical_application_interruption_v1(document jsonb); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.canonical_application_interruption_v1(document jsonb) FROM PUBLIC;


--
-- Name: FUNCTION claim_build_attempt(p_action_code text, p_operation_ref uuid, p_space_ref uuid, p_attempt_ref uuid, p_worker_start_ref uuid, p_heartbeat_boottime_ns bigint, p_after_material_ref uuid); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.claim_build_attempt(p_action_code text, p_operation_ref uuid, p_space_ref uuid, p_attempt_ref uuid, p_worker_start_ref uuid, p_heartbeat_boottime_ns bigint, p_after_material_ref uuid) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.claim_build_attempt(p_action_code text, p_operation_ref uuid, p_space_ref uuid, p_attempt_ref uuid, p_worker_start_ref uuid, p_heartbeat_boottime_ns bigint, p_after_material_ref uuid) TO kb_import_build_service;


--
-- Name: FUNCTION claim_import_package(p_space_ref uuid, p_import_package_ref uuid, p_manifest_canonical_bytes bytea, p_manifest_digest_input_canonical_bytes bytea, p_manifest_digest bytea, p_processing_claim_ref uuid, p_processing_claim_expires_at timestamp with time zone, p_processing_operation_ref uuid); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.claim_import_package(p_space_ref uuid, p_import_package_ref uuid, p_manifest_canonical_bytes bytea, p_manifest_digest_input_canonical_bytes bytea, p_manifest_digest bytea, p_processing_claim_ref uuid, p_processing_claim_expires_at timestamp with time zone, p_processing_operation_ref uuid) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.claim_import_package(p_space_ref uuid, p_import_package_ref uuid, p_manifest_canonical_bytes bytea, p_manifest_digest_input_canonical_bytes bytea, p_manifest_digest bytea, p_processing_claim_ref uuid, p_processing_claim_expires_at timestamp with time zone, p_processing_operation_ref uuid) TO kb_import_build_service;


--
-- Name: TABLE outbox; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

GRANT MAINTAIN ON TABLE kb_control.outbox TO kb_control_service;


--
-- Name: FUNCTION claim_outbox_task_v1(p_action_code text, p_task_type text, p_caller_uid bigint); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.claim_outbox_task_v1(p_action_code text, p_task_type text, p_caller_uid bigint) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.claim_outbox_task_v1(p_action_code text, p_task_type text, p_caller_uid bigint) TO kb_control_service;


--
-- Name: FUNCTION commit_import_package(commit jsonb); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.commit_import_package(commit jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.commit_import_package(commit jsonb) TO kb_import_build_service;


--
-- Name: TABLE build_attempt; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--



--
-- Name: COLUMN build_attempt.space_ref; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--



--
-- Name: COLUMN build_attempt.attempt_ref; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--



--
-- Name: COLUMN build_attempt.knowledge_version_ref; Type: ACL; Schema: kb_control; Owner: kb_control_owner
--



--
-- Name: FUNCTION complete_build_attempt(commit jsonb, p_succeeded boolean, p_failure_code text); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.complete_build_attempt(commit jsonb, p_succeeded boolean, p_failure_code text) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.complete_build_attempt(commit jsonb, p_succeeded boolean, p_failure_code text) TO kb_import_build_service;
GRANT ALL ON FUNCTION kb_control.complete_build_attempt(commit jsonb, p_succeeded boolean, p_failure_code text) TO kb_control_service;


--
-- Name: FUNCTION complete_outbox_task_v1(p_outbox_ref uuid, p_terminal_state text, p_external_result_digest bytea, p_verified_result jsonb, p_verified_persistence_bytes bytea, p_next_attempt_at timestamp with time zone); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.complete_outbox_task_v1(p_outbox_ref uuid, p_terminal_state text, p_external_result_digest bytea, p_verified_result jsonb, p_verified_persistence_bytes bytea, p_next_attempt_at timestamp with time zone) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.complete_outbox_task_v1(p_outbox_ref uuid, p_terminal_state text, p_external_result_digest bytea, p_verified_result jsonb, p_verified_persistence_bytes bytea, p_next_attempt_at timestamp with time zone) TO kb_control_service;


--
-- Name: FUNCTION finalize_access_change_publish_v1(p_space_ref uuid, p_operation_ref uuid, p_outbox_ref uuid, p_external_result_digest bytea); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.finalize_access_change_publish_v1(p_space_ref uuid, p_operation_ref uuid, p_outbox_ref uuid, p_external_result_digest bytea) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.finalize_access_change_publish_v1(p_space_ref uuid, p_operation_ref uuid, p_outbox_ref uuid, p_external_result_digest bytea) TO kb_control_service;


--
-- Name: FUNCTION governed_deletion_context_v1(p_task kb_control.outbox); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.governed_deletion_context_v1(p_task kb_control.outbox) FROM PUBLIC;


--
-- Name: FUNCTION heartbeat_import_package(p_space_ref uuid, p_import_package_ref uuid, p_expected_revision bigint, p_processing_claim_ref uuid, p_processing_claim_expires_at timestamp with time zone); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.heartbeat_import_package(p_space_ref uuid, p_import_package_ref uuid, p_expected_revision bigint, p_processing_claim_ref uuid, p_processing_claim_expires_at timestamp with time zone) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.heartbeat_import_package(p_space_ref uuid, p_import_package_ref uuid, p_expected_revision bigint, p_processing_claim_ref uuid, p_processing_claim_expires_at timestamp with time zone) TO kb_import_build_service;


--
-- Name: FUNCTION list_governed_content_targets_v1(p_space_ref uuid, p_trigger_object_kind text, p_trigger_object_ref text, p_observed_at timestamp with time zone); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.list_governed_content_targets_v1(p_space_ref uuid, p_trigger_object_kind text, p_trigger_object_ref text, p_observed_at timestamp with time zone) FROM PUBLIC;


--
-- Name: FUNCTION list_governed_deletion_targets_v1(p_space_ref uuid, p_trigger_object_kind text, p_trigger_object_ref text, p_observed_at timestamp with time zone); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.list_governed_deletion_targets_v1(p_space_ref uuid, p_trigger_object_kind text, p_trigger_object_ref text, p_observed_at timestamp with time zone) FROM PUBLIC;


--
-- Name: FUNCTION local_deletion_context_v1(p_task kb_control.outbox); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.local_deletion_context_v1(p_task kb_control.outbox) FROM PUBLIC;


--
-- Name: FUNCTION postgres_deletion_files_v1(p_relations oid[]); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.postgres_deletion_files_v1(p_relations oid[]) FROM PUBLIC;


--
-- Name: FUNCTION preserve_build_request_identity_v1(); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.preserve_build_request_identity_v1() FROM PUBLIC;


--
-- Name: FUNCTION preserve_postgres_retirement_identity_v1(); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.preserve_postgres_retirement_identity_v1() FROM PUBLIC;


--
-- Name: FUNCTION read_access_state_v1(); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.read_access_state_v1() FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.read_access_state_v1() TO kb_query_reader, kb_control_service;


--
-- Name: FUNCTION read_application_terminal_task_v1(p_outbox_ref uuid, p_attempt_count bigint); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.read_application_terminal_task_v1(p_outbox_ref uuid, p_attempt_count bigint) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.read_application_terminal_task_v1(p_outbox_ref uuid, p_attempt_count bigint) TO kb_control_service;


--
-- Name: FUNCTION read_backup_import_manifests_v1(p_operation_ref uuid); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.read_backup_import_manifests_v1(p_operation_ref uuid) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.read_backup_import_manifests_v1(p_operation_ref uuid) TO kb_control_service;


--
-- Name: FUNCTION read_build_finalization_v1(p_operation_ref uuid, p_attempt_ref uuid, p_record_kind text, p_after_ref uuid, p_after_material_ref uuid); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.read_build_finalization_v1(p_operation_ref uuid, p_attempt_ref uuid, p_record_kind text, p_after_ref uuid, p_after_material_ref uuid) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.read_build_finalization_v1(p_operation_ref uuid, p_attempt_ref uuid, p_record_kind text, p_after_ref uuid, p_after_material_ref uuid) TO kb_control_service;


--
-- Name: FUNCTION read_evaluation_governance_v1(p_target jsonb, p_source_version_ref uuid); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.read_evaluation_governance_v1(p_target jsonb, p_source_version_ref uuid) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.read_evaluation_governance_v1(p_target jsonb, p_source_version_ref uuid) TO kb_query_reader;


--
-- Name: FUNCTION read_evaluation_identifier_candidates_v1(p_target jsonb, p_identifier text, p_user_account_ref text, p_organization_context_ref text, p_department_refs text[], p_position_refs text[], p_scope_refs text[]); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.read_evaluation_identifier_candidates_v1(p_target jsonb, p_identifier text, p_identity_source text, p_user_account_ref text, p_organization_context_ref text, p_department_refs text[], p_position_refs text[], p_scope_refs text[], p_source_refs uuid[], p_material_refs uuid[]) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.read_evaluation_identifier_candidates_v1(p_target jsonb, p_identifier text, p_identity_source text, p_user_account_ref text, p_organization_context_ref text, p_department_refs text[], p_position_refs text[], p_scope_refs text[], p_source_refs uuid[], p_material_refs uuid[]) TO kb_query_reader;


--
-- Name: FUNCTION read_evaluation_reauthorization_v1(p_target jsonb, p_scope jsonb, p_purpose text, p_original_access_revision bigint, p_materials jsonb, p_evidence_refs uuid[], p_alias_refs uuid[]); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.read_evaluation_reauthorization_v1(p_target jsonb, p_scope jsonb, p_purpose text, p_original_access_revision bigint, p_materials jsonb, p_evidence_refs uuid[], p_alias_refs uuid[]) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.read_evaluation_reauthorization_v1(p_target jsonb, p_scope jsonb, p_purpose text, p_original_access_revision bigint, p_materials jsonb, p_evidence_refs uuid[], p_alias_refs uuid[]) TO kb_query_reader;


--
-- Name: FUNCTION read_evaluation_target_v1(p_target jsonb); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.read_evaluation_target_v1(p_target jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.read_evaluation_target_v1(p_target jsonb) TO kb_query_reader;


--
-- Name: FUNCTION read_one_shot_terminal_task_v1(p_outbox_ref uuid, p_attempt_count bigint); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.read_one_shot_terminal_task_v1(p_outbox_ref uuid, p_attempt_count bigint) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.read_one_shot_terminal_task_v1(p_outbox_ref uuid, p_attempt_count bigint) TO kb_control_service;


--
-- Name: FUNCTION read_operation_status_v1(p_operation_ref uuid); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.read_operation_status_v1(p_operation_ref uuid, p_authority jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.read_operation_status_v1(p_operation_ref uuid, p_authority jsonb) TO kb_control_service;


--
-- Name: FUNCTION read_postgres_deletion_v1(p_outbox_ref uuid, p_operation_ref uuid, p_attempt_count bigint, p_exact_payload jsonb); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.read_postgres_deletion_v1(p_outbox_ref uuid, p_operation_ref uuid, p_attempt_count bigint, p_exact_payload jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.read_postgres_deletion_v1(p_outbox_ref uuid, p_operation_ref uuid, p_attempt_count bigint, p_exact_payload jsonb) TO kb_control_service;


--
-- Name: FUNCTION read_query_governance_core_v1(p_knowledge_version_ref uuid, p_evaluation_target jsonb, p_source_version_ref uuid); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.read_query_governance_core_v1(p_knowledge_version_ref uuid, p_evaluation_target jsonb, p_source_version_ref uuid) FROM PUBLIC;


--
-- Name: FUNCTION read_query_governance_v1(p_knowledge_version_ref uuid); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.read_query_governance_v1(p_knowledge_version_ref uuid) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.read_query_governance_v1(p_knowledge_version_ref uuid) TO kb_query_reader;


--
-- Name: FUNCTION read_query_identifier_candidates_core_v1(p_knowledge_version_ref uuid, p_identifier text, p_user_account_ref text, p_organization_context_ref text, p_department_refs text[], p_position_refs text[], p_scope_refs text[], p_evaluation_target jsonb); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.read_query_identifier_candidates_core_v1(p_knowledge_version_ref uuid, p_identifier text, p_identity_source text, p_user_account_ref text, p_organization_context_ref text, p_department_refs text[], p_position_refs text[], p_scope_refs text[], p_evaluation_target jsonb, p_source_refs uuid[], p_material_refs uuid[]) FROM PUBLIC;


--
-- Name: FUNCTION read_query_identifier_candidates_v1(p_knowledge_version_ref uuid, p_identifier text, p_user_account_ref text, p_organization_context_ref text, p_department_refs text[], p_position_refs text[], p_scope_refs text[]); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.read_query_identifier_candidates_v1(p_knowledge_version_ref uuid, p_identifier text, p_identity_source text, p_user_account_ref text, p_organization_context_ref text, p_department_refs text[], p_position_refs text[], p_scope_refs text[], p_source_refs uuid[], p_material_refs uuid[]) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.read_query_identifier_candidates_v1(p_knowledge_version_ref uuid, p_identifier text, p_identity_source text, p_user_account_ref text, p_organization_context_ref text, p_department_refs text[], p_position_refs text[], p_scope_refs text[], p_source_refs uuid[], p_material_refs uuid[]) TO kb_query_reader;


--
-- Name: FUNCTION read_query_reauthorization_core_v1(p_space_ref uuid, p_scope jsonb, p_knowledge_version_ref uuid, p_purpose text, p_original_access_revision bigint, p_materials jsonb, p_evidence_refs uuid[], p_alias_refs uuid[], p_evaluation_target jsonb); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.read_query_reauthorization_core_v1(p_space_ref uuid, p_scope jsonb, p_knowledge_version_ref uuid, p_purpose text, p_original_access_revision bigint, p_materials jsonb, p_evidence_refs uuid[], p_alias_refs uuid[], p_evaluation_target jsonb) FROM PUBLIC;


--
-- Name: FUNCTION read_query_reauthorization_v1(p_space_ref uuid, p_scope jsonb, p_knowledge_version_ref uuid, p_purpose text, p_original_access_revision bigint, p_materials jsonb, p_evidence_refs uuid[], p_alias_refs uuid[]); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.read_query_reauthorization_v1(p_space_ref uuid, p_scope jsonb, p_knowledge_version_ref uuid, p_purpose text, p_original_access_revision bigint, p_materials jsonb, p_evidence_refs uuid[], p_alias_refs uuid[]) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.read_query_reauthorization_v1(p_space_ref uuid, p_scope jsonb, p_knowledge_version_ref uuid, p_purpose text, p_original_access_revision bigint, p_materials jsonb, p_evidence_refs uuid[], p_alias_refs uuid[]) TO kb_query_reader;


--
-- Name: FUNCTION record_postgres_deletion_retirement_v1(p_outbox_ref uuid, p_operation_ref uuid, p_attempt_count bigint, p_exact_payload jsonb); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.record_postgres_deletion_retirement_v1(p_outbox_ref uuid, p_operation_ref uuid, p_attempt_count bigint, p_exact_payload jsonb) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.record_postgres_deletion_retirement_v1(p_outbox_ref uuid, p_operation_ref uuid, p_attempt_count bigint, p_exact_payload jsonb) TO kb_control_service;


--
-- Name: FUNCTION require_application_interruption_v1(p_task kb_control.outbox, p_result jsonb, p_result_digest bytea); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.require_application_interruption_v1(p_task kb_control.outbox, p_result jsonb, p_result_digest bytea) FROM PUBLIC;


--
-- Name: FUNCTION require_evaluation_target_v1(p_target jsonb); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.require_evaluation_target_v1(p_target jsonb) FROM PUBLIC;


--
-- Name: FUNCTION require_governed_deletion_writer_exclusion_v1(p_space_ref uuid); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.require_governed_deletion_writer_exclusion_v1(p_space_ref uuid) FROM PUBLIC;


--
-- Name: FUNCTION require_import_retry_identity_immutable_v1(); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.require_import_retry_identity_immutable_v1() FROM PUBLIC;


--
-- Name: FUNCTION resolve_knowledge_scope_v1(requested_audience_kind text, requested_organization_context_ref text, requested_use_context text); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.resolve_knowledge_scope_v1(requested_audience_kind text, requested_organization_context_ref text, requested_use_context text) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.resolve_knowledge_scope_v1(requested_audience_kind text, requested_organization_context_ref text, requested_use_context text) TO kb_query_reader;


--
-- Name: FUNCTION route_governed_qdrant_deletions_v1(p_space_ref uuid, p_operation_ref uuid); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.route_governed_qdrant_deletions_v1(p_space_ref uuid, p_operation_ref uuid) FROM PUBLIC;


--
-- Name: FUNCTION set_query_space_v1(space uuid); Type: ACL; Schema: kb_control; Owner: kb_control_owner
--

REVOKE ALL ON FUNCTION kb_control.set_query_space_v1(space uuid) FROM PUBLIC;
GRANT ALL ON FUNCTION kb_control.set_query_space_v1(space uuid) TO kb_query_reader;



SET LOCAL ROLE kb_catalog_owner;
--

SET LOCAL ROLE kb_catalog_owner;
REVOKE ALL ON FUNCTION kb_catalog.read_cas_import_producer_v1(uuid,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.read_cas_import_producer_v1(uuid,uuid) TO kb_control_owner;
SET LOCAL ROLE kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.preserve_cas_publication_identity_v1() FROM PUBLIC;
REVOKE ALL ON FUNCTION kb_control.register_cas_publication_v1(document jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.register_cas_publication_v1(document jsonb) TO kb_import_build_service;
REVOKE ALL ON FUNCTION kb_control.adopt_cas_publication_v1(commit jsonb, p_basis_digest bytea) FROM PUBLIC;
REVOKE ALL ON FUNCTION kb_control.cas_publication_protected_v1(p_space_ref uuid, p_digest bytea) FROM PUBLIC;
REVOKE ALL ON FUNCTION kb_control.cas_publication_abandoned_v1(p_publication kb_control.cas_publication) FROM PUBLIC;
REVOKE ALL ON FUNCTION kb_control.cas_publication_producer_v1(p_publication kb_control.cas_publication) FROM PUBLIC;
REVOKE ALL ON FUNCTION kb_control.cas_publication_waits_for_catalog_retirement_v1(p_publication kb_control.cas_publication) FROM PUBLIC;
REVOKE ALL ON FUNCTION kb_control.read_abandoned_cas_publications_v1(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_abandoned_cas_publications_v1(uuid) TO kb_control_service;
REVOKE ALL ON FUNCTION kb_control.prepare_cas_publication_reclaim_v1(p_publication_ref uuid, p_producer_identity jsonb, p_absence_digest bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.prepare_cas_publication_reclaim_v1(p_publication_ref uuid, p_producer_identity jsonb, p_absence_digest bytea) TO kb_control_service;
REVOKE ALL ON FUNCTION kb_control.claim_cas_deletion_slot_v1(p_space_ref uuid, p_digest bytea, p_outbox_ref uuid) FROM PUBLIC;
REVOKE ALL ON FUNCTION kb_control.cas_publication_deletion_context_v1(p_task kb_control.outbox) FROM PUBLIC;
REVOKE ALL ON FUNCTION kb_control.read_terminal_cas_deletions_v1(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_terminal_cas_deletions_v1(uuid) TO kb_control_service;
REVOKE ALL ON FUNCTION kb_control.close_cas_deletion_slot_v1(p_outbox_ref uuid, p_token uuid, p_generation bigint, p_attempt_count integer, p_payload_digest bytea, p_result_digest bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.close_cas_deletion_slot_v1(p_outbox_ref uuid, p_token uuid, p_generation bigint, p_attempt_count integer, p_payload_digest bytea, p_result_digest bytea) TO kb_control_service;
RESET ROLE;

SET LOCAL ROLE kb_catalog_owner;
REVOKE ALL ON FUNCTION kb_catalog.read_cas_referenced_objects_v1(uuid,bytea[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.read_cas_referenced_objects_v1(uuid,bytea[]) TO kb_control_owner;
RESET ROLE;

SET LOCAL ROLE kb_catalog_owner;
SET LOCAL ROLE kb_catalog_owner;
REVOKE ALL ON FUNCTION kb_catalog.cas_build_attempt_has_references_v1(uuid,uuid,uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_catalog.cas_build_attempt_has_references_v1(uuid,uuid,uuid) TO kb_control_owner;

SET LOCAL ROLE kb_control_owner;
REVOKE ALL ON FUNCTION kb_control.read_analysis_header_v1(uuid, jsonb, uuid, uuid[]) FROM PUBLIC;
REVOKE ALL ON FUNCTION kb_control.resolve_message_knowledge_scope_v1(uuid,text,text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.resolve_message_knowledge_scope_v1(uuid,text,text[]) TO kb_query_reader;
GRANT EXECUTE ON FUNCTION kb_control.read_analysis_header_v1(uuid, jsonb, uuid, uuid[]) TO kb_query_reader;
REVOKE ALL ON FUNCTION kb_control.read_analysis_material_page_v1(uuid, uuid, uuid, uuid[], jsonb, integer, uuid[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.read_analysis_material_page_v1(uuid, uuid, uuid, uuid[], jsonb, integer, uuid[]) TO kb_query_reader;
REVOKE ALL ON FUNCTION kb_control.guard_analysis_authority_v1(uuid, jsonb, uuid, uuid, uuid, bytea, uuid, bytea, bigint, timestamp with time zone, timestamp with time zone, uuid[], uuid[], uuid[], uuid[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION kb_control.guard_analysis_authority_v1(uuid, jsonb, uuid, uuid, uuid, bytea, uuid, bytea, bigint, timestamp with time zone, timestamp with time zone, uuid[], uuid[], uuid[], uuid[]) TO kb_query_reader;
SET LOCAL ROLE kb_catalog_owner;
