"""验证任务模型职责、受管配置和知识权限绑定的单点变异边界。"""

from __future__ import annotations

from typing import Any

import pytest

from scripts.docs.knowledge_base.candidate.policy_bindings import validate_policy_bindings
from scripts.docs.knowledge_base.schema.primitives import KnowledgeContractError


def test_real_generation_and_public_seed_bindings_close(candidate_document: dict[str, Any]) -> None:
    """真实候选保持当前任务模型所有权和公共知识权限边界。"""

    validate_policy_bindings(candidate_document)


@pytest.mark.parametrize("anchor", ("tls", "mtls", "verify_full"))
def test_official_document_anchor_does_not_change_runtime_transport(
    candidate_document: dict[str, Any],
    anchor: str,
) -> None:
    """官方说明的 HTTPS 锚点不改变运行协议，仍核验完整实际策略。"""

    source = candidate_document["official_sources"]["qdrant-security"]
    source["url"] = source["url"].split("#", 1)[0] + "#" + anchor
    validate_policy_bindings(candidate_document)


@pytest.mark.parametrize(
    "component_id",
    ("postgresql-control-18.6", "qdrant-retrieval-1.20.0", "psycopg-runtime-3.3.7"),
)
@pytest.mark.parametrize("field", ("tls_required", "client_certificate", "ca_file"))
def test_internal_service_parameters_reject_unsupported_tls_configuration(
    candidate_document: dict[str, Any],
    component_id: str,
    field: str,
) -> None:
    """说明链接可以讨论 TLS，内网服务参数仍不得启用未支持的证书配置。"""

    candidate_document["components"][component_id]["fixed_parameters"][field] = True
    with pytest.raises(KnowledgeContractError, match="不支持内部 TLS 配置字段"):
        validate_policy_bindings(candidate_document)


def test_portable_gpu_capacity_allows_larger_eligible_device(candidate_document: dict[str, Any]) -> None:
    """平台字段表达最低显存，较大设备不改变生成与导入预算。"""

    candidate_document["target_platform"]["minimum_gpu_memory_gib"] = 48
    validate_policy_bindings(candidate_document)


@pytest.mark.parametrize(
    "failure_kind",
    (
        "observed_field",
        "insufficient_gpu",
        "extra_gpu",
        "wrong_binding",
        "other_gpu_compute",
        "unsupported_os",
        "unsupported_architecture",
        "unsupported_python",
        "insufficient_cpu",
        "insufficient_memory",
    ),
)
def test_portable_platform_rejects_invalid_resource_or_selection_contract(
    candidate_document: dict[str, Any],
    failure_kind: str,
) -> None:
    """资源下限和选卡引用必须保持当前单 GPU 合同。"""

    target = candidate_document["target_platform"]
    if failure_kind == "observed_field":
        target["observed_gpu_model"] = "host-specific"
    elif failure_kind == "insufficient_gpu":
        target["minimum_gpu_memory_gib"] = 39
    elif failure_kind == "extra_gpu":
        target["required_gpu_count"] = 2
    elif failure_kind == "wrong_binding":
        candidate_document["fixed_policies"]["gpu_profiles"]["selected_gpu_binding_ref"] = "#/target_platform"
    elif failure_kind == "other_gpu_compute":
        candidate_document["fixed_policies"]["gpu_profiles"]["other_gpu_knowledge_compute_forbidden"] = False
    elif failure_kind == "unsupported_os":
        target["operating_system"] = "Windows"
    elif failure_kind == "unsupported_architecture":
        target["architecture"] = "linux/arm64"
    elif failure_kind == "unsupported_python":
        target["python"] = "3.11.0"
    elif failure_kind == "insufficient_cpu":
        target["minimum_cpu_logical_cores"] = 1
    else:
        target["minimum_memory_gib"] = 1
    with pytest.raises(KnowledgeContractError):
        validate_policy_bindings(candidate_document)


