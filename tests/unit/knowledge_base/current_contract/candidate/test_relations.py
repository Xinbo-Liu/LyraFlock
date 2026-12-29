"""验证预算、嵌入、网络和存储算术关系。"""

from __future__ import annotations

import copy
from typing import Any, Literal

import pytest

from agent_contracts.knowledge.query_request import KNOWLEDGE_QUERY_RESOURCE_POLICY_V1
from scripts.docs.knowledge_base.candidate.control_projection import validate_control_plane_projection
from scripts.docs.knowledge_base.candidate.local_command_access import (
    validate_command_connection_identity,
    validate_local_command_access,
)
from scripts.docs.knowledge_base.candidate.relations import validate_candidate_relations
from scripts.docs.knowledge_base.candidate.review_relations import (
    _validate_markdown_derived_bindings,
    validate_candidate_owner_relations,
    validate_version_evaluation,
)
from scripts.docs.knowledge_base.schema.primitives import KnowledgeContractError


@pytest.mark.parametrize("note", ("TODO choose later", "由实施者选择", "approved"))
def test_local_command_policy_rejects_undefined_explanation_fields(
    note: str,
    candidate_document: dict[str, Any],
) -> None:
    """本机命令 owner 按字段合同拒绝自由说明，判定不依赖说明中是否出现占位词。"""
    policies = candidate_document["fixed_policies"]
    policies["local_command_access"]["implementation_note"] = note

    with pytest.raises(KnowledgeContractError, match="本机命令策略字段固定集合"):
        validate_local_command_access(candidate_document, policies)


def _control_source(candidate_document: dict[str, Any]) -> str:
    """从机器真源构造满足一致性解析器的最小必要命令表。"""

    command_access = candidate_document["fixed_policies"]["local_command_access"]
    commands = command_access["external_state_change_commands"]
    request_fields = command_access["state_change_request_contract"]["required_envelope_fields"]
    rows: list[str] = []
    for command, record in commands.items():
        payload = ",".join(record["payload_fields"])
        payload_cell = "无" if not payload else f"`{payload}`"
        rows.append(f"| 命令 | `{command}` | {payload_cell} | 动作 |\n")
    request_rows = "".join(f"| 字段 | `{field}` | 类型 | 约束 |\n" for field in request_fields)
    return (
        "| 中文字段 | 机器字段 | 类型 | 固定约束 |\n"
        "|---|---|---|---|\n"
        f"{request_rows}\n"
        "| 中文命令职责 | 机器命令 | 参数键 | 服务端结果或动作 |\n"
        "|---|---|---|---|\n"
        f"{''.join(rows)}"
    )


def test_control_projection_reads_rendered_tables_with_escaped_cells(candidate_document: dict[str, Any]) -> None:
    """命令与请求字段来自正文表格，代码示例、历史引文及单元格内的竖线均可保留。"""
    example = _control_source(candidate_document)
    active = example.replace("| 动作 |", r"| 读取 \| 核对 |", 1)
    quotation = "\n".join("> " + line for line in example.splitlines())
    source = f"{active}\n```markdown\n{example}```\n\n{quotation}\n"
    validate_control_plane_projection(candidate_document, {"specifications/control_plane.md": source})


@pytest.mark.parametrize(
    "mutation",
    (
        "missing_command",
        "payload_drift",
        "duplicate_command",
        "candidate_command_missing",
    ),
)
def test_control_projection_rejects_command_contract_drift(
    mutation: str,
    candidate_document: dict[str, Any],
) -> None:
    """外部命令必须等于必要意图集合并只携带最小参数。"""

    source = _control_source(candidate_document)
    commands = candidate_document["fixed_policies"]["local_command_access"]["external_state_change_commands"]
    first_command = next(iter(commands))
    first_nonempty = next(record for record in commands.values() if record["payload_fields"])
    if mutation == "missing_command":
        source = source.replace(f"`{first_command}`", "`missing.command.v1`", 1)
    elif mutation == "payload_drift":
        payload = ",".join(first_nonempty["payload_fields"])
        source = source.replace(f"`{payload}`", f"`{payload},extra_ref`", 1)
    elif mutation == "duplicate_command":
        source += next(line for line in source.splitlines() if line.startswith("| 命令 |")) + "\n"
    else:
        commands.pop(first_command)

    with pytest.raises(KnowledgeContractError):
        validate_control_plane_projection(candidate_document, {"specifications/control_plane.md": source})


