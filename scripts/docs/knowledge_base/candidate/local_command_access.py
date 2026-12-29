"""校验本机命令启动边界、规范请求与操作者身份注入。"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from typing import Any, Final, Literal

from agent_contracts.deployment.runtime_layout import (
    HOST_CONTROL_SECURE_PATH_V1,
    HOST_NOLOGIN_SHELL_PATH,
    KNOWLEDGE_KBCTL_LAUNCH_PATH,
    KNOWLEDGE_KBCTL_REQUEST_ROOT_PATH,
    KNOWLEDGE_KBCTL_SUDOERS_PATH,
    KNOWLEDGE_MAINTENANCE_ACCOUNT_NAME_V1,
    KNOWLEDGE_MAINTENANCE_UID_V1,
    KNOWLEDGE_MANAGED_UNIT_PREFIX_V1,
    KNOWLEDGE_OPERATOR_GROUP_NAME_V1,
    KNOWLEDGE_REQUEST_TARGET_PATH,
    KNOWLEDGE_SERVICE_GID_V1,
    KNOWLEDGE_SERVICE_GROUP_NAME_V1,
    SYSTEMD_UNIT_ROOT_PATH,
)
from knowledge_base.domain.governance.binding_identity import KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_BINDING_ID_V1
from knowledge_base.domain.governance.control import (
    InternalControlCommandV1,
    InternalDueTaskSetV1,
    background_control_units_v1,
)
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    json_values_equal_exact_type,
    require_mapping,
    require_nonempty_string,
    require_sequence,
    require_unique_string_set,
    resolve_json_pointer,
)

_FAILURE_CODES: Final[frozenset[str]] = frozenset(
    {
        "launcher_binding_unavailable",
        "caller_not_permitted",
        "request_digest_conflict",
    }
)
_LAUNCHER_RECEIPT_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "direct_container_invocation_blocked",
        "effective_authorization_digest",
        "installation_dependency_digest",
        "launcher_digest",
        "maintenance_account_stat_digest",
        "maintenance_service_unit_digest",
        "maintenance_timer_unit_digest",
        "maintenance_uid_command_probe",
        "operator_internal_command_negative_probe",
        "sudoers_digest",
    }
)
_VERSIONED_CODE: Final = re.compile(r"(?P<base>[a-z][a-z0-9_]*)_v[1-9][0-9]*")


def _validate_request_and_status(policy: Mapping[str, Any]) -> None:
    """冻结状态变更的规范请求与不建请求对象的只读查询。"""

    request = require_mapping(
        policy.get("state_change_request_contract"),
        label="local_command_access/state_change_request_contract",
    )
    expected_request = {
        "schema_id": "AdministrativeCommandRequestV1",
        "canonicalization_code": "rfc8785_json",
        "required_envelope_fields": [
            "schema_version",
            "operation_ref",
            "command_type",
            "space_ref",
            "expected_access_revision",
            "payload",
        ],
        "operation_ref_code": "uuidv7",
        "request_digest_derivation_code": "sha256_rfc8785_full_request",
        "caller_uid_injection_code": "sudo_invoking_posix_uid",
        "additional_envelope_fields_forbidden": True,
    }
    if not json_values_equal_exact_type(request, expected_request):
        raise KnowledgeContractError("本机状态变更请求的规范字段、摘要或操作者注入合同不一致")

    status = require_mapping(
        policy.get("operation_status_read_contract"),
        label="local_command_access/operation_status_read_contract",
    )
    expected_status = {
        "exact_cli": "kbctl operation status --operation-ref <UUID>",
        "scope_derivation_code": "derive_from_target_operation_row",
        "operation_record_creation_forbidden": True,
        "request_object_forbidden": True,
        "external_security_credential_input_forbidden": True,
    }
    if not json_values_equal_exact_type(status, expected_status):
        raise KnowledgeContractError("operation status 必须保持无请求对象、无新操作和无管理凭据的只读查询")


def _validate_replay(policy: Mapping[str, Any]) -> None:
    """校验幂等、防冲突和固定失败码。"""

    expected_idempotency = {
        "identity_code": "operation_ref+request_digest",
        "same_ref_same_digest_code": "return_existing_state",
        "same_ref_different_digest_code": "request_digest_conflict",
        "immutable_operation_audit": True,
    }
    if not json_values_equal_exact_type(
        require_mapping(policy.get("idempotency"), label="local_command_access/idempotency"), expected_idempotency,
    ):
        raise KnowledgeContractError("本机命令的幂等、防冲突或不可变操作记录合同不一致")

    if require_unique_string_set(
        policy.get("failure_codes"), label="local_command_access/failure_codes"
    ) != _FAILURE_CODES:
        raise KnowledgeContractError("本机命令失败码固定集合不一致")


def _validate_launcher_binding(root: Mapping[str, Any], policy: Mapping[str, Any]) -> None:
    """冻结 root 启动器、sudoers、单一操作者组与调用者 UID 注入。"""

    if policy.get("launcher_binding_id") != KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_BINDING_ID_V1:
        raise KnowledgeContractError("本机命令必须引用唯一 launcher 环境绑定")
    bindings = require_mapping(root.get("derived_bindings"), label="derived_bindings")
    binding = require_mapping(
        bindings.get(KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_BINDING_ID_V1),
        label=f"derived_bindings/{KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_BINDING_ID_V1}",
    )
    procedure_code = binding.get("binding_contract", {}).get("binding_procedure_code")
    procedure_match = _VERSIONED_CODE.fullmatch(procedure_code) if isinstance(procedure_code, str) else None
    if (
        procedure_match is None
        or procedure_match.group("base") != "verify_root_owned_launcher_sudoers_group_and_direct_invocation_block"
    ):
        raise KnowledgeContractError("本机命令启动器绑定步骤必须使用对应职责的版本化标识")
    launcher_path = str(KNOWLEDGE_KBCTL_LAUNCH_PATH)
    maintenance_unit_stem = (
        KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + InternalDueTaskSetV1.QDRANT_CONTROL.unit_code
    )
    expected_contract = {
        "launcher_path": launcher_path,
        "launcher_owner_uid": 0,
        "launcher_owner_gid": 0,
        "launcher_mode": "0750",
        "sudoers_path": str(KNOWLEDGE_KBCTL_SUDOERS_PATH),
        "sudoers_owner_uid": 0,
        "sudoers_owner_gid": 0,
        "sudoers_mode": "0440",
        "sudoers_env_reset_required": True,
        "sudoers_secure_path": HOST_CONTROL_SECURE_PATH_V1,
        "operator_group": KNOWLEDGE_OPERATOR_GROUP_NAME_V1,
        "direct_container_invocation_forbidden": True,
        "binding_procedure_code": procedure_code,
        "service_group_contract": {
            "group_name": KNOWLEDGE_SERVICE_GROUP_NAME_V1,
            "gid": KNOWLEDGE_SERVICE_GID_V1,
            "login_members_forbidden": True,
            "shared_members_with_operator_group_forbidden": True,
        },
        "systemd_maintenance_contract": {
            "account_name": KNOWLEDGE_MAINTENANCE_ACCOUNT_NAME_V1,
            "uid": KNOWLEDGE_MAINTENANCE_UID_V1,
            "gid": KNOWLEDGE_SERVICE_GID_V1,
            "login_shell": str(HOST_NOLOGIN_SHELL_PATH),
            "service_unit_path": str(SYSTEMD_UNIT_ROOT_PATH / (maintenance_unit_stem + ".service")),
            "timer_unit_path": str(SYSTEMD_UNIT_ROOT_PATH / (maintenance_unit_stem + ".timer")),
            "unit_owner_uid": 0,
            "unit_owner_gid": 0,
            "unit_mode": "0644",
            "service_user": "root",
            "service_group": "root",
            "unit_supplementary_group_assignments": [],
            "effective_process_supplementary_gids": [],
            "no_new_privileges": True,
            "systemd_environment_property": "",
            "unit_environment_assignments": [],
            "exact_exec_argv": [
                launcher_path,
                "internal",
                "run-due",
                "--task-set",
                "qdrant-control",
                "--reconcile-result-unknown",
            ],
            "sudo_invocation_forbidden": True,
            "docker_group_membership_forbidden": True,
            "operator_group_invocation_forbidden": True,
            "other_internal_command_forbidden": True,
        },
        "request_construction_contract": {
            "source_code": "validated_cli_arguments_only",
            "client_request_file_forbidden": True,
            "canonicalization_code": "rfc8785_json",
            "tmpfs_directory_template": f"{KNOWLEDGE_KBCTL_REQUEST_ROOT_PATH}/<invocation_ref>",
            "canonical_file_name": "request.json",
            "canonical_file_mode": "0440",
            "container_mount_target": str(KNOWLEDGE_REQUEST_TARGET_PATH),
            "container_mount_mode": "single_file_read_only",
            "cleanup_after_task_exit_required": True,
        },
        "direct_root_internal_contract": {
            "caller_source_code": "direct_root",
            "caller_uid": 0,
            "caller_gid": 0,
            "run_due_argument_sets": [list(item.arguments) for item in InternalDueTaskSetV1
                                      if item is not InternalDueTaskSetV1.QDRANT_CONTROL],
            "operation_commands": ["process-import-package", "process-knowledge-version-build"],
            "operation_argument_code": "--operation-ref",
            "exact_access_change_argument_sets": [
                ["internal", InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE.value],
            ],
            "access_change_scan_task_types": ["source.rights_expire.internal.v1", "kb-deletion-once"],
            "access_change_followup": {
                "task_service_mapping": {item.task_type.value: KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + item.unit_code
                                         + ".service" for item in background_control_units_v1()},
                "source_code": "related_original_operation_progress_task_types",
                "access_publication_hints": ["none", "required", "unavailable"],
                "trigger_code": "verified_execution_envelope_then_broker_finish_exact_cleanup_slot_release",
                "business_state_code": "database_task_types_confirmed_within_one_observation_window",
                "failure_code": "preserve_original_command_exit_and_pending_state_then_retry_on_existing_timer",
                "standard_streams_code": "exact_public_stdout_before_cleanup_stderr_original_channel",
                "maximum_observation_seconds": 5,
                "service_start_code": "systemctl_no_block_exact_loaded_service",
                "excluded_route_codes": ["observation", "database_migrate", "access_change_publish_due"],
            },
            "systemd_identity_substitution_forbidden": True,
            "sudo_operator_forbidden": True,
        },
    }
    if not json_values_equal_exact_type(
        require_mapping(binding.get("binding_contract"), label="launcher/binding_contract"),
        expected_contract,
    ):
        raise KnowledgeContractError("本机命令启动器的路径、属主、权限、组或身份注册表合同不一致")
    if (
        require_unique_string_set(binding.get("required_evidence_fields"), label="launcher/required_evidence_fields")
        != _LAUNCHER_RECEIPT_FIELDS
    ):
        raise KnowledgeContractError("本机命令启动器绑定回执字段固定集合不一致")


def _validate_launcher_and_clock_contract(fixed_policies: Mapping[str, Any]) -> None:
    """核对本机启动器的阻断范围及 PostgreSQL UTC、BOOTTIME 和到期边界。"""

    gates = require_mapping(fixed_policies.get("gate_registry"), label="fixed_policies/gate_registry")
    launcher_gate = require_mapping(
        gates.get("KB-LOCAL-COMMAND-LAUNCHER-01"),
        label="gate_registry/KB-LOCAL-COMMAND-LAUNCHER-01",
    )
    if launcher_gate.get("blocked_operation_codes") != ["local_command_execution"]:
        raise KnowledgeContractError("本机启动器门禁必须只阻断本机命令执行")
    if "KB-TIME-01" in gates:
        raise KnowledgeContractError("单宿主时间仅使用数据库 UTC 与 BOOTTIME，不接受自建时间制品门禁")
    host_clock = require_mapping(fixed_policies.get("host_clock"), label="host_clock")
    if set(host_clock) != {
        "current_utc_source",
        "duration_clock",
        "expiry_boundary",
    }:
        raise KnowledgeContractError("宿主时间策略字段固定集合不一致")
    if (
        host_clock.get("current_utc_source") != "postgresql_clock_timestamp_utc"
        or host_clock.get("duration_clock") != "CLOCK_BOOTTIME"
        or host_clock.get("expiry_boundary") != "equal_is_expired"
    ):
        raise KnowledgeContractError("PostgreSQL UTC、单调时钟或到期边界合同不一致")


def _command_service_profile(
    root: Mapping[str, Any], services: Mapping[str, Any], service_code: str,
) -> Mapping[str, Any]:
    """从服务登记解析实际运行配置，保持任务引用只有一个真源。"""

    service = require_mapping(services.get(service_code), label=f"services/{service_code}")
    if "task_profile_ref" not in service:
        return service
    pointer = require_nonempty_string(service["task_profile_ref"], label=f"{service_code}/task_profile_ref")
    profile = require_mapping(resolve_json_pointer(root, pointer, label=service_code), label=f"{service_code}/profile")
    if service_code == "kb-deletion-once":
        leaves = require_mapping(profile.get("target_profiles"), label="deletion/target_profiles")
        if set(leaves) != {"local", "postgres", "application"}:
            raise KnowledgeContractError("清理任务配置闭集无效")
        return {**profile, **require_mapping(leaves["postgres"], label="deletion/postgres")}
    return profile


def _registered_command_target(
    root: Mapping[str, Any],
    deployment: Mapping[str, Any],
    flow: str,
    *,
    service_code: str,
    permission_code: str,
    label: str,
) -> Mapping[str, Any]:
    """按完整流量登记核对方向、端口、权限以及两端公共网络挂接。"""

    source, separator, endpoint = flow.partition("->")
    parts = endpoint.split(":")
    if (
        not separator or source != service_code or len(parts) != 3
        or len(parts[1]) > 5 or not parts[1].isascii() or not parts[1].isdecimal()
        or not 1 <= int(parts[1]) <= 65535 or str(int(parts[1])) != parts[1]
        or parts[2] != permission_code
    ):
        raise KnowledgeContractError(f"{label} 连接的来源、端口或权限与命令职责不一致: {flow}")
    target_code = parts[0]
    networks = require_mapping(deployment.get("networks"), label="deployment/networks")
    registrations: list[tuple[str, Mapping[str, Any]]] = []
    for network_id, raw_network in networks.items():
        network = require_mapping(raw_network, label=f"networks/{network_id}")
        registered = require_sequence(network.get("allowed_flow_codes"), label=f"{network_id}/allowed_flow_codes")
        registrations.extend((network_id, network) for item in registered if item == flow)
    if len(registrations) != 1:
        raise KnowledgeContractError(f"{label} 连接必须在网络流量中精确且唯一登记: {flow}")
    network_id, network = registrations[0]
    if network.get("internal") is not True:
        raise KnowledgeContractError(f"{label} 控制连接只能使用内部网络: {network_id}")
    members = require_mapping(network.get("members"), label=f"{network_id}/members")
    services = require_mapping(deployment.get("services"), label="deployment/services")
    target = _command_service_profile(root, services, target_code)
    for endpoint_code in (source, target_code):
        address = require_nonempty_string(members.get(endpoint_code), label=f"{network_id}/members/{endpoint_code}")
        endpoint_profile = _command_service_profile(root, services, endpoint_code)
        addresses = require_unique_string_set(
            endpoint_profile.get("network_addresses"), label=f"{endpoint_code}/network_addresses",
        )
        declared_pairs: set[tuple[str, ipaddress.IPv4Address | ipaddress.IPv6Address]] = set()
        try:
            member_address = ipaddress.ip_address(address)
            # 当前命令没有任务选择上下文，其他任务的附加网络不证明本次连接可达。
            for raw_declaration in addresses:
                declaration = require_nonempty_string(raw_declaration, label=f"{endpoint_code}/network address")
                if declaration == "none":
                    continue
                declared_network, delimiter, declared_address = declaration.removesuffix(" only").partition(":")
                if not delimiter:
                    raise KnowledgeContractError(f"{label} 连接端点网络声明格式非法: {declaration}")
                declared_pairs.add((declared_network, ipaddress.ip_address(declared_address)))
        except ValueError as exc:
            raise KnowledgeContractError(f"{label} 连接端点网络地址非法: {endpoint_code}") from exc
        if (network_id, member_address) not in declared_pairs:
            raise KnowledgeContractError(f"{label} 连接端点未挂接实际登记网络: {endpoint_code}")
    components = require_mapping(root.get("components"), label="components")
    component_id = require_nonempty_string(target.get("component_id"), label=f"{target_code}/component_id")
    return require_mapping(components.get(component_id), label=f"components/{component_id}")


def validate_command_connection_identity(
    root: Mapping[str, Any],
    fixed_policies: Mapping[str, Any],
    profile: Mapping[str, Any],
    *,
    service_code: str,
    access_kind: Literal["postgres_control", "qdrant_management"],
    label: str,
) -> None:
    """按网络、组件和 Secret 真源校验命令权限，不从名称推断连接能力。

    参数:
        root（Mapping[str, Any]）表示包含组件与任务引用的候选锁。
        fixed_policies（Mapping[str, Any]）表示网络、服务与 Secret 的登记真源。
        profile（Mapping[str, Any]）表示当前服务或命令意图的连接及凭据声明。
        service_code（str）表示真实调用方服务登记标识。
        access_kind（Literal["postgres_control", "qdrant_management"]）表示数据库控制或检索管理职责。
        label（str）表示错误信息中的当前配置位置。
    """

    if access_kind == "postgres_control":
        target_role, protocol_base, permission, secret_kind = (
            "control_database", "postgres_scram_internal_tcp", "control", "postgres_login_role",
        )
    elif access_kind == "qdrant_management":
        target_role, protocol_base, permission, secret_kind = (
            "retrieval_engine", "qdrant_rest_http_profile_key", "management", "qdrant_server_management",
        )
    else:
        raise KnowledgeContractError(f"{label} 未声明可识别的命令连接职责")
    deployment = require_mapping(fixed_policies.get("deployment"), label="deployment")
    for flow in require_unique_string_set(profile.get("allowed_flow_codes"), label=f"{label}/allowed_flow_codes"):
        component = _registered_command_target(
            root, deployment, flow, service_code=service_code, permission_code=permission, label=label,
        )
        protocol_id = component.get("protocol_id")
        match = _VERSIONED_CODE.fullmatch(protocol_id) if isinstance(protocol_id, str) else None
        if component.get("champion_role_code") != target_role or match is None or match.group("base") != protocol_base:
            raise KnowledgeContractError(f"{label} 连接目标的组件职责或协议不一致: {flow}")

    registry = require_mapping(fixed_policies.get("secret_files"), label="secret_files")
    entries = require_mapping(registry.get("entries"), label="secret_files/entries")
    services = require_mapping(deployment.get("services"), label="deployment/services")
    service = _command_service_profile(root, services, service_code)
    for secret_id in require_unique_string_set(profile.get("file_secret_ids"), label=f"{label}/file_secret_ids"):
        entry = require_mapping(entries.get(secret_id), label=f"secret_files/entries/{secret_id}")
        binding = require_mapping(entry.get("binding"), label=f"{secret_id}/binding")
        consumers = require_unique_string_set(entry.get("consumers"), label=f"{secret_id}/consumers")
        if binding.get("kind") != secret_kind or service_code not in consumers:
            raise KnowledgeContractError(f"{label} Secret 的权限绑定或消费服务不一致: {secret_id}")
        if access_kind == "postgres_control":
            role_id = require_nonempty_string(binding.get("role_id"), label=f"{secret_id}/role_id")
            declared_roles = require_unique_string_set(
                service.get("database_role_ids"), label=f"{service_code}/database_role_ids",
            )
            database = require_mapping(fixed_policies.get("database_blueprint"), label="database_blueprint")
            roles = require_mapping(database.get("role_attributes"), label="database_blueprint/role_attributes")
            role = require_mapping(roles.get(role_id), label=f"role_attributes/{role_id}")
            if role_id not in declared_roles or role.get("LOGIN") is not True:
                raise KnowledgeContractError(f"{label} Secret 未绑定当前服务登记的登录角色: {secret_id}")
            initialization = require_mapping(registry.get("postgres_initialization"), label="postgres_initialization")
            migration = require_mapping(initialization.get("migration_entry"), label="postgres migration_entry")
            migration_service_code = require_nonempty_string(
                migration.get("service_code"), label="migration service_code",
            )
            migration_service = _command_service_profile(root, services, migration_service_code)
            migration_profiles = require_mapping(
                migration_service.get("mount_profiles"), label="migration mount_profiles",
            )
            migration_profile_id = require_nonempty_string(
                migration.get("mount_profile_id"), label="migration mount_profile_id",
            )
            migration_profile = require_mapping(migration_profiles.get(migration_profile_id), label="migration profile")
            migration_secrets = require_unique_string_set(
                migration_profile.get("file_secret_ids"), label="migration file_secret_ids",
            )
            if profile is not service and profile is not migration_profile and secret_id in migration_secrets:
                raise KnowledgeContractError(f"{label} 只有唯一登记迁移配置可取得迁移凭据: {secret_id}")


def _validate_kbctl_launcher_projection(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """校验 kbctl 只从已绑定启动器进入，并按读写意图选择最小凭据。"""

    deployment = require_mapping(fixed_policies.get("deployment"), label="fixed_policies/deployment")
    services = require_mapping(deployment.get("services"), label="deployment/services")
    kbctl = require_mapping(services.get("kbctl"), label="deployment/services/kbctl")
    if (
        kbctl.get("launcher_binding_id") != KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_BINDING_ID_V1
        or kbctl.get("direct_container_invocation_forbidden") is not True
    ):
        raise KnowledgeContractError("kbctl 必须只允许已绑定 root 启动器进入")
    profiles = require_mapping(kbctl.get("mount_profiles"), label="kbctl/mount_profiles")
    administrative = require_mapping(profiles.get("administrative_control"), label="kbctl/administrative_control")
    intents = require_mapping(administrative.get("intent_bindings"), label="administrative_control/intent_bindings")
    observation = require_mapping(intents.get("observation_only"), label="intent_bindings/observation_only")
    if (
        observation.get("command_code") != "operation-status"
        or observation.get("request_object_forbidden") is not True
        or observation.get("launcher_group") != KNOWLEDGE_OPERATOR_GROUP_NAME_V1
        or observation.get("external_security_credential_input_forbidden") is not True
        or observation.get("content_volume_mounts") != []
    ):
        raise KnowledgeContractError("operation status 必须只用观察组、PostgreSQL 流和查询所需凭据")
    validate_command_connection_identity(
        root, fixed_policies, observation,
        service_code="kbctl", access_kind="postgres_control", label="intent_bindings/observation_only",
    )
    state_change = require_mapping(intents.get("state_change"), label="intent_bindings/state_change")
    required_state_change = {
        "other_command_content_volume_mounts": [],
        "read_write_mounts": [],
        "launcher_group": KNOWLEDGE_OPERATOR_GROUP_NAME_V1,
        "caller_uid_injection_code": "sudo_invoking_posix_uid",
        "external_security_credential_input_forbidden": True,
        "canonical_request_mount_target": str(KNOWLEDGE_REQUEST_TARGET_PATH),
        "canonical_request_single_file_read_only": True,
        "client_source_path_mount_forbidden": True,
    }
    if any(
        not json_values_equal_exact_type(state_change.get(key), value)
        for key, value in required_state_change.items()
    ):
        raise KnowledgeContractError("状态变更必须使用管理组、启动器身份注入和单文件只读规范请求")
    for intent_id, intent in (("observation_only", observation), ("state_change", state_change)):
        for field in ("content_volume_mounts", "other_command_content_volume_mounts", "read_write_mounts"):
            if field in intent and not json_values_equal_exact_type(intent[field], []):
                raise KnowledgeContractError(f"{intent_id}/{field} 外部命令不得挂载正文或可写目录")


def validate_local_command_access(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """校验本机命令、身份注入和内部步骤的当前合同。

    参数:
        root（Mapping[str, Any]）表示候选锁根对象。
        fixed_policies（Mapping[str, Any]）表示候选锁中的固定策略对象。
    """

    policy = require_mapping(fixed_policies.get("local_command_access"), label="fixed_policies/local_command_access")
    if set(policy) != {
        "control_boundary_code",
        "external_state_change_commands",
        "failure_codes",
        "idempotency",
        "internal_scheduler_code",
        "launcher_binding_id",
        "operation_status_read_contract",
        "operator_model",
        "service_endpoints_binding",
        "state_change_request_contract",
    }:
        raise KnowledgeContractError("本机命令策略字段固定集合不一致")
    if policy.get("operator_model") != "single_local_operator_group":
        raise KnowledgeContractError("本机命令必须采用一个受控本机操作者组")
    if policy.get("control_boundary_code") != "root_owned_local_launcher":
        raise KnowledgeContractError("外部命令只能由 root-owned 本机启动器进入")
    if policy.get("internal_scheduler_code") != "consume_committed_operation_fact_only":
        raise KnowledgeContractError("内部调度只能消费已提交操作事实")
    _validate_request_and_status(policy)
    _validate_replay(policy)
    _validate_launcher_binding(root, policy)
    _validate_launcher_and_clock_contract(fixed_policies)
    _validate_kbctl_launcher_projection(root, fixed_policies)