@pytest.mark.parametrize(
    ("failure_kind", "message"),
    (
        ("age_limit", "不按库龄拒绝"),
        ("legacy_policy", "不保留库龄准入字段"),
        ("missing_scan_ttl", "900 秒有效期"),
        ("extended_scan_ttl", "900 秒有效期"),
        ("reused_scan_record", "verification_record_reuse_forbidden"),
        ("legacy_evidence_rule", "唯一固定版本接受规则"),
    ),
)
def test_clamav_version_policy_preserves_per_scan_proof_requirements(
    candidate_document: dict[str, Any],
    failure_kind: str,
    message: str,
) -> None:
    """取消特征库年龄上限仍保留单次扫描证明及其有效期。

    参数:
        candidate_document（dict[str, Any]）表示真实候选的独立可变副本。
        failure_kind（str）表示只注入一项库龄或扫描证明职责故障。
        message（str）表示该职责应产生的错误信息。
    """
    content_safety = candidate_document["fixed_policies"]["content_safety"]
    policy = content_safety["signature_version_policy"]
    binding = candidate_document["derived_bindings"]["clamav-signature-bundle"]
    if failure_kind == "age_limit":
        policy["acceptance_predicate"] = "0<=observed_at-signature_build_at<=86400"
    elif failure_kind == "legacy_policy":
        content_safety["signature_freshness"] = policy.copy()
    elif failure_kind == "missing_scan_ttl":
        binding["verification_record_ttl_seconds"] = None
    elif failure_kind == "extended_scan_ttl":
        binding["verification_record_ttl_seconds"] = 901
    elif failure_kind == "reused_scan_record":
        policy["verification_record_reuse_forbidden"] = False
    elif failure_kind == "legacy_evidence_rule":
        relations = binding["evidence_value_contract"]["passed_relations"]
        relations["freshness_predicate_ref"] = relations.pop("version_acceptance_predicate_ref")
    else:
        raise AssertionError(f"未知故障类型：{failure_kind}")

    with pytest.raises(KnowledgeContractError, match=message):
        validate_policy_bindings(candidate_document)


@pytest.mark.parametrize(
    ("field", "replacement"),
    (
        ("replay_all_development_samples_required", 1),
        ("safety_hard_failure_count_required", False),
    ),
)
def test_sufficiency_replay_rejects_equal_values_of_other_json_types(
    candidate_document: dict[str, Any],
    field: str,
    replacement: object,
) -> None:
    """数值相等不能替代合同登记的整数和布尔类型。

    参数:
        candidate_document（dict[str, Any]）表示与实际发布版本一致的独立候选克隆。
        field（str）表示本次仅替换的充分性编码字段。
        replacement（object）表示 Python 判为相等但 JSON 类型不同的故障值。
    """
    encoding = candidate_document["fixed_policies"]["sufficiency"]["threshold_runtime_contract"]["replay_contract"]
    encoding[field] = replacement

    with pytest.raises(KnowledgeContractError, match="开发充分性阈值必须由唯一确定算法产生"):
        validate_policy_bindings(candidate_document)