@pytest.mark.parametrize("resource_key", (None, *KNOWLEDGE_QUERY_RESOURCE_POLICY_V1))
def test_real_candidate_relations_close_from_candidate_values(
    candidate_document: dict[str, Any],
    resource_key: str | None,
) -> None:
    """版本规范须与运行资源值等同，任一单项漂移不能仅靠预算求和通过。"""
    if resource_key is None:
        validate_candidate_relations(candidate_document)
        return
    resources = candidate_document["fixed_policies"]["query_resources"]
    resources[resource_key] += 1
    with pytest.raises(KnowledgeContractError):
        validate_candidate_relations(candidate_document)


@pytest.mark.parametrize(
    ("policy_path", "value"),
    (
        (
            ("version_evaluation", "execution", "candidate_execution", "active_application_postgres_commit_allowed"),
            True,
        ),
        (("version_evaluation", "execution", "candidate_execution", "required_version_state"), "active"),
        (("deployment", "environment_paths", "production_gate_bypass_allowed"), True),
        (("deployment", "environment_paths", "isolated_test", "run_path_template"), "<approved_test_root>/assets"),
        (
            ("deployment", "environment_paths", "isolated_test", "application_runtime_binding", "schema_version"),
            3,
        ),
        (
            ("deployment", "environment_paths", "isolated_test", "external_forwarded_port_source"),
            "fixed_forwarded_port",
        ),
        (("deployment", "environment_paths", "isolated_test", "production_claims_allowed"), True),
        (("supply_chain", "asset_preparation", "cached_verification_result_allowed"), True),
        (("supply_chain", "asset_preparation", "fixed_signature_version_code"), "reject_by_database_age"),
        (("supply_chain", "asset_preparation", "expired_signature_code"), "prepare_latest"),
        (("supply_chain", "asset_preparation", "distribution", "online_scope_code"), "any_url"),
        (("supply_chain", "asset_preparation", "distribution", "project_image_source_code"), "nearest_tag"),
        (("supply_chain", "asset_preparation", "publication_eligibility", "generated_model_assets_allowed"), True),
        (("supply_chain", "asset_preparation", "credentials", "argv_index_git_persistence_allowed"), 1),
    ),
)
def test_candidate_evaluation_cannot_bypass_isolation_or_reuse_acceptance(
    candidate_document: dict[str, Any],
    policy_path: tuple[str, ...],
    value: Any,
) -> None:
    """候选只读评测不能要求提前启用、写会话或扩大隔离证据和资产缓存的权限。"""

    policies = candidate_document["fixed_policies"]
    target = policies
    for field in policy_path[:-1]:
        target = target[field]
    target[policy_path[-1]] = value
    with pytest.raises(KnowledgeContractError):
        validate_version_evaluation(candidate_document, policies)


@pytest.mark.parametrize(
    "field", ("state_root", "control_helper", "control_helper_digest", "maintenance_configuration_digest"),
)
def test_application_binding_declaration_requires_runtime_maintenance_fields(
    candidate_document: dict[str, Any], field: str,
) -> None:
    """合同不能遗漏运行绑定必需的状态目录、维护程序或配置身份。"""
    policies = candidate_document["fixed_policies"]
    binding = policies["deployment"]["environment_paths"]["isolated_test"]["application_runtime_binding"]
    binding["record_fields"].remove(field)
    with pytest.raises(KnowledgeContractError, match="隔离部署"):
        validate_version_evaluation(candidate_document, policies)


