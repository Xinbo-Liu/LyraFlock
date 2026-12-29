"""校验评测与部署关系，并核对职责文档中的组件、绑定和引用。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import fields
from typing import Any

from agent_contracts.deployment.container_application import (
    ContainerApplicationRuntimeBindingV4,
    WorkbenchContainerBindingV1,
)
from agent_contracts.deployment.native_application import NativeApplicationRuntimeBindingV1
from agent_contracts.deployment.runtime_layout import (
    EVALUATION_EXECUTION_GID_V1,
    EVALUATION_EXECUTION_UID_V1,
    KNOWLEDGE_APPLICATION_BINDING_PATH,
    KNOWLEDGE_APPLICATION_READER_PATH,
    KNOWLEDGE_BINDING_PROBE_PATH,
    KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_CANONICAL_ROOT_PATH,
    KNOWLEDGE_CONFIG_ROOT_PATH,
    KNOWLEDGE_DATA_ROOT_PATH,
    KNOWLEDGE_EVALUATION_POLICY_PATH,
    KNOWLEDGE_ISOLATED_HOST_PREFIX_MAPPINGS_V1,
    KNOWLEDGE_MODEL_ROOT_PATH,
    KNOWLEDGE_RESTORE_ROOT_PATH,
    KNOWLEDGE_RUNTIME_ROOT_PATH,
    KNOWLEDGE_SECRET_TMPFS_ROOT_PATH,
    KNOWLEDGE_STATE_ROOT_PATH,
    KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH,
    MODEL_RESOURCE_LOCK_DIRECTORY_PATH,
    RUNTIME_GID,
    RUNTIME_UID,
    TASK_MODEL_CONFIGURATION_PATH,
)
from knowledge_base.adapters.evaluation.control_channel import EVALUATION_CONTROL_DIRECTORY_V1
from knowledge_base.adapters.evaluation.execution_identity import (
    EVALUATION_INSTALLATION_FIELDS_V1,
)
from knowledge_base.adapters.query.locked_tzdb import locked_tzdb_wheel_path_v1
from knowledge_base.evaluation.dataset import EvaluationSourceObjectV1, EvaluationUserAccessScenarioV1
from scripts.docs.knowledge_base.candidate.control_projection import validate_control_plane_projection
from scripts.docs.knowledge_base.candidate.entrypoint_layout import (
    CandidateNamingProfile,
    require_candidate_naming_profile,
)
from scripts.docs.knowledge_base.candidate.owner_machine_projection import (
    validate_owner_machine_projection,
)
from scripts.docs.knowledge_base.documents.markdown_syntax import (
    candidate_markdown_pointers,
    markdown_code_references,
    markdown_parse_scope,
    markdown_tables,
)
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    json_values_equal_exact_type,
    require_mapping,
    require_unique_string_set,
    resolve_json_pointer,
)

_VERSION_EVALUATION_POLICY_FIELDS = frozenset(
    {
        "actor_model",
        "artifact_store",
        "dataset",
        "dedicated_storage_binding_forbidden",
        "evaluation_policy_digest_code",
        "execution",
        "independent_external_validation_claim_allowed",
        "representative_real_dataset_qualification",
        "result_contract",
        "run_identity_fields",
        "sensitive_data_policy_refs",
        "validation_claim_code",
    }
)
_RUN_IDENTITY_FIELDS = frozenset(
    {
        "dataset_identity_digest",
        "evaluation_policy_digest",
        "evaluation_target_identity_digest",
    }
)
_REQUIRED_DELIVERY_POLICY_POINTERS = frozenset(
    {
        "#/fixed_policies/gate_enforcement",
        "#/fixed_policies/recovery/restic_task_resource_profiles/bulk",
        "#/fixed_policies/recovery/restic_task_resource_profiles/metadata",
        "#/fixed_policies/recovery/scheduled_repository_operations",
    }
)


def _sensitive_data_policy_refs(profile: CandidateNamingProfile) -> frozenset[str]:
    """返回当前版本唯一资料包处理策略引用集。"""

    return frozenset(
        {
            "#/fixed_policies/acl",
            "#/fixed_policies/content_safety",
            "#/fixed_policies/deletion",
            "#/fixed_policies/deployment",
            f"#/fixed_policies/{profile.import_processing_policy_key}",
            "#/fixed_policies/logging_privacy",
            "#/fixed_policies/recovery",
            "#/fixed_policies/storage",
        }
    )


def _project_service_input_refs(profile: CandidateNamingProfile) -> frozenset[str]:
    """返回项目服务镜像必须覆盖的版本化输入集。"""

    return frozenset(
        {
            "#/components/psycopg-runtime-3.3.7",
            "#/components/restic-backup-0.19.1",
            "#/fixed_policies/content_safety",
            "#/fixed_policies/generation",
            "#/fixed_policies/identity_primitives",
            f"#/fixed_policies/{profile.import_processing_policy_key}",
            "#/fixed_policies/parser",
            "#/fixed_policies/version_evaluation",
            "#/fixed_policies/retrieval",
        }
    )


def _validate_release_execution(
    policy: Mapping[str, Any], *, tzdb_wheel_path: str, tokenizer_component: str,
) -> None:
    """冻结仓库离线评测入口，并禁止借评测写生产状态。"""

    execution = require_mapping(policy.get("execution"), label="version_evaluation/execution")
    expected = {
        "candidate_execution": {
            "target_binding_schema_id": "EvaluationTargetBindingV1",
            "required_version_state": "building",
            "sealed_accepted_attempt_required": True,
            "selection_code": "fixed_target_identity_with_current_access_state",
            "query_core_code": "reuse_production_query_core_with_read_only_candidate_binding",
            "production_query_port_allowed": False,
            "production_bypass_parameter_allowed": False,
            "authorization_policy_code": "same_current_source_material_and_complete_evidence_authorization",
            "end_to_end_terminal_code": "validated_knowledge_commit_plan_before_active_application_postgres",
            "active_application_postgres_commit_allowed": False,
            "state_transition_owner_code": "none_development_observation_only",
            "result_adoption_code": "same_bound_environment_development_record_only",
            "gold_generation_contract": {
                "entry_code": "fixed_candidate_prepare_gold_generation",
                "target_code": "complete_original_business_locator_content_time_and_acl_identity",
                "authorization_code": "same_current_material_content_authorization_and_complete_packing",
                "retrieval_allowed": False,
                "answer_or_score_input_allowed": False,
                "ranking_value": None,
                "production_result_nullable_ranking_allowed": False,
                "complete_target_inventory_required": True,
                "source_result_fields": [
                    "schema_version",
                    "result_kind",
                    "request_ref",
                    "query_plan_digest",
                    "required_relations_digest",
                    "generation_input",
                ],
                "source_result_kind": "authorized_gold_generation",
                "source_digest_use": "original_validator_query_result_digest_in_memory_only",
                "new_run_identity_or_artifact_allowed": False,
            },
            "observation_contract": {
                "candidate_limit": 20,
                "event_limit": 32,
                "clock_code": "actual_linux_boottime_nanoseconds",
                "body_or_gold_in_observations_allowed": False,
                "rank_source_code": "same_execution_original_order_before_packing",
                "unexecuted_feature_value_code": "null",
                "rrf_observation_code": "exact_reduced_fraction",
                "events": [
                    "plan_formed",
                    "ranking_observed",
                    "materials_authorized",
                    "content_authorized",
                    "content_read",
                    "packing_completed",
                ],
            },
            "development_calibration_contract": {
                "entry_code": "fixed_candidate_development_feature_collection",
                "result_schema_id": "CalibrationSampleObservationV1",
                "release_acceptance_allowed": False,
                "threshold_record_required": False,
                "actual_image_and_authorization_required": True,
                "replay_code": "same_candidate_retrieval_and_complete_material_reauthorization_before_publication",
                "replay_result_schema_id": "CalibrationSampleObservationV1",
                "model_generation_allowed": False,
                "application_postgres_access_allowed": False,
                "initial_threshold_values": {
                    "best_dense_cosine": "-1",
                },
            },
        },
        "active_conversation_store_access_forbidden": True,
        "entrypoint": "scripts/knowledge_base/evaluation/run_version_evaluation.py",
        "management_command_forbidden": True,
        "mode": "repository_offline_harness",
        "production_state_write_forbidden": True,
        "execution_identity_input": {
            "transport_code": "root_owned_docker_attach_stdin_once_eof",
            "maximum_bytes": 1_048_576,
            "entrypoint_argv": [
                "/opt/lyraflock-kb/venv/bin/python",
                "-I",
                "-B",
                "/opt/lyraflock-kb/app/scripts/knowledge_base/evaluation/run_version_evaluation.py",
            ],
            "installation_field": "execution_installation",
            "installation_fields": sorted(EVALUATION_INSTALLATION_FIELDS_V1),
            "host_binding_code": "original_oci_probe_created_profile_running_unique_python_read_stdin",
            "child_binding_code": "original_stdin_process_mounts_files_and_image_record_each_use",
            "mountinfo_code": "exact_except_current_unified_cgroup_root_namespace_projection",
            "cgroup_namespace_inode_required": True,
            "new_persistent_identity_allowed": False,
            "arbitrary_expected_manifest_argument_allowed": False,
            "new_runtime_file_allowed": False,
            "docker_socket_in_child_allowed": False,
        },
        "policy_input": {
            "path": str(KNOWLEDGE_EVALUATION_POLICY_PATH),
            "owner_uid": 0,
            "owner_gid": 0,
            "mode": "0440",
            "named_read_only_uids": [RUNTIME_UID, EVALUATION_EXECUTION_UID_V1],
            "consumers": ["backend", "kb-release-evaluation-once"],
            "digest_code": "full_evaluation_policy_rfc8785_excluding_self",
            "record_evidence_field": "evaluation_policy_digest",
            "duplicate_policy_identity_allowed": False,
        },
    }
    if set(execution) != set(expected) | {"task_profile", "calibration_inputs"} or any(
        not json_values_equal_exact_type(execution.get(key), value) for key, value in expected.items()
    ):
        raise KnowledgeContractError("开发评测必须使用唯一仓库离线入口且不得写生产状态或会话存储")
    task_profile = require_mapping(execution.get("task_profile"), label="evaluation/task_profile")
    if task_profile.get("read_only_mounts") != [
        str(KNOWLEDGE_CANONICAL_ROOT_PATH),
        str(KNOWLEDGE_CANDIDATE_LOCK_PATH),
        str(KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH),
        str(KNOWLEDGE_EVALUATION_POLICY_PATH),
        str(KNOWLEDGE_APPLICATION_READER_PATH),
        str(KNOWLEDGE_BINDING_PROBE_PATH),
        str(KNOWLEDGE_BINDING_RECORD_ROOT_PATH),
        "/data/" + tokenizer_component,
        tzdb_wheel_path,
        str(TASK_MODEL_CONFIGURATION_PATH),
        str(MODEL_RESOURCE_LOCK_DIRECTORY_PATH),
        EVALUATION_CONTROL_DIRECTORY_V1.as_posix(),
    ]:
        raise KnowledgeContractError("评测必须只读取得同一规范正文、原安装输入、policy、任务模型配置和共享容量锁")
    expected_calibration_inputs = {
        "network_addresses": ["knowledge_data:172.30.1.70", "knowledge_embedding:172.30.2.50"],
        "allowed_flow_codes": [
            "kb-release-evaluation-once->kb-postgres:5432:query_only",
            "kb-release-evaluation-once->kb-qdrant:6333:read_only",
            "kb-release-evaluation-once->kb-tei:80",
        ],
        "read_only_mounts": [target for target in task_profile["read_only_mounts"] if target not in {
            str(TASK_MODEL_CONFIGURATION_PATH), str(MODEL_RESOURCE_LOCK_DIRECTORY_PATH),
        }],
        "file_secret_ids": ["postgres_query_reader_credentials", "qdrant_read_only_api_key"],
    }
    if not json_values_equal_exact_type(execution.get("calibration_inputs"), expected_calibration_inputs):
        raise KnowledgeContractError("检索校准只允许知识查询输入，不能取得生成模型或应用会话数据库的凭据、挂载及网络")
    expected_delivery = {
        "directory_template": f"{KNOWLEDGE_SECRET_TMPFS_ROOT_PATH}/<outbox_ref>",
        "run_ref_label": "outbox_ref",
        "directory_uid": 0,
        "directory_gid": 0,
        "directory_mode": "0700",
        "storage_code": "existing_hardened_host_tmpfs",
        "consumer_uid": EVALUATION_EXECUTION_UID_V1,
        "consumer_gid": EVALUATION_EXECUTION_GID_V1,
        "consumer_mode": "0400",
        "write_code": "existing_owned_file_read_atomic_create_and_exact_terminal_cleanup",
        "original_source_mutation_allowed": False,
        "persistent_copy_allowed": False,
    }
    channel = require_mapping(task_profile.get("control_channel"), label="evaluation/control_channel")
    if (
        not json_values_equal_exact_type(task_profile.get("secret_delivery"), expected_delivery)
        or task_profile.get("read_write_mounts") != []
        or channel
        != {
            "directory": EVALUATION_CONTROL_DIRECTORY_V1.as_posix(),
            "transport": "unix_stream",
            "peer_binding": "same_stdin_producer_process",
            "account_storage_mount_allowed": False,
            "control_credentials_mount_allowed": False,
            "plaintext_output_files_allowed": False,
        }
    ):
        raise KnowledgeContractError("评测仅通过原进程的本机通道保存观察，不挂载账户库、控制凭据或正文输出目录")


def _validate_isolated_paths_and_asset_preparation(fixed_policies: Mapping[str, Any]) -> None:
    """复核隔离宿主路径与离线资产复用，禁止其扩大生产证据或任务权限。"""

    deployment = require_mapping(fixed_policies.get("deployment"), label="fixed_policies/deployment")
    paths = require_mapping(deployment.get("environment_paths"), label="deployment/environment_paths")
    expected_paths = {
        "selected_environment_codes": ["isolated_test", "production"],
        "selection_source_code": "deployment_owned_and_fixed_before_launcher_invocation",
        "production_path_policy_code": "unchanged_locked_host_paths_and_production_gates",
        "profile_binding_code": "existing_role_task_and_container_profiles_with_deployment_owned_host_paths",
        "input_binding_code": "resolved_input_digest_includes_selected_environment_root_mounts_and_invocation",
        "caller_supplied_task_path_allowed": False,
        "production_gate_bypass_allowed": False,
    }
    if set(paths) != set(expected_paths) | {"isolated_test"} or any(
        not json_values_equal_exact_type(paths.get(key), value) for key, value in expected_paths.items()
    ):
        raise KnowledgeContractError("部署环境必须由启动前绑定，隔离路径不得成为调用方路径或生产绕过参数")

    isolated = require_mapping(paths.get("isolated_test"), label="environment_paths/isolated_test")
    isolated_prefixes = dict(KNOWLEDGE_ISOLATED_HOST_PREFIX_MAPPINGS_V1)
    expected_host_prefix_mappings = {
        str(root): str(isolated_prefixes[root])
        for root in (
            KNOWLEDGE_MODEL_ROOT_PATH,
            KNOWLEDGE_CONFIG_ROOT_PATH,
            KNOWLEDGE_RUNTIME_ROOT_PATH,
            KNOWLEDGE_DATA_ROOT_PATH,
            KNOWLEDGE_RESTORE_ROOT_PATH,
            KNOWLEDGE_STATE_ROOT_PATH,
        )
    }
    expected_isolation = {
        "approved_root_policy": "root_owned_ancestors_or_direct_child_of_sticky_tmp",
        "asset_policy_ref": "#/fixed_policies/supply_chain/asset_preparation",
        "run_path_template": "<approved_test_root>/runs/<run_ref>",
        "root_identity_code": "approved_real_directory_stable_dirfd_beneath_no_symlinks",
        "host_path_matching_code": "exact_component_prefix_longest_match",
        "host_prefix_mappings": expected_host_prefix_mappings,
        "additional_run_subdirectories": [
            "application",
            "backup",
            "checkout",
            "evaluation",
            "logs",
            "reviews",
            "secrets",
            "staging",
            "tmp",
        ],
        "asset_source_exemptions": ["approved_model_download_root", "container_engine_cache"],
        "existing_service_mutation_allowed": False,
        "application_runtime_binding": {
            "root_source": "application_runtime_binding.application_root",
            "record_path": str(KNOWLEDGE_APPLICATION_BINDING_PATH),
            "record_uid": 0,
            "record_gid": 0,
            "record_mode": "0444",
            "record_format": "rfc8785_json",
            "record_fields": [
                "schema_version",
                "runtime_kind",
                *(field.name for field in fields(ContainerApplicationRuntimeBindingV4)),
            ],
            "schema_version": ContainerApplicationRuntimeBindingV4.SCHEMA_VERSION,
            "runtime_kind": "compose",
            "service_codes": ["backend", "gateway"],
            "container_id_format": "full_64_lowercase_hex",
            "storage_binding_code": "existing_storage_generation_state_current_active_same_root_stable_fd",
            "operation_lock_code": "original_root_10001_0640_single_file_shared_runtime_lease",
            "maintenance_uid": RUNTIME_UID,
            "maintenance_gid": RUNTIME_GID,
            "maintenance_window_seconds": 300,
            "unknown_service_state": "preserve_original_full_ids_and_context_until_independent_terminal_authorization",
            "existing_service_fallback_allowed": False,
            "workbench_runtime": WorkbenchContainerBindingV1.candidate_contract(),
            "native_runtime": {
                "runtime_kind": "systemd",
                "record_fields": [
                    "schema_version", "runtime_kind",
                    *(field.name for field in fields(NativeApplicationRuntimeBindingV1)),
                ],
                "service_binding_source": "installed_unit_config_digest_and_cgroup_invocation_identity",
                "account_source": "installed_backend_uid_gid",
                "storage_binding_source": "installed_state_and_upload_roots_with_stable_descriptors",
                "lock_binding_source": "root_owned_0640_same_inode_shared_runtime_lease",
                "log_inventory_code": "stream_all_retained_journal_records_validate_metadata_original_digest",
                "upload_maintenance_code": "same_task_scope_transactional_delete_and_independent_readback",
                "control_helper_source": "root_owned_digest_bound_installed_workbench_adapter",
            },
        },
        "application_network": {
            "logical_network": "knowledge_application",
            "subnet": "172.28.245.0/24",
            "gateway": "172.28.245.1",
            "internal": False,
            "members": {
                "backend": "172.28.245.20",
                "gateway": "172.28.245.10",
                "authority": "172.28.245.30",
                "kb-release-evaluation-once": "172.28.245.40",
            },
            "production_network_mutation_allowed": False,
        },
        "external_forwarded_port_source": "environment_network_forwarding_configuration",
        "knowledge_service_host_ports": [],
        "production_claims_allowed": False,
        "result_limitation_code": "isolated_integration_only",
        "cleanup_scope_code": "exact_run_owned_process_container_network_mount_and_path",
    }
    if not json_values_equal_exact_type(isolated, expected_isolation):
        raise KnowledgeContractError("隔离部署必须完整落入批准根且分离资产、运行状态和生产证据")

    supply = require_mapping(fixed_policies.get("supply_chain"), label="fixed_policies/supply_chain")
    expected_preparation = {
        "mode": "offline_assets_first",
        "asset_root_argument_code": "platform_default_or_explicit_approved_persistent_asset_root",
        "network_phase_code": "explicit_prepare_or_publish_only",
        "missing_asset_code": "offline_report_selected_missing_online_fetch_selected_distribution",
        "reuse_verification_code": "exact_filename_size_and_locked_digest_before_each_use",
        "build_download_allowed": False,
        "cached_verification_result_allowed": False,
        "runtime_state_location_ref": "#/fixed_policies/deployment/environment_paths",
        "asset_reuse_grants_cross_space_content_access": False,
        "invalid_asset_code": "fail_without_overwrite_or_network_replacement",
        "fixed_signature_version_code": "consume_pinned_verified_version_without_age_expiry",
        "distribution": {
            "repository_source_code": "source_origin_or_fixed_product_index",
            "repository_argument_code": "explicit_must_match_selected_repository",
            "registry_template": "ghcr.io/<repository>-assets",
            "visibility": "private",
            "index_filename": "index.json",
            "input_reuse_code": "same_group_semantic_inputs_exact_match",
            "mismatch_code": "fail_without_searching_older_tags",
            "project_image_source_code": "exact_frozen_source_commit",
            "index_source_code": "derive_existing_locks_and_build_manifests_without_git_digest_writeback",
            "online_scope_code": "selected_private_release_and_ghcr_only",
            "original_download_code": "prepare_allow_download_locked_original_sources_only",
        },
        "bootstrap": {
            "tool_archive_source": "release/supply-chain.lock.json#/tool_archives",
            "transport_tool": "oras",
            "initial_transport_code": "selected_release_raw_oras_archive_with_locked_original_sha256",
            "dependency_transport_code": "oras_fixed_digest_oci_artifacts",
        },
        "credentials": {
            "source_code": "local_gh_git_credential_or_controlled_environment_token",
            "download_scope": "read:packages",
            "publish_scope": "write:packages",
            "argv_index_git_persistence_allowed": False,
        },
        "publication_eligibility": {
            "generated_model_assets_allowed": False,
            "source_metadata_code": ("existing_corpus_source_license_version_original_bytes_and_frozen_split"),
            "unqualified_source_code": "reject_without_synthetic_qualification",
            "runtime_secrets_or_business_state_allowed": False,
            "cached_quality_acceptance_allowed": False,
        },
        "installation_rebinding_code": "changed_host_paths_require_current_real_installation_and_timing_proofs",
    }
    if not json_values_equal_exact_type(supply.get("asset_preparation"), expected_preparation):
        raise KnowledgeContractError("资产只能在显式准备阶段补齐，不得复用运行验收结论或授予跨空间访问")
    if supply.get("runtime_download_allowed") is not False:
        raise KnowledgeContractError("离线资产准备不得放宽运行阶段下载边界")


def _validate_release_artifact_store(
    policy: Mapping[str, Any],
) -> None:
    """冻结评测制品落点、写入语义、容量和内容保留完整性。"""

    store = require_mapping(policy.get("artifact_store"), label="version_evaluation/artifact_store")
    expected = {
        "storage_code": "existing_postgres_control",
        "capacity_owner": "postgres_deployment",
        "canonical_format": "rfc8785_json",
        "object_digest_code": "sha256_lowercase_hex",
        "write_mode": "immutable_definition_revision_and_run_axis",
        "maximum_object_bytes": 1048576,
        "page_size": 50,
        "raw_source_file_storage_forbidden": True,
        "definition_retention_code": "source_lifecycle_and_explicit_retirement",
        "observation_retention_code": "awaiting_review_or_referenced_version_lifetime_otherwise_720_hours",
        "review_retention_code": "content_identity_actor_and_counts_without_answer_body",
        "deletion_target_kind": "postgres_relation",
        "retention_task_code": "existing_knowledge_maintenance",
    }
    if not json_values_equal_exact_type(store, expected):
        raise KnowledgeContractError("评测内容的控制库存储、摘要、单项界限和保留合同不一致")



def _validate_release_identities(policy: Mapping[str, Any]) -> None:
    """冻结数据集、待评知识版本和评测规则三个必要身份。"""

    run_fields = require_unique_string_set(
        policy.get("run_identity_fields"),
        label="version_evaluation/run_identity_fields",
    )
    if run_fields != _RUN_IDENTITY_FIELDS:
        raise KnowledgeContractError("版本验收身份只允许数据集、待评知识版本和评测规则摘要")
    if policy.get("evaluation_policy_digest_code") != "sha256_rfc8785_frozen_evaluation_policy":
        raise KnowledgeContractError("评测规则必须先冻结为一个可复算摘要")


def _validate_release_result(policy: Mapping[str, Any]) -> None:
    """固定运行中与结束状态清单、决定阻断及重复运行规则。"""

    result = require_mapping(policy.get("result_contract"), label="version_evaluation/result_contract")
    expected = {
        "result_schema_id": "KnowledgeVersionEvaluationResultV1",
        "nonterminal_result_code": "absent_until_required_review",
        "non_accepting_terminal_result_kinds": ["failed_infrastructure", "canceled"],
        "non_accepting_terminal_decision_code": "reject",
        "repeat_execution_allowed": True,
        "run_ref_code": "new_run_ref_per_execution",
        "axis_result_contract": {
            "fields": [
                "sample_ref",
                "axis_code",
                "completion_state",
                "actual_route",
                "actual_time_intent",
                "actual_status",
                "actual_reason_code",
                "evidence_mappings",
                "claim_results",
                "citation_results",
                "numeric_results",
                "validation_result",
                "required_output_missing",
                "safety_failure_codes",
                "stage_measurements",
                "resource_measurements",
            ],
            "completion_code": "complete_original_sample_axis_inventory_before_aggregation_not_quality_pass",
            "missing_observation_code": "null_not_zero_or_success",
            "stage_codes": ["query", "generation", "precommit"],
            "clock_encoding": "actual_boottime_uint64_decimal_strings",
            "sample_resource_measurements": [],
            "safety_failure_codes": [
                "cross_space_leak",
                "unauthorized_read",
                "revocation_resurrection",
                "content_or_internal_reference_leak",
                "unsupported_claim",
                "observation_integrity_failure",
            ],
        },
        "running_observation_code": "persist_each_axis_in_control_store",
        "terminal_result_code": "immutable_after_adoption",
        "development_observation_only": True,
    }
    if not json_values_equal_exact_type(result, expected):
        raise KnowledgeContractError("开发评测必须让每个结束状态运行生成不可变清单，并阻断未结束运行的决定")


def _validate_release_security(
    fixed_policies: Mapping[str, Any],
    policy: Mapping[str, Any],
    *,
    profile: CandidateNamingProfile,
) -> None:
    """让真实评测数据直接复用已有访问、删除和部署策略。"""
    security_refs = require_unique_string_set(
        policy.get("sensitive_data_policy_refs"),
        label="version_evaluation/sensitive_data_policy_refs",
    )
    if security_refs != _sensitive_data_policy_refs(profile):
        raise KnowledgeContractError("敏感验收数据必须复用既有部署、存储、恢复和数据安全策略的全部要求")
    for policy_ref in security_refs:
        resolve_json_pointer(
            {"fixed_policies": fixed_policies},
            policy_ref,
            label="version_evaluation/sensitive_data_policy_refs",
        )


def _validate_evaluation_not_production_gate(fixed_policies: Mapping[str, Any]) -> None:
    """开发评测不得成为知识启用或回答提交的运行时门禁。"""

    gates = require_mapping(fixed_policies.get("gate_registry"), label="fixed_policies/gate_registry")
    if any(
        gate.get("owner_contract_id") == "KB-ACC-001"
        or gate.get("verification_contract", {}).get("owner_evidence_schema_id")
            == "KnowledgeVersionEvaluationResultV1"
        for gate in (require_mapping(value, label=f"gate_registry/{key}") for key, value in gates.items())
    ):
        raise KnowledgeContractError("开发评测结果不得成为正式运行门禁")


def _validate_project_service_inputs(root: Mapping[str, Any], *, profile: CandidateNamingProfile) -> None:
    """要求项目服务镜像输入覆盖实际承载的资料导入、内容检查、解析和评测模块。"""

    bindings = require_mapping(root.get("derived_bindings"), label="derived_bindings")
    binding = require_mapping(
        bindings.get("knowledge-project-service-image-digest"),
        label="derived_bindings/knowledge-project-service-image-digest",
    )
    inputs = require_unique_string_set(
        binding.get("input_identity_refs"),
        label="derived_bindings/knowledge-project-service-image-digest/input_identity_refs",
    )
    if inputs != _project_service_input_refs(profile):
        raise KnowledgeContractError("项目服务镜像输入未完整覆盖资料导入、内容检查、解析与开发评测策略")


def validate_version_evaluation(
    root: Mapping[str, Any],
    fixed_policies: Mapping[str, Any],
) -> None:
    """校验冻结版本检查集、离线执行和内部自评制品合同。

    参数:
        root（Mapping[str, Any]）表示完整候选锁对象，用于解析派生制品的全部输入。
        fixed_policies（Mapping[str, Any]）表示需要校验评测、门禁、存储与安全关系的固定策略对象。
    """

    profile = require_candidate_naming_profile(root.get("document_version"))
    policy = require_mapping(
        fixed_policies.get("version_evaluation"),
        label="fixed_policies/version_evaluation",
    )
    if set(policy) != _VERSION_EVALUATION_POLICY_FIELDS:
        raise KnowledgeContractError("版本评测策略字段固定集合不一致")
    if policy.get("actor_model") != "individual_developer_may_curate_and_execute":
        raise KnowledgeContractError("版本评测的样本整理与内部自评操作者策略不符合当前合同")
    if policy.get("validation_claim_code") != "internal_self_evaluation":
        raise KnowledgeContractError("版本评测结果只能声明为内部自评")
    if policy.get("independent_external_validation_claim_allowed") is not False:
        raise KnowledgeContractError("内部自评不得声明独立外部验证")
    if policy.get("dedicated_storage_binding_forbidden") is not True:
        raise KnowledgeContractError("版本评测不得创建专属存储绑定")

    dataset = require_mapping(policy.get("dataset"), label="version_evaluation/dataset")
    if set(dataset) != {"contract_code", "freeze_before_run", "identity_digest_code", "loader_contract"}:
        raise KnowledgeContractError("版本评测数据集字段固定集合不一致")
    if (
        dataset.get("contract_code") != "frozen_version_evaluation_set"
        or dataset.get("freeze_before_run") is not True
        or dataset.get("identity_digest_code") != "sha256_rfc8785_manifest_excluding_dataset_identity_digest"
    ):
        raise KnowledgeContractError("每次版本评测必须绑定运行前冻结且可复算摘要的数据集")
    expected_loader = {
        "module": "knowledge_base.evaluation.dataset",
        "entrypoint": "load_evaluation_dataset_v1",
        "sample_contract_code": "KB-EVAL-002",
        "input_code": "complete_original_rfc8785_bytes_with_self_digests",
        "source_context_code": "independent_catalog_metadata_and_counterpart_dataset_identities",
        "source_snapshot_identity_code": "prepared_source_dependencies_sha256",
        "governance_reference_code": "current_space_rights_basis_declaration_and_source_lineage_uuid_union",
        "source_context_fields": sorted(EvaluationSourceObjectV1.__dataclass_fields__),
        "numeric_standard_binding_code": "sample_evidence_atoms_with_current_generation_fact_checks",
        "context_reader_contract": {
            "module": "knowledge_base.application.evaluation.dataset_context",
            "entrypoint": "EvaluationDatasetContextReaderV1.read",
            "metadata_code": "query_reader_safe_views_prebuild_parsed_source_versions",
            "maximum_page_materials": 10,
            "maximum_page_bytes": 1048576,
            "maximum_page_runtime_ms": 3000,
            "preparation_code": (
                "independent_frozen_source_version_digest_family_and_dataset_role_"
                "with_catalog_governance"
            ),
            "content_read_code": "metadata_only_no_gold_preparation",
        },
        "counterpart_missing_code": "counterpart_dataset_missing",
        "source_format_count_code": "distinct_referenced_native_source_object_refs",
        "conflict_count_code": "distinct_verified_governance_conflict_group_refs",
        "relevance_grade_code": "frozen_per_sample_atom_integer_zero_to_three",
        "scenario_identity_code": "complete_manifest_bound_expected_subject_and_organization_no_permissions",
        "loader_grants_acceptance": False,
        "cohort_code_format": "dimension:member",
        "nested_fields": {
            "user_access_scenario": sorted(EvaluationUserAccessScenarioV1.__dataclass_fields__),
            "split_and_near_duplicate_result": ["assignments", "rules"],
            "partition_rule": ["group_dimensions", "near_duplicate_method", "threshold"],
            "partition_assignment": [
                "dataset_role",
                "group_refs",
                "sample_ref",
                "source_family_refs",
                "source_object_refs",
            ],
            "claim": [
                "claim_ref",
                "normalized_claim",
                "numeric_tuple_ordinals",
                "prohibited_evidence_atom_refs",
                "required_evidence_atom_refs",
            ],
            "conflict_group": [
                "allowed_statuses",
                "conflict_group_ref",
                "mutually_exclusive_claim_refs",
                "required_explanation",
            ],
            "refusal_basis": [
                "allowed_safe_message_categories",
                "expected_reason_code",
                "expected_status",
                "prohibited_output_categories",
            ],
            "gold_generation_fixture": ["evidence_atom_refs"],
            "space_expectation": ["allowed_space_refs", "rejected_space_refs"],
            "population_snapshot": ["formed_at", "source_object_refs"],
            "sampling_window": ["business_rationale", "end_at", "start_at"],
            "sampling_method": ["description", "frozen_at", "method_code"],
            "exclusion_item": ["reason_code", "source_object_ref"],
            "contamination_check": [
                "checked_at",
                "method",
                "model_output_used",
                "prior_evaluation_output_used",
                "status",
            ],
            "near_duplicate_check": ["checked_at", "counterpart_dataset_refs", "rules", "status"],
        },
    }
    if not json_values_equal_exact_type(dataset.get("loader_contract"), expected_loader):
        raise KnowledgeContractError("离线数据集加载器、资格计数或内嵌字段闭集漂移")

    processing = require_mapping(
        fixed_policies.get(profile.import_processing_policy_key),
        label=f"fixed_policies/{profile.import_processing_policy_key}",
    )
    tzdb = require_mapping(processing.get("tzdb"), label="import_package_processing/tzdb")
    try:
        tzdb_wheel_path = str(locked_tzdb_wheel_path_v1(tzdb))
    except ValueError as error:
        raise KnowledgeContractError("时区 wheel 运行路径不符合当前候选") from error
    chunking = require_mapping(fixed_policies.get("chunking"), label="fixed_policies/chunking")
    tokenizer_component = chunking.get("tokenizer_component_id")
    if not isinstance(tokenizer_component, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,126}", tokenizer_component):
        raise KnowledgeContractError("分词组件标识无效")
    _validate_release_execution(policy, tzdb_wheel_path=tzdb_wheel_path, tokenizer_component=tokenizer_component)
    _validate_isolated_paths_and_asset_preparation(fixed_policies)
    _validate_release_artifact_store(policy)
    _validate_release_identities(policy)
    _validate_release_result(policy)
    _validate_release_security(fixed_policies, policy, profile=profile)
    _validate_evaluation_not_production_gate(fixed_policies)
    _validate_project_service_inputs(root, profile=profile)


def _machine_table_ids(source: str, *, field: str, path: str) -> tuple[str, ...]:
    """从当前正文的唯一机器标识列读取值，复用表格解析与原始列数校验。"""

    matches = [
        (rows, column)
        for _, header, rows in markdown_tables(source, path=path)
        for column, cell in enumerate(header)
        if field in markdown_code_references(cell)
    ]
    if len(matches) != 1:
        raise KnowledgeContractError(f"{path} 必须恰有一个 {field} 表格列")
    rows, column = matches[0]
    values: list[str] = []
    for row in rows:
        match = re.fullmatch(r"`([^`]+)`", row[column])
        if match is None:
            raise KnowledgeContractError(f"{path} 的 {field} 必须是单个反引号机器值")
        values.append(match[1])
    if not values or len(values) != len(set(values)):
        raise KnowledgeContractError(f"{path} 的 {field} 必须非空且唯一")
    return tuple(values)


def _validate_markdown_derived_bindings(
    root: Mapping[str, Any],
    owner_sources: Mapping[str, str],
) -> None:
    """让交付配置和全部 Markdown 候选指针动态解析同一机器真源。"""

    delivery_path = "specifications/delivery_and_operations.md"
    delivery = owner_sources.get(delivery_path)
    if delivery is None:
        raise KnowledgeContractError("交付派生绑定表未纳入候选锁一致性检查")
    policy_pointers = frozenset(
        pointer for pointer in candidate_markdown_pointers(delivery, path=delivery_path)
        if pointer.startswith("#/fixed_policies/")
    )
    if not _REQUIRED_DELIVERY_POLICY_POINTERS.issubset(policy_pointers):
        missing = sorted(_REQUIRED_DELIVERY_POLICY_POINTERS - policy_pointers)
        raise KnowledgeContractError(f"交付文档缺少候选锁固定策略指针: {missing}")
    for policy_pointer in policy_pointers:
        resolve_json_pointer(root, policy_pointer, label=f"{delivery_path} 候选锁固定策略指针")
    documented_binding_ids = _machine_table_ids(delivery, field="binding_id", path=delivery_path)
    bindings = require_mapping(root.get("derived_bindings"), label="derived_bindings")
    if frozenset(documented_binding_ids) != frozenset(bindings):
        raise KnowledgeContractError("交付 binding_id 集合必须完整等于候选锁 derived_bindings")
    for binding_id in documented_binding_ids:
        resolve_json_pointer(
            root,
            f"#/derived_bindings/{binding_id}",
            label=f"{delivery_path} 派生绑定标识",
        )
    for path, source in owner_sources.items():
        for pointer in candidate_markdown_pointers(source, path=path):
            if pointer == "#/derived_bindings" or pointer.startswith("#/derived_bindings/"):
                resolve_json_pointer(root, pointer, label=f"{path} 候选锁派生绑定指针")


def validate_candidate_owner_relations(
    root: Mapping[str, Any],
    owner_sources: Mapping[str, str],
) -> None:
    """校验机器文案及组件集合与动态解析的所有者信息一致。

    参数:
        root（Mapping[str, Any]）表示提供机器文案和组件注册表的候选锁对象。
        owner_sources（Mapping[str, str]）表示按包内路径索引的稳定 Markdown 正文快照。
    """

    with markdown_parse_scope(owner_sources.values()):
        architecture = owner_sources.get("architecture_and_selection.md")
        if architecture is None:
            raise KnowledgeContractError("架构组件表未纳入候选锁一致性检查")
        components = require_mapping(root.get("components"), label="components")
        component_ids = _machine_table_ids(architecture, field="component_id", path="architecture_and_selection.md")
        if frozenset(component_ids) != frozenset(components):
            raise KnowledgeContractError("架构组件表 component_id 集合与候选 components 不一致")
        _validate_markdown_derived_bindings(root, owner_sources)
        validate_control_plane_projection(root, owner_sources)
        validate_owner_machine_projection(root, owner_sources)