@pytest.mark.parametrize(
    "failure_kind",
    (
        "task_executor",
        "task_model_port",
        "task_model_method",
        "task_model_request",
        "task_model_turn",
        "task_native_gateway",
        "task_runtime_engine",
        "task_turn_finish_reasons",
        "task_configuration",
        "task_policy_owner",
        "task_root_budget",
        "task_model_permit",
        "task_unknown_recovery",
        "task_neutral_provider_fields",
        "task_management_tools",
        "task_delegation_limits_source",
        "task_delegation_job_model",
        "task_provider_continuation_owner",
        "task_provider_continuation_storage",
        "task_provider_continuation_projection",
        "public_partition",
        "public_extra_gate",
        "threshold_digest_only",
        "threshold_selection",
        "threshold_query_consumer",
        "writer_time_basis",
        "writer_runtime",
        "writer_restart_resume",
        "public_api_document_version",
        "generation_memory_reintroduced",
        "backup_data_network",
        "backup_sftp_flow",
        "ingest_staging",
        "clamav_signature_time",
        "clamav_signature_stage",
        "acl_projection_schema",
        "acl_snapshot_reuse",
        "acl_application_mapping",
        "acl_parallel_binding",
        "acl_redundant_command_projection",
        "command_operator_model",
        "command_request_fields",
        "command_status_request_object",
        "command_launcher_path",
        "command_operator_group",
        "command_client_file",
        "command_request_mount",
        "command_service_group_overlap",
        "command_maintenance_uid",
        "command_launcher_receipt",
        "command_direct_invocation",
        "postgres_tls_protocol",
        "qdrant_tls_field",
    ),
)
def test_generation_and_public_scope_mutations_fail(
    failure_kind: str,
    candidate_document: dict[str, Any],
) -> None:
    """每次只破坏一条协议或绑定边，证明校验不依赖整份候选指纹。"""

    document = candidate_document
    generation = document["fixed_policies"]["generation"]
    if failure_kind == "task_executor":
        generation["executor_entrypoint"] = "app.application.conversation:OtherExecutor"
    elif failure_kind == "task_model_port":
        generation["gateway_port_code"] = "ProviderSpecificPort"
    elif failure_kind == "task_model_method":
        generation["model_method_code"] = "generate"
    elif failure_kind == "task_model_request":
        generation["input_schema_id"] = "TaskContext"
    elif failure_kind == "task_model_turn":
        generation["result_schema_id"] = "TaskStepDecision"
    elif failure_kind == "task_native_gateway":
        generation["native_gateway_entrypoint"] = "model_gateway.tasks.TaskModelGateway"
    elif failure_kind == "task_runtime_engine":
        generation["runtime_engine_entrypoint"] = "app.application.tasks.LegacyLoop"
    elif failure_kind == "task_turn_finish_reasons":
        generation["turn_finish_reason_codes"] = ["stop"]
    elif failure_kind == "task_configuration":
        generation["configuration_source_code"] = "independent_knowledge_model_profile"
    elif failure_kind == "task_policy_owner":
        generation["policy_source_ref"] = "duplicated_machine_budget"
    elif failure_kind == "task_root_budget":
        generation["all_actual_calls_use_root_round_budget"] = False
    elif failure_kind == "task_model_permit":
        generation["permit_lifetime_code"] = "entire_task_with_tools"
    elif failure_kind == "task_unknown_recovery":
        generation["unknown_submission_recovery_code"] = "new_submission_after_restart"
    elif failure_kind == "task_neutral_provider_fields":
        generation["provider_specific_fields_in_neutral_contract_allowed"] = True
    elif failure_kind == "task_management_tools":
        generation["management_tools_allowed"] = True
    elif failure_kind == "task_delegation_limits_source":
        generation["delegation_limits_source_code"] = "app.application.tasks.policy:TASK_POLICY"
    elif failure_kind == "task_delegation_job_model":
        generation["delegation_job_model_code"] = "single_flat_model_job"
    elif failure_kind == "task_provider_continuation_owner":
        generation["provider_continuation_owner_code"] = "runtime_engine"
    elif failure_kind == "task_provider_continuation_storage":
        generation["provider_continuation_storage_visibility_code"] = "public_task_events"
    elif failure_kind == "task_provider_continuation_projection":
        generation["provider_continuation_projection_code"] = "included_in_evaluation_trace"
    elif failure_kind == "public_partition":
        document["fixed_policies"]["public_knowledge"]["public_partition"]["scope_widening_allowed"] = True
    elif failure_kind == "public_extra_gate":
        document["fixed_policies"]["public_knowledge"]["development_seed"] = {"binding_id": "obsolete"}
    elif failure_kind == "threshold_digest_only":
        threshold_binding = document["derived_bindings"]["first-release-sufficiency-thresholds"]
        threshold_binding["required_evidence_fields"].remove("threshold_values")
        threshold_binding["required_evidence_fields"].append("threshold_values_digest")
    elif failure_kind == "threshold_selection":
        document["fixed_policies"]["sufficiency"]["threshold_runtime_contract"]["selection_code"] = "operator_choice"
    elif failure_kind == "threshold_query_consumer":
        document["fixed_policies"]["sufficiency"]["threshold_runtime_contract"]["query_consumer_code"] = (
            "read_digest_only"
        )
    elif failure_kind == "writer_time_basis":
        document["fixed_policies"]["retrieval"]["qdrant"]["writer_authorization"]["jwt"][
            "credential_expires_at_formula"
        ] = "caller_created_at+86400s"
    elif failure_kind == "writer_runtime":
        document["fixed_policies"]["retrieval"]["qdrant"]["writer_authorization"]["attempt_runtime_contract"][
            "maximum_runtime_seconds"
        ] = 86400
    elif failure_kind == "writer_restart_resume":
        document["fixed_policies"]["retrieval"]["qdrant"]["writer_authorization"]["attempt_runtime_contract"][
            "resume_running_attempt_after_restart_forbidden"
        ] = False
    elif failure_kind == "public_api_document_version":
        document["fixed_policies"]["api"]["public_api_version"] = document["document_version"]
    elif failure_kind == "generation_memory_reintroduced":
        document["fixed_policies"]["gpu_profiles"]["generation_memory_limit_gib"] = 30
    elif failure_kind == "backup_data_network":
        document["fixed_policies"]["recovery"]["backup_pipeline"]["task_profiles"]["kb-backup-once"][
            "network_addresses"
        ].pop(0)
    elif failure_kind == "backup_sftp_flow":
        document["fixed_policies"]["deployment"]["networks"]["knowledge_backup"]["allowed_flow_codes"][0] += "-drift"
    elif failure_kind == "ingest_staging":
        writes = document["fixed_policies"]["deployment"]["services"]["kb-import-build-worker"]["persistent_writes"]
        staging_path = "/srv/lyraflock-kb/snapshot-staging/build/<attempt_ref>"
        assert writes.count(staging_path) == 1
        writes[writes.index(staging_path)] = staging_path.replace("<attempt_ref>", "<wrong_ref>")
    elif failure_kind == "clamav_signature_time":
        document["fixed_policies"]["content_safety"]["signature_version_policy"]["acceptance_predicate"] = (
            "signature_build_at<=utc_lower_bound"
        )
    elif failure_kind == "clamav_signature_stage":
        document["fixed_policies"]["content_safety"]["clamav_required_stages"].pop()
    elif failure_kind == "acl_projection_schema":
        document["fixed_policies"]["acl"]["current_user_access_snapshot_schema_id"] += "ProjectionV1"
    elif failure_kind == "acl_snapshot_reuse":
        document["fixed_policies"]["acl"]["current_user_access_snapshot_contract"][
            "reuse_across_requests_forbidden"
        ] = False
    elif failure_kind == "acl_application_mapping":
        # 应用内部字段映射不进入候选策略；保留不存在字段的原反例。
        document["fixed_policies"]["acl"]["current_user_access_snapshot_contract"]["application_field_mapping"] = {
            "auth_session_ref": "TrustedContext.business_session_ref_hash",
        }
    elif failure_kind == "acl_parallel_binding":
        document["fixed_policies"]["acl"]["authentication_binding_schema_id"] = "AuthenticationBindingV1"
    elif failure_kind == "acl_redundant_command_projection":
        document["fixed_policies"]["acl"]["policy_command_codes"] = ["acl_policy.publish.v1"]
    elif failure_kind == "command_operator_model":
        document["fixed_policies"]["local_command_access"]["operator_model"] = "implementation_choice"
    elif failure_kind == "command_request_fields":
        document["fixed_policies"]["local_command_access"]["state_change_request_contract"][
            "required_envelope_fields"
        ].append("reason_ref")
    elif failure_kind == "command_status_request_object":
        document["fixed_policies"]["local_command_access"]["operation_status_read_contract"][
            "request_object_forbidden"
        ] = False
    elif failure_kind == "command_launcher_path":
        document["derived_bindings"]["knowledge-local-command-launcher"]["binding_contract"]["launcher_path"] += (
            ".drift"
        )
    elif failure_kind == "command_operator_group":
        document["derived_bindings"]["knowledge-local-command-launcher"]["binding_contract"]["operator_group"] = "root"
    elif failure_kind == "command_client_file":
        document["derived_bindings"]["knowledge-local-command-launcher"]["binding_contract"][
            "request_construction_contract"
        ]["client_request_file_forbidden"] = False
    elif failure_kind == "command_request_mount":
        document["fixed_policies"]["deployment"]["services"]["kbctl"]["mount_profiles"]["administrative_control"][
            "intent_bindings"
        ]["state_change"]["canonical_request_single_file_read_only"] = False
    elif failure_kind == "command_service_group_overlap":
        document["derived_bindings"]["knowledge-local-command-launcher"]["binding_contract"]["service_group_contract"][
            "shared_members_with_operator_group_forbidden"
        ] = False
    elif failure_kind == "command_maintenance_uid":
        document["derived_bindings"]["knowledge-local-command-launcher"]["binding_contract"][
            "systemd_maintenance_contract"
        ]["uid"] = 0
    elif failure_kind == "command_launcher_receipt":
        document["derived_bindings"]["knowledge-local-command-launcher"]["required_evidence_fields"].remove(
            "launcher_digest"
        )
    elif failure_kind == "command_direct_invocation":
        document["fixed_policies"]["deployment"]["services"]["kbctl"]["direct_container_invocation_forbidden"] = False
    elif failure_kind == "postgres_tls_protocol":
        document["components"]["postgresql-control-18.6"]["protocol_id"] = "postgres_tls_verify_full_v1"
    elif failure_kind == "qdrant_tls_field":
        document["components"]["qdrant-retrieval-1.20.0"]["fixed_parameters"]["tls_required"] = True
    else:
        raise AssertionError(f"未知故障类型：{failure_kind}")

    with pytest.raises(KnowledgeContractError):
        validate_policy_bindings(document)