@pytest.mark.parametrize("access_kind", ("postgres_control", "qdrant_management"))
@pytest.mark.parametrize(
    "mutation",
    (
        "unregistered_flow",
        "wrong_source",
        "wrong_target",
        "wrong_port",
        "wrong_permission",
        "oversized_port",
        "non_ascii_port",
        "leading_zero_port",
        "duplicate_registration",
        "external_network",
        "detached_source",
        "detached_target",
        "wrong_component_role",
        "wrong_protocol",
        "unknown_secret",
        "wrong_secret_kind",
        "wrong_consumer",
    ),
)
def test_command_connections_follow_registered_identity(
    candidate_document: dict[str, Any],
    access_kind: Literal["postgres_control", "qdrant_management"],
    mutation: str,
) -> None:
    """名字像数据库或检索服务，也不能替代实际流量、组件与凭据的授权关系。"""

    policies = candidate_document["fixed_policies"]
    deployment = policies["deployment"]
    service_code = "kbctl" if access_kind == "postgres_control" else "kb-qdrant-control-once"
    profile = (
        deployment["services"][service_code]
        if service_code == "kbctl"
        else deployment["operation_task_profiles"][service_code]
    )
    network = deployment["networks"]["knowledge_data"]
    flow = profile["allowed_flow_codes"][0]
    source, endpoint = flow.split("->")
    target_code, port, permission = endpoint.split(":")
    target = deployment["services"][target_code]
    component = candidate_document["components"][target["component_id"]]
    secret_id = profile["file_secret_ids"][0]
    entry = policies["secret_files"]["entries"][secret_id]
    if mutation == "unregistered_flow":
        profile["allowed_flow_codes"].append(f"{source}->fake-postgres-qdrant:65535:{permission}")
    elif mutation == "wrong_source":
        changed = f"backend->{endpoint}"
        profile["allowed_flow_codes"].append(changed)
        network["allowed_flow_codes"].append(changed)
    elif mutation == "wrong_target":
        other_target = "kb-qdrant" if access_kind == "postgres_control" else "kb-postgres"
        changed = f"{source}->{other_target}:{port}:{permission}"
        profile["allowed_flow_codes"].append(changed)
        network["allowed_flow_codes"].append(changed)
    elif mutation == "wrong_port":
        profile["allowed_flow_codes"].append(f"{source}->{target_code}:{int(port) + 1}:{permission}")
    elif mutation in {"oversized_port", "non_ascii_port", "leading_zero_port"}:
        invalid_port = {
            "oversized_port": "9" * 5000,
            "non_ascii_port": "５４３２",
            "leading_zero_port": "0" + port,
        }[mutation]
        profile["allowed_flow_codes"].append(f"{source}->{target_code}:{invalid_port}:{permission}")
    elif mutation == "wrong_permission":
        changed = f"{source}->{target_code}:{port}:superuser"
        profile["allowed_flow_codes"].append(changed)
        network["allowed_flow_codes"].append(changed)
    elif mutation == "duplicate_registration":
        network["allowed_flow_codes"].append(flow)
    elif mutation == "external_network":
        network["internal"] = False
    elif mutation == "detached_source":
        profile["network_addresses"] = ["none"]
    elif mutation == "detached_target":
        target["network_addresses"] = ["none"]
    elif mutation == "wrong_component_role":
        component["champion_role_code"] = "unrelated_service"
    elif mutation == "wrong_protocol":
        component["protocol_id"] = "different_protocol_v1"
    elif mutation == "unknown_secret":
        profile["file_secret_ids"].append("fake-postgres-qdrant-secret")
    elif mutation == "wrong_secret_kind":
        entry["binding"]["kind"] = "postgres_bootstrap_superuser"
    else:
        entry["consumers"].remove(service_code)

    with pytest.raises(KnowledgeContractError):
        validate_command_connection_identity(
            candidate_document,
            policies,
            profile,
            service_code=service_code,
            access_kind=access_kind,
            label=service_code,
        )


@pytest.mark.parametrize("access_kind", ("postgres_control", "qdrant_management"))
def test_command_connections_accept_registered_renames_and_port_changes(
    candidate_document: dict[str, Any],
    access_kind: Literal["postgres_control", "qdrant_management"],
) -> None:
    """目标代号、凭据代号、端口与协议版本可随真源演进，不受名称关键词或批准副本限制。"""

    policies = candidate_document["fixed_policies"]
    deployment = policies["deployment"]
    service_code = "kbctl" if access_kind == "postgres_control" else "kb-qdrant-control-once"
    profile = (
        deployment["services"][service_code]
        if service_code == "kbctl"
        else deployment["operation_task_profiles"][service_code]
    )
    network = deployment["networks"]["knowledge_data"]
    flow = profile["allowed_flow_codes"][0]
    source, endpoint = flow.split("->")
    target_code, port, permission = endpoint.split(":")
    renamed_target = "storage-main"
    target = deployment["services"].pop(target_code)
    deployment["services"][renamed_target] = target
    network["members"][renamed_target] = network["members"].pop(target_code)
    changed = f"{source}->{renamed_target}:{int(port) + 1}:{permission}"
    network["allowed_flow_codes"][network["allowed_flow_codes"].index(flow)] = changed
    profile["allowed_flow_codes"] = [changed]
    component = candidate_document["components"][target["component_id"]]
    component["protocol_id"] = component["protocol_id"].rsplit("_v", 1)[0] + "_v2"
    secret_id = profile["file_secret_ids"][0]
    entries = policies["secret_files"]["entries"]
    entries["credential_alpha"] = entries.pop(secret_id)
    profile["file_secret_ids"][0] = "credential_alpha"
    profile["network_addresses"] = [f"{address} only" for address in profile["network_addresses"]]
    target["network_addresses"] = [f"{address} only" for address in target["network_addresses"]]

    validate_command_connection_identity(
        candidate_document,
        policies,
        profile,
        service_code=service_code,
        access_kind=access_kind,
        label=service_code,
    )


@pytest.mark.parametrize("boundary", ("postgres", "qdrant", "observation"))
def test_command_validation_rejects_unregistered_names_at_public_boundaries(
    candidate_document: dict[str, Any],
    boundary: str,
) -> None:
    """从关系与本机命令公开入口证明伪端点不能因名字包含产品名而取得授权。"""

    policies = candidate_document["fixed_policies"]
    deployment = policies["deployment"]
    kbctl = deployment["services"]["kbctl"]
    if boundary == "postgres":
        profile = kbctl
        forged = "unregistered->fake-postgres:65535:superuser"
    elif boundary == "qdrant":
        profile = deployment["operation_task_profiles"]["kb-qdrant-control-once"]
        forged = "unregistered->fake-qdrant:65535:superuser"
    else:
        profile = kbctl["mount_profiles"]["administrative_control"]["intent_bindings"]["observation_only"]
        forged = "unregistered->fake-postgres:65535:superuser"
    profile["allowed_flow_codes"].append(forged)

    with pytest.raises(KnowledgeContractError):
        if boundary == "observation":
            validate_local_command_access(candidate_document, policies)
        else:
            validate_candidate_relations(candidate_document)


def test_command_secret_role_must_belong_to_actual_service(candidate_document: dict[str, Any]) -> None:
    """数据库登录凭据必须属于当前服务登记角色，不能借用其他服务的查询身份。"""

    policies = candidate_document["fixed_policies"]
    kbctl = policies["deployment"]["services"]["kbctl"]
    secret_id = kbctl["file_secret_ids"][0]
    policies["secret_files"]["entries"][secret_id]["binding"]["role_id"] = "kb_query_reader"
    with pytest.raises(KnowledgeContractError, match="当前服务登记的登录角色"):
        validate_command_connection_identity(
            candidate_document,
            policies,
            kbctl,
            service_code="kbctl",
            access_kind="postgres_control",
            label="kbctl",
        )


@pytest.mark.parametrize("leaf", ("observation_only", "state_change", "copied_migration"))
def test_nonmigration_intents_cannot_borrow_service_migration_credentials(
    candidate_document: dict[str, Any],
    leaf: str,
) -> None:
    """服务级凭据并集不授权任意叶节点迁移权限，复制迁移配置也不能取得唯一入口身份。"""

    policies = candidate_document["fixed_policies"]
    kbctl = policies["deployment"]["services"]["kbctl"]
    registration = policies["secret_files"]["postgres_initialization"]["migration_entry"]
    migration = kbctl["mount_profiles"][registration["mount_profile_id"]]
    if leaf == "copied_migration":
        kbctl["mount_profiles"]["copied_migration"] = copy.deepcopy(migration)
    else:
        intent = kbctl["mount_profiles"]["administrative_control"]["intent_bindings"][leaf]
        intent["file_secret_ids"] = list(migration["file_secret_ids"])
    with pytest.raises(KnowledgeContractError, match="只有唯一登记迁移配置"):
        validate_candidate_relations(candidate_document)
    if leaf == "observation_only":
        with pytest.raises(KnowledgeContractError, match="只有唯一登记迁移配置"):
            validate_local_command_access(candidate_document, policies)


def test_migration_profile_rename_preserves_unique_credential_authority(
    candidate_document: dict[str, Any], owner_sources: dict[str, str],
) -> None:
    """迁移配置重命名后同步唯一登记引用，服务并集和真实迁移叶仍可合法取用凭据。"""

    policies = candidate_document["fixed_policies"]
    kbctl = policies["deployment"]["services"]["kbctl"]
    registration = policies["secret_files"]["postgres_initialization"]["migration_entry"]
    migration = kbctl["mount_profiles"].pop(registration["mount_profile_id"])
    kbctl["mount_profiles"]["schema_setup"] = migration
    registration["mount_profile_id"] = "schema_setup"
    for profile in (kbctl, migration):
        validate_command_connection_identity(
            candidate_document,
            policies,
            profile,
            service_code="kbctl",
            access_kind="postgres_control",
            label="kbctl",
        )
    validate_candidate_relations(candidate_document)
    validate_candidate_owner_relations(candidate_document, owner_sources)


def test_command_connections_match_equivalent_ip_declarations(candidate_document: dict[str, Any]) -> None:
    """地址按 IP 值匹配，接受 IPv6 展开与压缩形式及既有 only 声明后缀。"""

    policies = candidate_document["fixed_policies"]
    deployment = policies["deployment"]
    kbctl = deployment["services"]["kbctl"]
    flow = kbctl["allowed_flow_codes"][0]
    target_code = flow.split("->", 1)[1].split(":", 1)[0]
    deployment["networks"]["knowledge_data"]["members"][target_code] = "fd00::50"
    deployment["services"][target_code]["network_addresses"] = ["knowledge_data:fd00:0:0:0:0:0:0:50 only"]
    validate_command_connection_identity(
        candidate_document,
        policies,
        kbctl,
        service_code="kbctl",
        access_kind="postgres_control",
        label="kbctl",
    )


@pytest.mark.parametrize("service_code", ("kbctl", "kb-qdrant-control-once"))
@pytest.mark.parametrize("endpoint_kind", ("source", "target"))
def test_command_connections_cannot_borrow_another_tasks_network(
    candidate_document: dict[str, Any],
    service_code: str,
    endpoint_kind: str,
) -> None:
    """只有其他任务可用的网络不能证明当前命令或其连接目标已实际挂接。"""

    policies = candidate_document["fixed_policies"]
    deployment = policies["deployment"]
    command_profile = (
        deployment["services"][service_code]
        if service_code == "kbctl"
        else deployment["operation_task_profiles"][service_code]
    )
    endpoint_profile = command_profile
    if endpoint_kind == "target":
        target_code = command_profile["allowed_flow_codes"][0].split("->", 1)[1].split(":", 1)[0]
        endpoint_profile = deployment["services"][target_code]
    endpoint_profile["network_addresses_by_task"] = {"unrelated_task": endpoint_profile["network_addresses"][0]}
    endpoint_profile["network_addresses"] = ["none"]
    access_kind: Literal["postgres_control", "qdrant_management"] = (
        "postgres_control" if service_code == "kbctl" else "qdrant_management"
    )
    with pytest.raises(KnowledgeContractError, match="未挂接实际登记网络"):
        validate_command_connection_identity(
            candidate_document,
            policies,
            command_profile,
            service_code=service_code,
            access_kind=access_kind,
            label=service_code,
        )


@pytest.mark.parametrize("intent_id", ("observation_only", "state_change"))
@pytest.mark.parametrize(
    "mount_field",
    ("content_volume_mounts", "other_command_content_volume_mounts", "read_write_mounts"),
)
def test_external_command_intents_cannot_mount_content_or_writable_directories(
    candidate_document: dict[str, Any],
    intent_id: str,
    mount_field: str,
) -> None:
    """外部命令只读单文件边界覆盖已有挂载字段，不能从旁路字段追加正文目录权限。"""

    policies = candidate_document["fixed_policies"]
    kbctl = policies["deployment"]["services"]["kbctl"]
    intent = kbctl["mount_profiles"]["administrative_control"]["intent_bindings"][intent_id]
    intent[mount_field] = ["/srv/lyraflock-kb/canonical"]
    with pytest.raises(KnowledgeContractError):
        validate_local_command_access(candidate_document, policies)


@pytest.mark.parametrize(
    "failure_kind",
    (
        "budget",
        "dimension",
        "dtype",
        "subnet",
        "duplicate_ip",
        "quota",
        "inbox_quota_projection",
        "inbox_headroom",
        "import_authority",
        "import_concurrency_order",
        "import_concurrency_duplicate",
        "inbox_busy",
        "inbox_busy_status",
        "inode",
        "postgres_rewrite",
        "postgres_wal",
        "postgres_forensic",
        "api_surface",
        "api_projection",
        "api_legacy_citation_view",
        "api_legacy_authorization_status",
        "api_revocation_resurrection",
        "api_revocation_late_result",
        "api_erasure_inherited_sources",
        "api_erasure_readback",
        "application_boundary_gate_stage",
        "application_boundary_model_method",
        "application_boundary_model_turn",
        "application_boundary_current_identity",
        "application_boundary_basis_reuse",
        "application_boundary_result_owner",
        "application_boundary_message_content",
        "version_evaluation_execution",
        "version_evaluation_management_command",
        "version_evaluation_artifact_store",
        "version_evaluation_actor",
        "version_evaluation_dataset",
        "version_evaluation_identity",
        "version_evaluation_policy_digest",
        "version_evaluation_repeat",
        "version_evaluation_terminal_manifest",
        "version_evaluation_claim",
        "version_evaluation_security",
        "version_evaluation_gate_reintroduced",
        "version_evaluation_task_profile",
        "version_evaluation_release_dependency",
        "kbctl_mount_profile_mix",
        "kbctl_backup_command",
        "kbctl_backup_secret",
        "kbctl_maintenance_root_write",
        "real_data_qualification",
        "deletion_scope",
        "deletion_mapping",
        "deletion_retention_task",
        "database_internal_function_chain",
        "source_fk_deferred",
        "project_service_build_inputs",
        "project_service_input",
    ),
)
def test_relation_mutations_fail_at_algorithmic_boundaries(
    failure_kind: str,
    candidate_document: dict[str, Any],
) -> None:
    """每种关系只改变一个输入，证明校验的是算法而非候选指纹。"""

    policies = candidate_document["fixed_policies"]
    if failure_kind == "budget":
        policies["query_resources"]["retrieval_milliseconds"] = policies["query_resources"][
            "total_deadline_milliseconds"
        ]
    elif failure_kind == "dimension":
        policies["retrieval"]["qdrant"]["dense_vector"]["dimension"] += 1
    elif failure_kind == "dtype":
        service = next(
            item for item in policies["deployment"]["services"].values() if len(item.get("component_ids", [])) > 1
        )
        component = candidate_document["components"][service["component_ids"][0]]
        component["fixed_parameters"]["dtype"] = "different"
    elif failure_kind == "subnet":
        network = next(iter(policies["deployment"]["networks"].values()))
        member = next(iter(network["members"]))
        network["members"][member] = "192.0.2.1"
    elif failure_kind == "duplicate_ip":
        network = next(item for item in policies["deployment"]["networks"].values() if len(item["members"]) > 1)
        names = list(network["members"])
        network["members"][names[1]] = network["members"][names[0]]
    elif failure_kind == "quota":
        policies["storage"]["project_quotas"][0]["hard_limit_bytes"] += 1
    elif failure_kind == "inbox_quota_projection":
        policies["import_package_processing"]["capacity"]["inbox_project_quota_bytes"] += 1
    elif failure_kind == "inbox_headroom":
        policies["import_package_processing"]["maximum_package_bytes"] += 1
    elif failure_kind == "import_authority":
        policies["import_package_processing"]["capacity"]["active_package_processing"]["authoritative_state_code"] = (
            "kb_control_operation_and_outbox"
        )
    elif failure_kind == "import_concurrency_order":
        policies["import_package_processing"]["capacity"]["active_package_processing"][
            "table_concurrency_fields"
        ].reverse()
    elif failure_kind == "import_concurrency_duplicate":
        fields = policies["import_package_processing"]["capacity"]["active_package_processing"][
            "table_concurrency_fields"
        ]
        fields.append(fields[-1])
    elif failure_kind == "inbox_busy":
        policies["import_package_processing"]["capacity"]["inbox_busy_outcome"]["reason_code"] = "resource_saturated"
    elif failure_kind == "inbox_busy_status":
        policies["import_package_processing"]["capacity"]["inbox_busy_outcome"]["operation_status"] = (
            "failed_terminal"
        )
    elif failure_kind == "inode":
        policies["storage"]["inode_capacity"]["formal_hard_limit_sum"] += 1
    elif failure_kind == "postgres_rewrite":
        policies["deletion"]["application_postgres_deletion_controls"]["relation_rewrite_code"] = "delete_only"
    elif failure_kind == "postgres_wal":
        policies["deletion"]["application_postgres_deletion_controls"]["wal_retirement_code"] = "checkpoint_only"
    elif failure_kind == "postgres_forensic":
        controls = policies["deletion"]["application_postgres_deletion_controls"]
        controls["raw_block_forensic_erasure_claim_allowed"] = True
    elif failure_kind == "api_surface":
        policies["api"]["task_result_authorization"]["surfaces"].pop()
    elif failure_kind == "api_projection":
        policies["api"]["task_result_authorization"]["read_denial_mutates_persistent_result"] = True
    elif failure_kind == "api_legacy_citation_view":
        policies["api"]["citation_view"] = {"maximum_citations": 12}
    elif failure_kind == "api_legacy_authorization_status":
        policies["api"]["authorization_status_codes"] = [404, 503, 410]
    elif failure_kind == "api_revocation_resurrection":
        policies["api"]["task_result_revocation"]["automatic_resurrection_allowed"] = True
    elif failure_kind == "api_revocation_late_result":
        policies["api"]["task_result_revocation"]["late_result_adoption_code"] = "unconditional_write"
    elif failure_kind == "api_erasure_inherited_sources":
        policies["api"]["task_result_revocation"]["permanent_deletion"]["scope_code"] = "original_sources_only"
    elif failure_kind == "api_erasure_readback":
        policies["api"]["task_result_revocation"]["permanent_deletion"]["independent_readback_required"] = False
    elif failure_kind == "application_boundary_gate_stage":
        policies["application_query_boundary"]["query_gate_enforcement_stage_code"] = "conversation_create"
    elif failure_kind == "application_boundary_model_method":
        policies["application_query_boundary"]["execution_owner"]["model_method_code"] = "generate"
    elif failure_kind == "application_boundary_model_turn":
        policies["application_query_boundary"]["execution_owner"]["model_turn_code"] = "unvalidated_text"
    elif failure_kind == "application_boundary_current_identity":
        policies["application_query_boundary"]["reauthorization_contract"]["identity_source_code"] = (
            "cached_admission_snapshot"
        )
    elif failure_kind == "application_boundary_basis_reuse":
        policies["application_query_boundary"]["knowledge_route"]["basis_authorizes_later_reads"] = True
    elif failure_kind == "application_boundary_result_owner":
        policies["application_query_boundary"]["result_ownership"]["store_code"] = "ConversationStore"
    elif failure_kind == "application_boundary_message_content":
        policies["application_query_boundary"]["result_ownership"]["message_content_code"] = "fixed_status_and_task_ref"
    elif failure_kind == "version_evaluation_execution":
        policies["version_evaluation"]["execution"]["management_command_forbidden"] = False
    elif failure_kind == "version_evaluation_management_command":
        policies["version_evaluation"]["command_code"] = "evaluation.version_evaluation.execute.v1"
    elif failure_kind == "version_evaluation_artifact_store":
        policies["version_evaluation"]["artifact_store"]["write_mode"] = "replace_existing"
    elif failure_kind == "version_evaluation_actor":
        policies["version_evaluation"]["actor_model"] = "external_evaluator_required"
    elif failure_kind == "version_evaluation_dataset":
        policies["version_evaluation"]["dataset"]["freeze_before_run"] = False
    elif failure_kind == "version_evaluation_identity":
        policies["version_evaluation"]["run_identity_fields"].pop()
    elif failure_kind == "version_evaluation_policy_digest":
        policies["version_evaluation"]["evaluation_policy_digest_code"] = "different"
    elif failure_kind == "version_evaluation_repeat":
        policies["version_evaluation"]["result_contract"]["repeat_execution_allowed"] = False
    elif failure_kind == "version_evaluation_terminal_manifest":
        policies["version_evaluation"]["result_contract"]["terminal_run_manifest_code"] = "optional"
    elif failure_kind == "version_evaluation_claim":
        policies["version_evaluation"]["independent_external_validation_claim_allowed"] = True
    elif failure_kind == "version_evaluation_security":
        policies["version_evaluation"]["sensitive_data_policy_refs"].pop()
    elif failure_kind == "version_evaluation_gate_reintroduced":
        policies["gate_registry"]["KB-GENERATION-EVALUATION-01"] = {
            "owner_contract_id": "KB-ACC-001",
            "verification_contract": {"owner_evidence_schema_id": "KnowledgeVersionEvaluationResultV1"},
        }
    elif failure_kind == "version_evaluation_task_profile":
        policies["version_evaluation"]["execution"]["task_profile"]["file_secret_ids"].clear()
    elif failure_kind == "version_evaluation_release_dependency":
        policies["version_evaluation"]["result_contract"]["development_observation_only"] = False
    elif failure_kind == "kbctl_mount_profile_mix":
        policies["deployment"]["services"]["kbctl"]["mount_profile_mix_forbidden"] = False
    elif failure_kind == "kbctl_backup_command":
        policies["deployment"]["services"]["kbctl"]["mount_profiles"]["internal_backup_control"][
            "route_registry_ref"
        ] = "#/fixed_policies/recovery/missing_routes"
    elif failure_kind == "kbctl_backup_secret":
        policies["deployment"]["services"]["kbctl"]["mount_profiles"]["internal_backup_control"][
            "file_secret_ids"
        ].append("qdrant_management_api_key")
    elif failure_kind == "kbctl_maintenance_root_write":
        policies["deployment"]["services"]["kbctl"]["mount_profiles"]["internal_maintenance"]["intent_bindings"][
            "run_due"
        ]["read_write_mounts"].append("/srv/lyraflock-kb/canonical/evaluation")
    elif failure_kind == "real_data_qualification":
        policies["version_evaluation"]["representative_real_dataset_qualification"]["minimum_samples_by_route"][
            "exact_identifier"
        ] = 0
    elif failure_kind == "deletion_scope":
        policies["deletion"]["subject_kind_codes"].pop()
    elif failure_kind == "deletion_mapping":
        policies["deletion"]["subject_to_target_kinds"].popitem()
    elif failure_kind == "deletion_retention_task":
        policies["version_evaluation"]["artifact_store"]["retention_task_code"] = "other"
    elif failure_kind == "database_internal_function_chain":
        policies["database_blueprint"]["object_grants"]["kb_control_owner"]["function_execute"].pop()
    elif failure_kind == "source_fk_deferred":
        policies["database_blueprint"]["controlled_schema_relationships"]["source_first_version_deferred_pair"][
            "foreign_key_code"
        ] = "immediate"
    elif failure_kind == "project_service_build_inputs":
        candidate_document["derived_bindings"]["knowledge-project-service-image-digest"]["build_inputs"][
            "source_include_patterns"
        ].clear()
    else:
        candidate_document["derived_bindings"]["knowledge-project-service-image-digest"]["input_identity_refs"].pop()

    with pytest.raises(KnowledgeContractError):
        validate_candidate_relations(candidate_document)


def test_owner_relations_require_complete_component_table(
    candidate_document: dict[str, Any],
    owner_sources: dict[str, str],
) -> None:
    """完整所有者链要求架构组件表覆盖全部组件，删除一条真实登记即失败。"""

    path = "architecture_and_selection.md"
    component_id = next(iter(candidate_document["components"]))
    lines = owner_sources[path].splitlines(keepends=True)
    matching = [line for line in lines if line.startswith("|") and f"`{component_id}`" in line]
    assert len(matching) == 1
    sources = {**owner_sources, path: owner_sources[path].replace(matching[0], "")}
    with pytest.raises(KnowledgeContractError, match="component_id 集合"):
        validate_candidate_owner_relations(candidate_document, sources)


def test_owner_relations_resolve_delivery_table_and_markdown_binding_pointers(
    candidate_document: dict[str, Any],
    owner_sources: dict[str, str],
) -> None:
    """交付表和当前 Markdown 指针动态命中候选锁，普通说明不成为绑定登记。"""

    delivery_path = "specifications/delivery_and_operations.md"
    pointer_path = "specifications/query_and_answers.md"
    policy = "#/fixed_policies/gate_enforcement"
    link = f"[准出策略](../candidate-lock.json{policy})"
    binding_id = next(iter(candidate_document["derived_bindings"]))
    pointer = f"#/derived_bindings/{binding_id}"
    delivery = owner_sources[delivery_path].replace(f"`{policy}`", link)
    assert link in delivery
    delivery += "\n正文示例中的 `restic-metadata-v1` 和 `restic-bulk-v1` 不登记为派生绑定。\n"
    sources = {delivery_path: delivery, pointer_path: f"`{pointer}` 与 `{pointer}/procedure_id`"}
    _validate_markdown_derived_bindings(candidate_document, sources)

    # 文档里的表格、策略和其他章节的指针都要能在本次候选中解析。
    with pytest.raises(KnowledgeContractError, match="binding_id 集合"):
        _validate_markdown_derived_bindings({**candidate_document, "derived_bindings": {}}, sources)
    with pytest.raises(KnowledgeContractError, match="候选锁派生绑定指针"):
        _validate_markdown_derived_bindings(
            candidate_document, {**sources, pointer_path: "`#/derived_bindings/missing-binding`"},
        )
    with pytest.raises(KnowledgeContractError, match="固定策略指针"):
        _validate_markdown_derived_bindings({**candidate_document, "fixed_policies": {}}, sources)

    # 围栏中的样例不能补足缺失的正式引用。
    quoted = delivery.replace(link, "准出策略") + f"\n```text\n{policy}\n```\n"
    with pytest.raises(KnowledgeContractError, match="缺少候选锁固定策略指针"):
        _validate_markdown_derived_bindings(candidate_document, {**sources, delivery_path: quoted})

    # 正文完全相同，候选移除嵌套字段后仍须重新解析目标。
    del candidate_document["derived_bindings"][binding_id]["procedure_id"]
    with pytest.raises(KnowledgeContractError, match="候选锁派生绑定指针"):
        _validate_markdown_derived_bindings(candidate_document, sources)
