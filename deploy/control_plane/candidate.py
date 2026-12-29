"""候选环境的构建、验收、自检、终止、证据与精确清理事务。"""

from __future__ import annotations

import copy
import os
import stat
import time
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_TLS_BINDINGS,
    deployment_input_specs_by_role,
)
from agent_contracts.deployment.container import (
    deployment_image_specs_by_role,
)
from agent_contracts.deployment.instance import DEPLOYMENT_INSTANCE_LABEL
from agent_contracts.deployment.layout import (
    DeploymentLayout,
)
from agent_contracts.deployment.probes.self_check import (
    DEPLOYMENT_SELF_CHECK_TMPFS_BYTES,
    DeploymentSelfCheckContractError,
    deployment_self_check_receipt_document,
    parse_deployment_self_check_receipt_bytes,
    render_deployment_self_check_receipt,
)
from agent_contracts.deployment.release import (
    DEPLOYMENT_PROJECT_NAME_POLICY,
)
from agent_contracts.deployment.runtime_layout import (
    CONTAINER_APPLICATION_ROOT,
    RUNTIME_GID,
    RUNTIME_UID,
    STORAGE_GENERATION_CONTROL_PATH,
)
from agent_contracts.deployment.storage.backup import PostgresBackupCommand
from agent_contracts.deployment.storage.generation import (
    StorageGenerationCommand,
)
from agent_contracts.deployment.storage.schema import STORAGE_DATABASE_SPECS, StorageDatabaseSpec
from agent_contracts.foundation.enumeration import parse_str_enum
from deploy.application_postgres import (
    application_backup_policy,
    application_postgres_binding_path,
    load_application_postgres_binding,
)
from deploy.control_plane.attempts import (
    new_candidate_validation_attempt_document,
    require_candidate_validation_attempt,
    utc_now,
    validated_candidate_validation_attempt,
    validated_promotion_attempt,
)
from deploy.control_plane.build import (
    _authorized_runtime_module_args,
    _build_image,
    _compose_args,
    _ensure_project_builder,
    _initialize_candidate_storage,
    _load_prebuilt_image,
    _render_and_preflight,
    _verified_image_id,
    _verify_runtime_module_imports,
)
from deploy.control_plane.candidate_postgres import (
    postgres_cleanup_absent,
    prepare_postgres_cleanup,
    retire_postgres,
    validate_postgres_cleanup,
)
from deploy.control_plane.contracts import (
    _SAFE_REF_PATTERN,
    PACKAGE_PLAN_SCHEMA,
    RUN_SCHEMA,
    SUPPORTED_PLAN_SCHEMAS,
    CandidatePhaseLifetime,
    CommandExecutionPolicy,
    CommandRunner,
    CompletedCommand,
    DeploymentControlError,
    DeploymentPhaseSpec,
    DeploymentPlanContext,
    DeploymentResumeVerificationDomain,
    DeploymentRunStatus,
    Diagnostic,
    plan_package_input,
)
from deploy.control_plane.contracts import (
    CANDIDATE_ABORT_CONFIRMATION_PREFIX as CANDIDATE_ABORT_CONFIRMATION_PREFIX,
)
from deploy.control_plane.contracts import (
    CANDIDATE_CONFIRMATION_PREFIX as CANDIDATE_CONFIRMATION_PREFIX,
)
from deploy.control_plane.diagnostics import (
    control_error,
    diagnostic_locations,
)
from deploy.control_plane.local_io import (
    PLAN_ID_PATTERN,
    SHA256_HEX_PATTERN,
    SubprocessCommandRunner,
    atomic_write,
    confirmation_word,
    deployment_lock,
    docker_container_absent,
    ensure_control_layout,
    ensure_private_directory_chain,
    file_state_digest,
    load_json_file,
    output_identifiers,
    parse_env_file,
    path_entry_exists,
    read_entire_stable_file,
    render_env,
    require_confirmation_prefix,
    require_confirmation_text,
    safe_remove_tree,
    sha256_bytes,
    single_inspect_document,
    validated_remove_tree_target,
    verify_confirmation,
)
from deploy.control_plane.phase_execution import (
    append_failure_evidence,
    linear_phase_registry,
)
from deploy.control_plane.phase_journal import phase_progress, promotion_untouched
from deploy.control_plane.planning import (
    COMPOSE_NETWORK_LABEL,
    COMPOSE_PROJECT_LABEL,
    COMPOSE_SERVICE_LABEL,
    DOCKER_IMAGE_ID_PATTERN,
    build_plan,
    directory_tree_digest,
    host_capability_preflight,
    host_file_contract_preflight,
    install_exposure_from_profile,
    install_runtime_baseline_digest,
    load_profile,
    load_release_runtime_policy,
    load_topology,
    profile_contract,
    require_install_baseline_absent,
    require_plan_edge_public_identity,
    require_profile_protected_instances,
    resolve_environment,
)
from deploy.control_plane.runtime_evidence import (
    probe_tls_edge,
)
from deploy.control_plane.state_store import (
    active_release_path,
    active_storage_binding,
    copy_release_snapshot,
    load_deployment_index,
    load_registered_run,
    persist_run_document,
    registered_pointer_path,
    registered_release_root,
    require_index_registration,
    update_index,
    verify_registered_release,
    verify_release_snapshot,
)
from deploy.control_plane.storage import _prepare_candidate_storage, _storage_command
from deploy.host_file_security import (
    is_root_exclusive_entry as _is_root_exclusive_entry,
)
from deploy.host_file_security import (
    read_stable_bytes as _read_stable_bytes,
)
from deploy.json_contract import canonical_json_bytes
from deploy.temporary_container import TemporaryContainerOwner, pending_temporary_container_id
from host_filesystem.durability import fsync_directory as _fsync_directory
from scripts.operations.edge_security.runtime import host_mutation_lock

CANDIDATE_EVIDENCE_SCHEMA: Final[str] = "lyraflockDeploymentCandidateEvidence/v5"
_CANDIDATE_SELF_CHECK_TIMEOUT_SECONDS: Final[int] = 30
_CANDIDATE_ABORT_SCHEMA: Final[str] = "lyraflockDeploymentCandidateAbort/v1"
_CANDIDATE_DAEMON_SETTLE_OBSERVATIONS: Final[int] = 4
_CANDIDATE_DAEMON_SETTLE_MAX_ATTEMPTS: Final[int] = 20
_CANDIDATE_DAEMON_SETTLE_INTERVAL_SECONDS: Final[float] = 0.5
_CANDIDATE_PROBE_PLAN_LABEL: Final[str] = "lyraflock.deployment.candidate.plan_id"
_CANDIDATE_SELF_CHECK_SERVICE: Final[str] = "deployment-self-check"
_CANDIDATE_SELF_CHECK_PIDS_LIMIT: Final[int] = 128
_CANDIDATE_SELF_CHECK_MEMORY_BYTES: Final[int] = 256 * 1024 * 1024
_CANDIDATE_SELF_CHECK_NANO_CPUS: Final[int] = 1_000_000_000


def _candidate_override(context: DeploymentPlanContext) -> bytes:
    """从候选拓扑生成唯一 Compose 网络覆盖投影。

    参数:
        context（DeploymentPlanContext）表示已冻结子网和按角色派生的服务地址。

    返回:
        bytes: 只调整健康探针频率、服务地址和网络子网的 UTF-8 Compose YAML。
    """

    network = context.topology.compose_network_name
    backend = context.topology.backend.compose_service_name
    gateway = context.topology.gateway.compose_service_name
    knowledge_networks = ""
    if context.knowledge_query_binding is not None:
        from agent_contracts.deployment.knowledge_query import knowledge_query_network_addresses

        knowledge_networks = "".join(
            f"      {name}:\n        ipv4_address: {address}\n"
            for name, address in knowledge_query_network_addresses(
                context.knowledge_query_binding, candidate=True
            ).items()
        )
    content = (
        "services:\n"
        f"  {backend}:\n"
        "    healthcheck:\n"
        f"      interval: {context.topology.candidate_network.healthcheck_interval_seconds}s\n"
        f"    networks:\n      {network}:\n"
        f"        ipv4_address: {context.candidate_topology.backend_ipv4_address}\n"
        f"{knowledge_networks}"
        f"  {gateway}:\n"
        "    ports: !override\n"
        f"      - target: {context.topology.gateway.internal_http_port}\n"
        '        published: "0"\n'
        f'        host_ip: "{context.topology.candidate_network.edge_bind_address}"\n'
        "        protocol: tcp\n"
        f"    networks:\n      {network}:\n"
        f"        ipv4_address: {context.candidate_topology.gateway_ipv4_address}\n"
        "networks:\n"
        f"  {network}:\n"
        "    ipam:\n"
        "      config:\n"
        f"        - subnet: {context.candidate_topology.network_subnet}\n"
    )
    return content.encode("utf-8")


def _start_and_accept_candidate(
    context: DeploymentPlanContext,
    runner: CommandRunner,
    *,
    expected_backend_image_id: str,
) -> dict[str, Any]:
    """以 ``--no-build`` 只启动 backend 并采集候选验收证据。

    参数:
        context（DeploymentPlanContext）表示候选 Compose 项目和 backend 服务身份。
        runner（CommandRunner）表示执行 Compose 启动与运行证据查询的边界。
        expected_backend_image_id（str）表示构建阶段冻结且启动后必须保持的 backend image ID。

    返回:
        dict[str, Any]: backend 健康、空库 Schema 和 gateway 未启动的脱敏证据。
    """

    if context.knowledge_query_binding is not None:
        from deploy.control_plane.knowledge_query import (
            query_slot_owner_container_id,
            require_query_network_slot,
            verify_knowledge_query_binding,
        )

        verify_knowledge_query_binding(context.knowledge_query_binding, context.release_layout, runner)
        files = context.runtime_policy.policy.compose.files(
            context.release_root,
            override_file=context.candidate_layout.compose_override,
        )
        owner = query_slot_owner_container_id(
            context.knowledge_query_binding,
            runner,
            _candidate_project_service_container_ids(
                context, runner, service=context.topology.backend.compose_service_name
            ),
            expected_image_id=expected_backend_image_id,
            candidate=True,
            expected_ai_attachment=(
                f"{context.plan['candidate']['project_name']}_{context.topology.compose_network_name}",
                str(context.candidate_topology.backend_ipv4_address),
            ),
            expected_labels={
                **(
                    {DEPLOYMENT_INSTANCE_LABEL: str(context.instance_binding["instance_id"])}
                    if context.instance_binding is not None
                    else {}
                ),
                COMPOSE_PROJECT_LABEL: context.plan["candidate"]["project_name"],
                COMPOSE_SERVICE_LABEL: context.topology.backend.compose_service_name,
                "com.docker.compose.project.config_files": ",".join(str(path) for path in files),
            },
        )
        require_query_network_slot(context.knowledge_query_binding, runner, candidate=True, owner_container_id=owner)
    with host_mutation_lock():
        runner.run(
            _compose_args(
                context, "create", "--no-build", "--no-recreate", context.topology.backend.compose_service_name
            )
        )
    runner.run(
        _compose_args(
            context,
            "up",
            "-d",
            "--no-build",
            "--wait",
            context.topology.backend.compose_service_name,
        )
    )
    return _candidate_runtime_evidence(
        context,
        runner,
        expected_backend_image_id=expected_backend_image_id,
    )


def _candidate_runtime_evidence(
    context: DeploymentPlanContext,
    runner: CommandRunner,
    *,
    expected_backend_image_id: str,
) -> dict[str, Any]:
    """只读核对候选 backend 与 gateway 的精确登记对象。

    参数:
        context（DeploymentPlanContext）表示候选服务名、计划 Schema 和存储引用。
        runner（CommandRunner）表示查询 Compose、容器和存储状态的命令边界。
        expected_backend_image_id（str）表示构建阶段冻结的 backend image ID。

    返回:
        dict[str, Any]: 仅含身份摘要、健康状态、重启数、Schema 和 gateway 布尔状态的证据。

    异常:
        DeploymentControlError: 服务集合、容器健康、空库来源或应用 PG 数据库 Schema 不一致时抛出。
    """

    backend_id = _candidate_backend_container_id(context, runner)
    inspected = runner.run(("docker", "container", "inspect", backend_id)).stdout
    try:
        document = single_inspect_document(inspected)
        if document.get("Id") != backend_id:
            raise ValueError("候选容器查询与 inspect 身份不一致")
        image_id = document["Image"]
        state = document["State"]
        if not isinstance(image_id, str) or not image_id or not isinstance(state, dict):
            raise ValueError("候选容器镜像或状态身份非法")
        running = state["Running"]
        health_document = state["Health"]
        if not isinstance(running, bool) or not isinstance(health_document, dict):
            raise ValueError("候选容器状态结构非法")
        health = health_document["Status"]
        restart_count = document["RestartCount"]
        started_at = state["StartedAt"]
        if (
            not isinstance(health, str)
            or type(restart_count) is not int
            or restart_count < 0
            or not isinstance(started_at, str)
            or not started_at
        ):
            raise ValueError("候选容器运行证据字段非法")
    except (KeyError, TypeError, ValueError) as exc:
        raise control_error(
            "CANDIDATE_RUNTIME_EVIDENCE_INVALID",
            "candidate backend",
            "候选容器身份、镜像或运行证据结构不完整",
            "停止候选并检查 Docker Engine 与冻结镜像",
        ) from exc
    if image_id != expected_backend_image_id:
        raise control_error(
            "CANDIDATE_IMAGE_IDENTITY_DRIFT",
            "candidate backend",
            "候选 backend 实际镜像与构建阶段冻结 image ID 不一致",
            "停止候选并仅重建该 plan 的 backend 镜像",
        )
    if running is not True or health != "healthy" or restart_count != 0:
        raise control_error(
            "CANDIDATE_BACKEND_UNHEALTHY",
            "candidate backend",
            "候选 backend 未稳定达到 healthy 或运行期间发生重启",
            "保留脱敏阶段错误并清理候选运行对象",
        )
    if context.knowledge_query_binding is not None:
        from deploy.control_plane.knowledge_query import verify_query_container_networks

        verify_query_container_networks(
            context.knowledge_query_binding,
            document,
            runner,
            candidate=True,
            running=True,
            expected_ai_attachment=(
                f"{context.plan['candidate']['project_name']}_{context.topology.compose_network_name}",
                str(context.candidate_topology.backend_ipv4_address),
            ),
        )
    storage = _storage_command(context, runner, StorageGenerationCommand.STATUS)
    active = storage.get("active")
    target_schemas = context.plan.get("schemas")
    if (
        storage.get("phase") != "active"
        or not isinstance(active, dict)
        or not isinstance(target_schemas, dict)
        or active.get("source") != "empty"
        or active.get("generation_ref") != context.plan["candidate"]["generation_ref"]
        or active.get("instance_ref") != context.plan["candidate"]["instance_ref"]
    ):
        raise control_error(
            "CANDIDATE_STORAGE_EVIDENCE_INVALID",
            "candidate storage",
            "候选 backend 对应应用 PG 数据库来源、引用或 active 阶段不一致",
            "停止候选并检查应用 PG 数据库状态",
        )
    schema_versions: dict[str, int] = {}
    specs: dict[str, StorageDatabaseSpec] = {spec.role: spec for spec in STORAGE_DATABASE_SPECS}
    for role, expected_version in target_schemas.items():
        schemas = active.get("schemas")
        spec = specs.get(role) if isinstance(role, str) else None
        database = schemas.get(spec.schema_namespace) if isinstance(schemas, dict) and spec is not None else None
        if (
            not isinstance(role, str)
            or type(expected_version) is not int
            or not isinstance(database, dict)
            or database.get("schema_version") != expected_version
        ):
            raise control_error(
                "CANDIDATE_STORAGE_SCHEMA_INVALID",
                "candidate storage",
                "候选应用 PG 数据库 Schema 证据与发布身份不一致",
                "停止候选并检查 release identity 与存储初始化",
            )
        schema_versions[role] = expected_version
    return {
        "container_id_digest": sha256_bytes(backend_id.encode("utf-8")),
        "health": health,
        "restart_count": restart_count,
        "started_at_digest": sha256_bytes(started_at.encode("utf-8")),
        "storage_revision": storage.get("revision"),
        "storage_source": "empty",
        "schema_versions": schema_versions,
        "gateway_started": False,
    }


def _candidate_service_container_ids(
    context: DeploymentPlanContext,
    runner: CommandRunner,
) -> tuple[str, str | None]:
    """返回唯一 backend 完整 ID 与可选唯一 gateway 完整 ID。"""

    backend_identifiers = output_identifiers(
        runner.run(
            _compose_args(
                context,
                "ps",
                "-q",
                context.topology.backend.compose_service_name,
            )
        ).stdout
    )
    gateway_identifiers = output_identifiers(
        runner.run(
            _compose_args(
                context,
                "ps",
                "-q",
                context.topology.gateway.compose_service_name,
            )
        ).stdout
    )
    if len(backend_identifiers) != 1 or len(gateway_identifiers) > 1:
        raise control_error(
            "CANDIDATE_SERVICE_SET_INVALID",
            "candidate compose",
            "候选 backend 未唯一运行或 gateway 身份不唯一",
            "停止候选项目并检查阶段注册表",
        )
    return backend_identifiers[0], (gateway_identifiers[0] if gateway_identifiers else None)


def _candidate_backend_container_id(
    context: DeploymentPlanContext,
    runner: CommandRunner,
    *,
    require_gateway_absent: bool = True,
) -> str:
    """返回候选唯一 backend 完整 ID，并按阶段约束 gateway 存在性。"""

    backend_id, gateway_id = _candidate_service_container_ids(context, runner)
    if require_gateway_absent and gateway_id is not None:
        raise control_error(
            "CANDIDATE_SERVICE_SET_INVALID",
            "candidate compose",
            "候选准备阶段意外存在 gateway",
            "停止候选项目并检查阶段注册表",
        )
    return backend_id


@dataclass(frozen=True, slots=True)
class _CandidateGatewayRuntime:
    """保存一次候选 TLS 边界验收严格核对的 gateway 完整 ID 与动态端口。"""

    container_id: str
    published_port: int


def _candidate_project_service_container_ids(
    context: DeploymentPlanContext,
    runner: CommandRunner,
    *,
    service: str,
) -> tuple[str, ...]:
    """按精确 Compose 项目与服务标签查询完整容器 ID。"""

    return output_identifiers(
        runner.run(
            (
                "docker",
                "container",
                "ls",
                "--all",
                "--no-trunc",
                "--filter",
                f"label={COMPOSE_PROJECT_LABEL}={context.plan['candidate']['project_name']}",
                "--filter",
                f"label={COMPOSE_SERVICE_LABEL}={service}",
                "--format",
                "{{.ID}}",
            )
        ).stdout
    )


def _candidate_gateway_runtime_from_container(
    context: DeploymentPlanContext,
    runner: CommandRunner,
    *,
    container_id: str,
    expected_gateway_image_id: str,
    require_running: bool,
) -> _CandidateGatewayRuntime:
    """闭合 gateway 完整身份并恢复其唯一 loopback 动态发布端口。"""

    try:
        document = single_inspect_document(runner.run(("docker", "container", "inspect", container_id)).stdout)
        config = document.get("Config")
        labels = config.get("Labels") if isinstance(config, Mapping) else None
        state = document.get("State")
        network_settings = document.get("NetworkSettings")
        ports = network_settings.get("Ports") if isinstance(network_settings, Mapping) else None
        bindings = ports.get(context.topology.gateway.docker_port_key) if isinstance(ports, Mapping) else None
        binding = bindings[0] if isinstance(bindings, list) and len(bindings) == 1 else None
        host_ip = binding.get("HostIp") if isinstance(binding, Mapping) else None
        host_port = binding.get("HostPort") if isinstance(binding, Mapping) else None
        published_port = int(host_port) if isinstance(host_port, str) and host_port.isdecimal() else 0
        if (
            document.get("Id") != container_id
            or document.get("Image") != expected_gateway_image_id
            or not isinstance(labels, Mapping)
            or labels.get(COMPOSE_PROJECT_LABEL) != context.plan["candidate"]["project_name"]
            or (
                context.instance_binding is not None
                and labels.get(DEPLOYMENT_INSTANCE_LABEL) != context.instance_binding["instance_id"]
            )
            or labels.get(COMPOSE_SERVICE_LABEL) != context.topology.gateway.compose_service_name
            or not isinstance(state, Mapping)
            or (require_running and state.get("Running") is not True)
            or document.get("RestartCount") != 0
            or host_ip != str(context.topology.candidate_network.edge_bind_address)
            or not 1 <= published_port <= 65535
        ):
            raise ValueError
        networks = network_settings.get("Networks") if isinstance(network_settings, Mapping) else None
        if not isinstance(networks, Mapping) or len(networks) != 1:
            raise ValueError
        network_name, attachment = next(iter(networks.items()))
        if (
            not isinstance(network_name, str)
            or not isinstance(attachment, Mapping)
            or attachment.get("IPAddress") != str(context.candidate_topology.gateway_ipv4_address)
        ):
            raise ValueError
        if network_name != f"{context.plan['candidate']['project_name']}_{context.topology.compose_network_name}":
            raise ValueError
        allocation = context.topology.candidate_network.resolve(context.candidate_topology.network_subnet)
        if context.candidate_environment[context.runtime_policy.policy.acl.source_cidr_environment] != str(
            allocation.bridge_gateway_source_network
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise control_error(
            "CANDIDATE_GATEWAY_EVIDENCE_INVALID",
            "candidate TLS gateway",
            "候选 gateway 的完整身份、动态端口、网络或 bridge 来源不闭合",
            "保持当前服务状态并按该 plan 精确清理候选对象",
        ) from exc
    return _CandidateGatewayRuntime(container_id, published_port)


def _remove_candidate_gateway_by_id(
    context: DeploymentPlanContext,
    runner: CommandRunner,
    *,
    container_id: str,
    expected_gateway_image_id: str,
) -> None:
    """只在完整 ID、项目、服务与冻结镜像闭合后强制移除 gateway。"""

    inspected = runner.run(("docker", "container", "inspect", container_id), check=False)
    if inspected.returncode != 0:
        if docker_container_absent(runner, container_id):
            return
        raise control_error(
            "CANDIDATE_GATEWAY_CLEANUP_FAILED",
            "candidate TLS gateway",
            "无法证明登记候选 gateway 已删除",
            "恢复 Docker 查询后按原 plan 复核清理",
        )
    try:
        document = single_inspect_document(inspected.stdout)
        config = document.get("Config")
        labels = config.get("Labels") if isinstance(config, Mapping) else None
        if (
            document.get("Id") != container_id
            or document.get("Image") != expected_gateway_image_id
            or not isinstance(labels, Mapping)
            or labels.get(COMPOSE_PROJECT_LABEL) != context.plan["candidate"]["project_name"]
            or (
                context.instance_binding is not None
                and labels.get(DEPLOYMENT_INSTANCE_LABEL) != context.instance_binding["instance_id"]
            )
            or labels.get(COMPOSE_SERVICE_LABEL) != context.topology.gateway.compose_service_name
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise control_error(
            "CANDIDATE_GATEWAY_CLEANUP_FAILED",
            "candidate TLS gateway",
            "候选 gateway 的完整 ID、镜像或标签不再属于登记 plan",
            "不要模糊删除；按原 plan 人工核对精确对象",
        ) from exc
    removed = runner.run(("docker", "container", "rm", "--force", container_id), check=False)
    if removed.returncode != 0:
        remaining = runner.run(("docker", "container", "inspect", container_id), check=False)
        if remaining.returncode == 0 or not docker_container_absent(runner, container_id):
            raise control_error(
                "CANDIDATE_GATEWAY_CLEANUP_FAILED",
                "candidate TLS gateway",
                "候选 gateway 未能完成精确清理或无法证明已删除",
                "恢复 Docker 查询后按完整 ID 重试清理",
            )


def _cleanup_candidate_gateway_after_uncertain_start(
    context: DeploymentPlanContext,
    runner: CommandRunner,
    *,
    expected_gateway_image_id: str,
) -> None:
    """在 daemon side effect 结果不确定时稳定观察并清理精确 gateway 身份。"""

    consecutive_absent = 0
    for attempt in range(_CANDIDATE_DAEMON_SETTLE_MAX_ATTEMPTS):
        identifiers = _candidate_project_service_container_ids(
            context,
            runner,
            service=context.topology.gateway.compose_service_name,
        )
        if len(identifiers) > 1:
            raise control_error(
                "CANDIDATE_GATEWAY_CLEANUP_FAILED",
                "candidate TLS gateway",
                "不确定启动结果出现多个登记 gateway 身份",
                "停止自动删除并人工核对精确项目对象",
            )
        if identifiers:
            consecutive_absent = 0
            _remove_candidate_gateway_by_id(
                context,
                runner,
                container_id=identifiers[0],
                expected_gateway_image_id=expected_gateway_image_id,
            )
        else:
            consecutive_absent += 1
            if consecutive_absent >= _CANDIDATE_DAEMON_SETTLE_OBSERVATIONS:
                return
        if attempt + 1 < _CANDIDATE_DAEMON_SETTLE_MAX_ATTEMPTS:
            time.sleep(_CANDIDATE_DAEMON_SETTLE_INTERVAL_SECONDS)
    raise control_error(
        "CANDIDATE_GATEWAY_CLEANUP_FAILED",
        "candidate TLS gateway",
        "不确定启动结果未在有界稳定观察期内收敛",
        "保持当前服务状态并从同一 plan 恢复精确清理",
    )


def _start_candidate_gateway(
    context: DeploymentPlanContext,
    runner: CommandRunner,
    *,
    expected_gateway_image_id: str,
) -> _CandidateGatewayRuntime:
    """启动复用生产 TLS 材料的候选 gateway，并核对唯一 loopback 动态端口。"""

    _candidate_backend_container_id(context, runner)
    host_file_contract_preflight(
        context.candidate_environment,
        secret_bindings=(),
        tls_bindings=DEPLOYMENT_TLS_BINDINGS,
    )
    identity = require_plan_edge_public_identity(
        profile=context.profile,
        plan=context.plan,
        require_host_contract=True,
    )
    if identity.public_ipv4s != context.edge_public_identity_ipv4s:
        raise control_error(
            "EDGE_PUBLIC_IDENTITY_DRIFT",
            "candidate TLS gateway",
            "候选公共身份与冻结 plan 不一致",
            "保持当前服务状态并从当前生产 TLS 材料重新生成 plan",
        )
    side_effect_started = False
    try:
        side_effect_started = True
        with host_mutation_lock():
            runner.run(
                _compose_args(
                    context,
                    "create",
                    "--no-build",
                    "--no-recreate",
                    context.topology.gateway.compose_service_name,
                )
            )
        runner.run(
            _compose_args(
                context,
                "up",
                "-d",
                "--no-build",
                "--no-deps",
                context.topology.gateway.compose_service_name,
            )
        )
        _backend_id, gateway_id = _candidate_service_container_ids(context, runner)
        if gateway_id is None:
            raise control_error(
                "CANDIDATE_GATEWAY_UNAVAILABLE",
                "candidate TLS gateway",
                "候选 gateway 启动后没有唯一登记容器",
                "保持当前服务状态并清理该 plan 的候选对象",
            )
        return _candidate_gateway_runtime_from_container(
            context,
            runner,
            container_id=gateway_id,
            expected_gateway_image_id=expected_gateway_image_id,
            require_running=True,
        )
    except BaseException:
        if side_effect_started:
            _cleanup_candidate_gateway_after_uncertain_start(
                context,
                runner,
                expected_gateway_image_id=expected_gateway_image_id,
            )
        raise


def _remove_candidate_gateway(
    context: DeploymentPlanContext,
    runner: CommandRunner,
    *,
    runtime: _CandidateGatewayRuntime,
    expected_gateway_image_id: str,
) -> dict[str, bool]:
    """按完整 ID 与标签移除候选 gateway，并证明临时发布端口不再由该项目占用。"""

    _remove_candidate_gateway_by_id(
        context,
        runner,
        container_id=runtime.container_id,
        expected_gateway_image_id=expected_gateway_image_id,
    )
    _candidate_backend_container_id(context, runner)
    project_filter = f"label={COMPOSE_PROJECT_LABEL}={context.plan['candidate']['project_name']}"
    port_owners = runner.run(
        (
            "docker",
            "container",
            "ls",
            "--all",
            "--filter",
            project_filter,
            "--filter",
            f"publish={runtime.published_port}",
            "--format",
            "{{.ID}}",
        )
    ).stdout
    if port_owners.strip():
        raise control_error(
            "CANDIDATE_GATEWAY_CLEANUP_FAILED",
            "candidate TLS published port",
            "候选项目仍有容器占用本次临时发布端口",
            "按完整容器身份清理该 plan 的 gateway 后重试",
        )
    return {
        "gateway_container_absent": True,
        "published_port_binding_released": True,
    }


def _candidate_self_check_container_identity(
    context: DeploymentPlanContext,
) -> tuple[str, Path]:
    """派生单次候选部署自检的稳定容器名与 root 控制 cidfile。"""

    plan_id = context.plan.get("plan_id")
    if not isinstance(plan_id, str) or PLAN_ID_PATTERN.fullmatch(plan_id) is None:
        raise control_error(
            "CANDIDATE_PROBE_IDENTITY_INVALID",
            "candidate deployment self-check",
            "候选部署自检无法从登记 plan 派生稳定身份",
            "保持当前服务状态并核对原始 plan",
        )
    return f"lyraflock-candidate-self-check-{plan_id}", context.candidate_root / ".deployment-self-check.cid"


def _candidate_self_check_container_cleanup(
    context: DeploymentPlanContext,
    runner: CommandRunner,
    *,
    probe_name: str,
    cidfile: Path,
    backend_image_id: str,
) -> None:
    """稳定观察 daemon 结果，按 cidfile 和完整自检身份强制清理。"""

    subject = "candidate deployment self-check"
    consecutive_absent = 0
    for attempt in range(_CANDIDATE_DAEMON_SETTLE_MAX_ATTEMPTS):
        container_id: str | None = None
        if path_entry_exists(cidfile):
            try:
                metadata = cidfile.lstat()
                if (
                    not stat.S_ISREG(metadata.st_mode)
                    or stat.S_ISLNK(metadata.st_mode)
                    or metadata.st_nlink != 1
                    or not _is_root_exclusive_entry(metadata)
                ):
                    raise OSError
                container_id = _read_stable_bytes(cidfile, maximum_bytes=128).decode("ascii").strip()
                if SHA256_HEX_PATTERN.fullmatch(container_id) is None:
                    raise OSError
            except (OSError, UnicodeError) as exc:
                raise control_error(
                    "CANDIDATE_PROBE_CLEANUP_FAILED",
                    subject,
                    "候选探针 cidfile 身份不可验证",
                    "保持当前服务状态并按该 plan 的精确探针对象完成清理",
                ) from exc
        reference = container_id or probe_name
        inspected = runner.run(("docker", "container", "inspect", reference), check=False)
        if inspected.returncode == 0:
            consecutive_absent = 0
            try:
                document = single_inspect_document(inspected.stdout)
                config = document.get("Config")
                host_config = document.get("HostConfig")
                labels = config.get("Labels") if isinstance(config, Mapping) else None
                actual_id = document.get("Id")
                if (
                    not isinstance(actual_id, str)
                    or SHA256_HEX_PATTERN.fullmatch(actual_id) is None
                    or (container_id is not None and actual_id != container_id)
                    or document.get("Name") != f"/{probe_name}"
                    or document.get("Image") != backend_image_id
                    or not isinstance(labels, Mapping)
                    or labels.get(COMPOSE_PROJECT_LABEL) != context.plan["candidate"]["project_name"]
                    or (
                        context.instance_binding is not None
                        and labels.get(DEPLOYMENT_INSTANCE_LABEL) != context.instance_binding["instance_id"]
                    )
                    or labels.get(COMPOSE_SERVICE_LABEL) != _CANDIDATE_SELF_CHECK_SERVICE
                    or labels.get(_CANDIDATE_PROBE_PLAN_LABEL) != context.plan["plan_id"]
                    or not isinstance(host_config, Mapping)
                    or host_config.get("NetworkMode")
                    != f"{context.plan['candidate']['project_name']}_{context.topology.compose_network_name}"
                    or host_config.get("Init") is not True
                    or host_config.get("PidsLimit") != _CANDIDATE_SELF_CHECK_PIDS_LIMIT
                    or host_config.get("Memory") != _CANDIDATE_SELF_CHECK_MEMORY_BYTES
                    or host_config.get("NanoCpus") != _CANDIDATE_SELF_CHECK_NANO_CPUS
                ):
                    raise ValueError
            except (KeyError, TypeError, ValueError) as exc:
                raise control_error(
                    "CANDIDATE_PROBE_CLEANUP_FAILED",
                    subject,
                    "候选探针容器的完整 ID、镜像、标签、网络或资源身份发生漂移",
                    "不要按名称模糊删除；人工核对精确 Docker 对象",
                ) from exc
            removed = runner.run(("docker", "container", "rm", "--force", actual_id), check=False)
            if removed.returncode != 0:
                remaining = runner.run(("docker", "container", "inspect", actual_id), check=False)
                if remaining.returncode == 0 or not docker_container_absent(runner, actual_id):
                    raise control_error(
                        "CANDIDATE_PROBE_CLEANUP_FAILED",
                        subject,
                        "登记候选探针容器未能完成强制清理",
                        "保持当前服务状态并按完整容器 ID 恢复清理",
                    )
        else:
            if not docker_container_absent(runner, reference, by_name=container_id is None):
                raise control_error(
                    "CANDIDATE_PROBE_CLEANUP_FAILED",
                    subject,
                    "无法证明登记候选探针已删除",
                    "恢复 Docker 查询能力后按原 plan 复核清理",
                )
            consecutive_absent += 1
            if consecutive_absent >= _CANDIDATE_DAEMON_SETTLE_OBSERVATIONS:
                break
        if attempt + 1 < _CANDIDATE_DAEMON_SETTLE_MAX_ATTEMPTS:
            time.sleep(_CANDIDATE_DAEMON_SETTLE_INTERVAL_SECONDS)
    else:
        raise control_error(
            "CANDIDATE_PROBE_CLEANUP_FAILED",
            subject,
            "候选探针未在有界稳定观察期内形成缺失证明",
            "保持当前服务状态并从同一 plan 恢复精确清理",
        )
    if path_entry_exists(cidfile):
        try:
            cidfile.unlink()
        except OSError as exc:
            raise control_error(
                "CANDIDATE_PROBE_CLEANUP_FAILED",
                subject,
                "候选探针容器已处理但受控 cidfile 无法移除",
                "修复候选控制目录后从原 journal 恢复",
            ) from exc


def _run_managed_candidate_self_check_container(
    context: DeploymentPlanContext,
    runner: CommandRunner,
    *,
    command: tuple[str, ...],
    probe_name: str,
    cidfile: Path,
    backend_image_id: str,
) -> CompletedCommand:
    """执行部署自检，并在成功、失败、超时或中断后都证明容器消失。"""

    try:
        return runner.run(
            command,
            execution_policy=CommandExecutionPolicy(
                hard_timeout_seconds=_CANDIDATE_SELF_CHECK_TIMEOUT_SECONDS,
                inactivity_timeout_seconds=_CANDIDATE_SELF_CHECK_TIMEOUT_SECONDS,
            ),
        )
    finally:
        try:
            with runner.preserve_failure_evidence() if isinstance(runner, SubprocessCommandRunner) else nullcontext():
                _candidate_self_check_container_cleanup(
                    context,
                    runner,
                    probe_name=probe_name,
                    cidfile=cidfile,
                    backend_image_id=backend_image_id,
                )
        except BaseException as cleanup_error:
            raise control_error(
                "CANDIDATE_CLEANUP_FAILED",
                "candidate deployment self-check",
                "候选部署自检退出后未能证明精确容器已清理",
                "保持当前服务状态并按 cidfile 与完整对象身份恢复清理",
                human_locations=diagnostic_locations(cleanup_error),
            ) from cleanup_error


def _run_candidate_tls_boundary_probe(
    context: DeploymentPlanContext,
    runner: CommandRunner,
    *,
    expected_gateway_image_id: str,
    operations_image_id: str,
    temporary_owner: TemporaryContainerOwner | None = None,
) -> dict[str, object]:
    """经候选 gateway 网络命名空间验证 TLS、路由与 401，并立即关闭入口。"""

    candidate_source_network = context.topology.candidate_network.resolve(
        context.candidate_topology.network_subnet,
    ).bridge_gateway_source_network
    runtime = _start_candidate_gateway(
        context,
        runner,
        expected_gateway_image_id=expected_gateway_image_id,
    )
    probe_error: BaseException | None = None
    cleanup_error: BaseException | None = None
    evidence: dict[str, str] | None = None
    try:
        evidence = probe_tls_edge(
            material_release_root=context.release_root,
            operations_image_release_root=context.release_root,
            policy=context.runtime_policy,
            environment=context.candidate_environment,
            tls_identity_ipv4s=context.edge_public_identity_ipv4s,
            operations_image=operations_image_id,
            gateway_container_id=runtime.container_id,
            runner=runner,
            isolated_source_ipv4=str(candidate_source_network.network_address),
            temporary_owner=temporary_owner,
        )
    except BaseException as exc:
        probe_error = exc
    try:
        with runner.preserve_failure_evidence() if isinstance(runner, SubprocessCommandRunner) else nullcontext():
            cleanup = _remove_candidate_gateway(
                context,
                runner,
                runtime=runtime,
                expected_gateway_image_id=expected_gateway_image_id,
            )
    except BaseException as exc:
        cleanup_error = exc
    if cleanup_error is not None:
        raise cleanup_error
    if probe_error is not None:
        raise probe_error
    if evidence is None:
        raise AssertionError("候选 TLS 探针没有证据或异常")
    return {
        **evidence,
        "forwarded_source_injected": False,
        "gateway_image_id_digest": sha256_bytes(expected_gateway_image_id.encode("utf-8")),
        **cleanup,
    }


def _candidate_self_check_projection(
    run: Mapping[str, Any],
    plan: Mapping[str, Any],
) -> dict[str, object]:
    """验证当前候选的镜像内自检证据并生成 readiness 最小投影。"""

    verification = run.get("deployment_self_check")
    image_ids = run.get("image_ids")
    inputs = plan.get("inputs")
    if (
        not isinstance(verification, Mapping)
        or verification.get("schema") != "lyraflockDeploymentSelfCheckBinding/v1"
        or verification.get("status") != "passed"
        or not isinstance(verification.get("receipt"), Mapping)
        or not isinstance(verification.get("receipt_sha256"), str)
        or SHA256_HEX_PATTERN.fullmatch(str(verification.get("receipt_sha256"))) is None
        or not isinstance(verification.get("backend_image_id"), str)
        or DOCKER_IMAGE_ID_PATTERN.fullmatch(str(verification.get("backend_image_id"))) is None
        or not isinstance(verification.get("candidate_environment_sha256"), str)
        or SHA256_HEX_PATTERN.fullmatch(str(verification.get("candidate_environment_sha256"))) is None
        or not isinstance(image_ids, Mapping)
        or verification.get("backend_image_id") != image_ids.get("backend")
        or not isinstance(inputs, Mapping)
        or verification.get("candidate_environment_sha256") != inputs.get("candidate_resolved_env_digest")
    ):
        raise control_error(
            "CANDIDATE_SELF_CHECK_REQUIRED",
            "candidate self-check",
            "candidate 缺少与镜像和冻结配置绑定的业务自检证据",
            "核对原候选业务自检收据、内容摘要及冻结镜像和配置身份",
        )
    try:
        receipt_bytes = canonical_json_bytes(verification["receipt"]) + b"\n"
        receipt = parse_deployment_self_check_receipt_bytes(receipt_bytes)
    except (DeploymentSelfCheckContractError, TypeError, ValueError) as exc:
        raise control_error(
            "CANDIDATE_SELF_CHECK_REQUIRED",
            "candidate self-check",
            "candidate 自检收据结构无法重新验证",
            "核对原候选业务自检收据、内容摘要及冻结镜像和配置身份",
        ) from exc
    if verification.get("receipt_sha256") != sha256_bytes(receipt_bytes):
        raise control_error(
            "CANDIDATE_SELF_CHECK_REQUIRED",
            "candidate self-check",
            "candidate 自检收据摘要与持久内容不一致",
            "核对原候选业务自检收据、内容摘要及冻结镜像和配置身份",
        )
    return {
        "mode": "in_image_deterministic",
        "external_dependencies_contacted": False,
        "receipt_sha256": verification["receipt_sha256"],
        "tool_catalog_version": receipt.tool_catalog_version,
        "tool_catalog_hash": receipt.tool_catalog_hash,
        "supported_tool_count": receipt.supported_tool_count,
        "supported_sha256": receipt.supported_sha256,
        "active_tool_count": receipt.active_tool_count,
        "active_sha256": receipt.active_sha256,
    }


def _run_candidate_self_check(
    context: DeploymentPlanContext,
    runner: CommandRunner,
    *,
    backend_image_id: str,
) -> dict[str, object]:
    """以候选网络、非 root、只读容器访问独立 PG，运行后端镜像内确定性业务自检。"""

    plan_id = context.plan.get("plan_id")
    if not isinstance(plan_id, str) or PLAN_ID_PATTERN.fullmatch(plan_id) is None:
        raise control_error(
            "CANDIDATE_SELF_CHECK_INPUT_INVALID",
            "plan identity",
            "候选自检缺少规范 plan 身份",
            "使用未修改的登记 plan 重试",
        )
    if DOCKER_IMAGE_ID_PATTERN.fullmatch(backend_image_id) is None:
        raise control_error(
            "CANDIDATE_SELF_CHECK_INPUT_INVALID",
            "backend image",
            "候选自检缺少完整内容寻址 backend 镜像身份",
            "从同一 plan 重新构建并复核 backend 镜像",
        )
    module_arguments = _authorized_runtime_module_args(
        context.release_root,
        "backend",
        "scripts.operations.runtime.deployment_self_check",
    )
    postgres = load_application_postgres_binding(application_postgres_binding_path(context.candidate_instance_root))
    if (
        postgres.instance_id != context.plan["candidate"]["instance_ref"]
        or postgres.storage_generation != context.plan["candidate"]["generation_ref"]
    ):
        raise control_error(
            "CANDIDATE_SELF_CHECK_INPUT_INVALID",
            "PostgreSQL candidate",
            "自检数据库不属于当前冻结候选",
            "补齐该候选独立资源登记",
        )
    probe_name, cidfile = _candidate_self_check_container_identity(context)
    if path_entry_exists(cidfile):
        raise control_error(
            "CANDIDATE_PROBE_RESIDUAL_PRESENT",
            "candidate deployment self-check",
            "本 plan 的部署自检 cidfile 已存在",
            "先按 cidfile 与完整容器身份恢复清理",
        )
    existing = runner.run(("docker", "container", "inspect", probe_name), check=False)
    if existing.returncode == 0 or not docker_container_absent(runner, probe_name, by_name=True):
        raise control_error(
            "CANDIDATE_PROBE_RESIDUAL_PRESENT",
            "candidate deployment self-check",
            "无法证明本 plan 的精确部署自检容器名未被占用",
            "恢复 Docker 查询能力并按完整对象身份核对残留",
        )
    command = (
        "docker",
        "run",
        "--rm",
        "--name",
        probe_name,
        "--cidfile",
        str(cidfile),
        "--label",
        f"{COMPOSE_PROJECT_LABEL}={context.plan['candidate']['project_name']}",
        "--label",
        f"{COMPOSE_SERVICE_LABEL}={_CANDIDATE_SELF_CHECK_SERVICE}",
        "--label",
        f"{_CANDIDATE_PROBE_PLAN_LABEL}={plan_id}",
        *(
            ("--label", f"{DEPLOYMENT_INSTANCE_LABEL}={context.instance_binding['instance_id']}")
            if context.instance_binding is not None
            else ()
        ),
        "--network",
        f"{context.plan['candidate']['project_name']}_{context.topology.compose_network_name}",
        "--mount",
        f"type=bind,src={postgres.profiles['app_core']},dst=/run/secrets/self_check_postgres,readonly",
        "--user",
        f"{RUNTIME_UID}:{RUNTIME_GID}",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges:true",
        "--init",
        "--pids-limit",
        str(_CANDIDATE_SELF_CHECK_PIDS_LIMIT),
        "--memory",
        "256m",
        "--cpus",
        "1",
        "--tmpfs",
        f"/tmp:rw,noexec,nosuid,nodev,size={DEPLOYMENT_SELF_CHECK_TMPFS_BYTES},"
        f"uid={RUNTIME_UID},gid={RUNTIME_GID},mode=0700",
        "--entrypoint",
        "python",
        backend_image_id,
        *module_arguments,
        "--application-root",
        CONTAINER_APPLICATION_ROOT.as_posix(),
        "--postgres-secret-file",
        "/run/secrets/self_check_postgres",
        "--postgres-instance-id",
        postgres.instance_id,
        "--postgres-database-id",
        postgres.database_id,
        "--storage-generation",
        postgres.storage_generation,
    )
    result = _run_managed_candidate_self_check_container(
        context,
        runner,
        command=command,
        probe_name=probe_name,
        cidfile=cidfile,
        backend_image_id=backend_image_id,
    )
    try:
        receipt = parse_deployment_self_check_receipt_bytes(result.stdout.encode("utf-8"))
        receipt_bytes = render_deployment_self_check_receipt(receipt)
        receipt_document = deployment_self_check_receipt_document(receipt)
    except (DeploymentSelfCheckContractError, ValueError) as exc:
        raise control_error(
            "CANDIDATE_SELF_CHECK_RECEIPT_INVALID",
            "candidate self-check",
            "后端镜像没有返回与冻结配置一致的严格自检收据",
            "保持当前服务状态并修复镜像内自检后重试",
        ) from exc
    return {
        "schema": "lyraflockDeploymentSelfCheckBinding/v1",
        "status": "passed",
        "receipt": receipt_document,
        "receipt_sha256": sha256_bytes(receipt_bytes),
        "backend_image_id": backend_image_id,
        "candidate_environment_sha256": context.plan["inputs"]["candidate_resolved_env_digest"],
    }


def _candidate_evidence_projection(
    plan: Mapping[str, Any],
    run: Mapping[str, Any],
) -> dict[str, Any]:
    """从已经由调用方闭合的 plan/run 派生持久候选证据投影。

    参数:
        plan（Mapping[str, Any]）表示 release、candidate 和网络槽位身份。
        run（Mapping[str, Any]）表示调用方已验证为 self-check 写前态或完整候选终态的 journal。

    返回:
        dict[str, Any]: 独立保存且不含 endpoint、CIDR 或凭据路径的候选证据。
    """

    release = plan.get("release")
    candidate = plan.get("candidate")
    phase_evidence = run.get("phase_evidence")
    storage_evidence = phase_evidence.get("storage_prepared") if isinstance(phase_evidence, Mapping) else None
    deployment_self_check = run.get("deployment_self_check")
    validation_attempt = validated_candidate_validation_attempt(
        run.get("candidate_validation_attempt"),
    )
    validation_sequence = validation_attempt.get("sequence") if validation_attempt is not None else None
    expected_backup_ref = f"candidate-{plan.get('plan_id', '')}-v{validation_sequence}"
    backup = storage_evidence.get("backup") if isinstance(storage_evidence, Mapping) else None
    backup_valid = (
        isinstance(backup, dict)
        and isinstance(backup.get("application_binding_digest"), str)
        and SHA256_HEX_PATTERN.fullmatch(backup["application_binding_digest"]) is not None
        and (
            backup == {"status": "disabled", "application_binding_digest": backup["application_binding_digest"]}
            or (
                set(backup) == {"status", "application_binding_digest", "backup_set_ref", "verification_digest"}
                and backup.get("status") == "verified"
                and backup.get("backup_set_ref") == expected_backup_ref
                and isinstance(backup.get("verification_digest"), str)
                and SHA256_HEX_PATTERN.fullmatch(backup["verification_digest"]) is not None
            )
        )
    )
    if (
        not isinstance(release, Mapping)
        or not isinstance(candidate, Mapping)
        or not isinstance(run.get("image_ids"), Mapping)
        or not isinstance(run.get("acceptance"), Mapping)
        or not isinstance(deployment_self_check, Mapping)
        or validation_attempt is None
        or not isinstance(storage_evidence, Mapping)
        or not backup_valid
    ):
        raise control_error(
            "CANDIDATE_EVIDENCE_INVALID",
            "candidate evidence",
            "候选镜像、运行验收、镜像内自检或备份恢复证据不完整",
            "核对原候选的镜像、运行验收、自检、存储和备份恢复证据闭集",
        )
    return {
        "schema": CANDIDATE_EVIDENCE_SCHEMA,
        "plan_id": plan["plan_id"],
        "release_id": release["release_id"],
        "candidate_ref": release["candidate_ref"],
        "network_slot": candidate["network_slot"],
        "validation_attempt": dict(validation_attempt),
        "image_ids": dict(run["image_ids"]),
        "acceptance": dict(run["acceptance"]),
        "deployment_self_check": copy.deepcopy(dict(deployment_self_check)),
        "production_baseline_unchanged": run.get("production_baseline_unchanged") is True,
    }


def _candidate_evidence_document(
    plan: Mapping[str, Any],
    run: Mapping[str, Any],
) -> dict[str, Any]:
    """只从完整候选终态派生可供正式发布消费的候选证据。"""

    _require_candidate_phase_journal_closure(run, require_terminal=True)
    return _candidate_evidence_projection(plan, run)


def _candidate_self_check_evidence_document(
    plan: Mapping[str, Any],
    run: Mapping[str, Any],
) -> dict[str, Any]:
    """从 self-check action 的精确写前状态派生待原子发布证据。

    self-check 必须仍是唯一进行中阶段，完成前缀和证据键必须精确停在它之前。这样阶段内先
    持久化候选证据不会把任意非终态 journal 伪装成正式可消费终态；正式入口仍统一调用
    ``_candidate_evidence_document`` 并要求 cleanup 已完成。
    """

    _require_candidate_phase_journal_closure(run)
    inflight = run.get("inflight_phase")
    phase = next(
        (item for item in CANDIDATE_PHASES if item.name == inflight),
        None,
    )
    if phase is None or phase.action is not CandidateExecutor._phase_self_check:
        raise control_error(
            "RUN_JOURNAL_DRIFT",
            "candidate evidence write state",
            "候选证据只能由唯一 self-check 阶段的写前状态生成",
            "停止续跑并核对候选阶段 journal",
        )
    if phase.name in run["phase_evidence"]:
        raise control_error(
            "RUN_JOURNAL_DRIFT",
            "candidate evidence write state",
            "候选证据写前 journal 不是 self-check 的精确完成前缀",
            "停止续跑并核对候选阶段 journal",
        )
    return _candidate_evidence_projection(plan, run)


def _require_candidate_preserved_production(
    context: DeploymentPlanContext,
    runner: CommandRunner,
) -> None:
    """要求 candidate 启动前及验收结束时目标仍满足首装的空环境约束。

    参数:
        context（DeploymentPlanContext）表示冻结 candidate 前现网三类摘要的计划上下文。
        runner（CommandRunner）表示复核 systemd、Docker、网络与端口事实的只读执行边界。
    """

    active_release = active_release_path(context.runtime_policy)
    roles = deployment_input_specs_by_role()
    instance_root = Path(context.profile[roles["instance_root"].name])
    deployment_kind = context.plan.get("deployment_kind")
    inputs = context.plan.get("inputs")
    if not isinstance(inputs, Mapping):
        raise control_error(
            "PLAN_INPUT_DRIFT",
            "candidate baseline",
            "candidate plan 缺少生产基线输入闭集",
            "保持生产对象不变并使用未修改的登记 plan",
        )
    if deployment_kind != "install":
        raise control_error(
            "DEPLOYMENT_KIND_INVALID",
            "deployment plan",
            "候选计划必须绑定全新安装",
            "使用当前控制面在空环境生成计划",
        )
    candidate = context.plan.get("candidate")
    project_name = candidate.get("project_name") if isinstance(candidate, Mapping) else None
    plan_id = context.plan.get("plan_id")
    try:
        if not isinstance(plan_id, str) or not isinstance(project_name, str):
            raise ValueError("install plan identity incomplete")
        require_install_baseline_absent(
            policy=context.runtime_policy,
            layout=context.deployment_layout,
            instance_root=instance_root,
            exposure=install_exposure_from_profile(context.profile),
            runner=runner,
            allowed_plan_id=plan_id,
            allowed_candidate_project=project_name,
            formal_subnet=context.topology.network_subnet,
        )
    except (DeploymentControlError, ValueError) as exc:
        raise control_error(
            "CANDIDATE_PRODUCTION_BASELINE_DRIFT",
            "install baseline",
            "隔离 candidate 期间首装完整缺席基线出现受管对象",
            "停止 candidate；核对未完成 journal 与精确受管对象后重试",
            human_locations=diagnostic_locations(exc),
        ) from exc
    if (
        active_release is not None
        or active_storage_binding(instance_root) is not None
        or file_state_digest(registered_pointer_path(context.runtime_policy)) != inputs.get("active_release_digest")
        or directory_tree_digest(instance_root / STORAGE_GENERATION_CONTROL_PATH)
        != inputs.get("active_storage_digest")
        or inputs.get("active_runtime_baseline_digest") != install_runtime_baseline_digest()
    ):
        raise control_error(
            "CANDIDATE_PRODUCTION_BASELINE_DRIFT",
            "install baseline",
            "隔离 candidate 期间首装缺席基线摘要发生变化",
            "停止 candidate；核对未完成 journal 与精确受管对象后重试",
        )


def _registered_postgres_cleanup(context: DeploymentPlanContext) -> Mapping[str, Any] | None:
    """从同 plan 的持久 journal 恢复数据库退役范围，根目录消失后仍能证明外部资源缺席。"""
    path = context.deployment_layout.run_file(str(context.plan["plan_id"]))
    if not path_entry_exists(path):
        return None
    run = load_json_file(path, label="candidate PostgreSQL cleanup")
    if run.get("schema") != RUN_SCHEMA or run.get("plan_id") != context.plan["plan_id"]:
        raise control_error(
            "RUN_JOURNAL_DRIFT", "candidate PostgreSQL", "清理登记不属于当前 plan", "保留资源并核对 journal",
        )
    scope = run.get("candidate_postgres_cleanup")
    if scope is not None and not isinstance(scope, Mapping):
        raise control_error("RUN_JOURNAL_DRIFT", "candidate PostgreSQL", "清理登记不是冻结对象", "保留原始清理证据")
    return scope


def _cleanup_candidate(
    context: DeploymentPlanContext,
    runner: CommandRunner,
    *,
    frozen_scope: Mapping[str, object] | None = None,
) -> dict[str, bool]:
    """先原子隔离候选根，再精确清理该 plan 的容器、网络与 tombstone。

    参数:
        context（DeploymentPlanContext）表示候选 Compose 项目与受控目录边界。
        runner（CommandRunner）表示按精确项目标签查询和移除 Docker 对象的命令边界。
        frozen_scope（Mapping[str, object] | None）表示 abort 写前冻结的目录与 Docker 对象身份；
            只删除同一 device/inode 目录与冻结 ID 集合内的剩余对象。

    返回:
        dict[str, bool]: 候选根、tombstone、项目容器和项目网络均已消失的确认标记。

    异常:
        DeploymentControlError: 登记项目仍有容器、标签网络或目录越界时抛出。
    """

    postgres_scope = _registered_postgres_cleanup(context)
    if frozen_scope is not None and postgres_scope != frozen_scope.get("postgres_cleanup"):
        raise control_error(
            "CANDIDATE_CLEANUP_SCOPE_INVALID", "candidate PostgreSQL",
            "数据库清理范围与 abort 冻结范围不同", "零删除并核对原始 journal",
        )
    try:
        if postgres_scope is not None:
            validate_postgres_cleanup(context, postgres_scope, runner)
        elif path_entry_exists(application_postgres_binding_path(context.candidate_instance_root)):
            raise ValueError("candidate_postgres_cleanup_not_frozen")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise control_error(
            "CANDIDATE_CLEANUP_SCOPE_INVALID", "candidate PostgreSQL",
            "数据库清理范围未冻结或发生漂移", "零删除并核对登记资源",
        ) from exc
    tombstone = _candidate_abort_tombstone(context)
    source_present, tombstone_present, directory_identity = _candidate_cleanup_directory_state(
        context,
        tombstone=tombstone,
    )
    if frozen_scope is not None:
        expected_identity = frozen_scope.get("candidate_root_identity")
        if directory_identity is not None and directory_identity != expected_identity:
            raise control_error(
                "CANDIDATE_CLEANUP_SCOPE_INVALID",
                "candidate directory",
                "候选 source/tombstone 已不再是 abort 写前冻结目录身份",
                "零删除并人工核对精确候选目录",
            )
    if source_present:
        try:
            os.rename(context.candidate_root, tombstone)
            _fsync_directory(context.deployment_layout.candidates)
        except OSError as exc:
            raise control_error(
                "CANDIDATE_CLEANUP_DETACH_FAILED",
                "candidate directory",
                "候选目录无法原子移入 plan 绑定 tombstone",
                "保留 abort intent 并从同一 plan 恢复清理",
            ) from exc
        source_present = False
        tombstone_present = True

    project_filter = f"label={COMPOSE_PROJECT_LABEL}=" f"{context.plan['candidate']['project_name']}"
    container_query = (
        "docker",
        "container",
        "ls",
        "--all",
        "--no-trunc",
        "--filter",
        project_filter,
        "--format",
        "{{.ID}}",
    )
    network_query = (
        "docker",
        "network",
        "ls",
        "--no-trunc",
        "--filter",
        project_filter,
        "--format",
        "{{.ID}}",
    )
    container_ids = output_identifiers(runner.run(container_query).stdout)
    network_ids: tuple[str, ...] | None = None
    if frozen_scope is not None:
        network_ids = output_identifiers(runner.run(network_query).stdout)
        for kind, identifiers in (("container", container_ids), ("network", network_ids)):
            frozen_identifiers = frozen_scope.get(kind + "_identity_sha256")
            if not isinstance(frozen_identifiers, list) or any(
                sha256_bytes(identifier.encode("utf-8")) not in frozen_identifiers for identifier in identifiers
            ):
                raise control_error(
                    "CANDIDATE_CLEANUP_SCOPE_INVALID",
                    f"candidate {kind}",
                    "拟删除的候选对象已超出 abort 写前冻结范围",
                    "零删除并核对原 plan 冻结的 Docker 对象",
                )
    if container_ids:
        runner.run(
            (
                "docker",
                "container",
                "rm",
                "--force",
                *container_ids,
            )
        )
    if runner.run(container_query).stdout.strip():
        raise control_error(
            "CANDIDATE_CLEANUP_INCOMPLETE",
            "candidate compose",
            "登记候选项目仍存在容器",
            "只处理该 plan 的 Compose 项目后重新清理",
        )
    if context.knowledge_query_binding is not None:
        from deploy.control_plane.knowledge_query import require_query_network_containers_absent

        require_query_network_containers_absent(context.knowledge_query_binding, runner, container_ids)
    if network_ids is None:
        network_ids = output_identifiers(runner.run(network_query).stdout)
    if network_ids:
        runner.run(("docker", "network", "rm", *network_ids))
    if runner.run(network_query).stdout.strip():
        raise control_error(
            "CANDIDATE_CLEANUP_INCOMPLETE",
            "candidate network",
            "登记候选项目仍存在显式标签网络",
            "只处理该 plan 的 Compose 项目网络后重新清理",
        )
    retire_postgres(context, postgres_scope, runner)
    if tombstone_present:
        safe_remove_tree(tombstone, context.deployment_layout.candidates)
    return {
        "candidate_root_absent": not path_entry_exists(context.candidate_root),
        "candidate_tombstone_absent": not path_entry_exists(tombstone),
        "project_containers_absent": True,
        "project_networks_absent": True,
        "postgres_resources_absent": True,
    }


def _candidate_abort_tombstone(context: DeploymentPlanContext) -> Path:
    """从 plan 的 candidate 引用派生同父目录、不可扫描猜测的 abort tombstone。"""

    candidate = context.plan.get("release")
    candidate_ref = candidate.get("candidate_ref") if isinstance(candidate, Mapping) else None
    if not isinstance(candidate_ref, str) or _SAFE_REF_PATTERN.fullmatch(candidate_ref) is None:
        raise control_error(
            "CANDIDATE_CLEANUP_SCOPE_INVALID",
            "candidate directory",
            "候选 plan 缺少可派生 tombstone 的安全引用",
            "零删除并核对登记 plan",
        )
    digest = sha256_bytes(
        canonical_json_bytes(
            {
                "schema": _CANDIDATE_ABORT_SCHEMA,
                "plan_id": context.plan["plan_id"],
                "candidate_ref": candidate_ref,
            }
        )
    )[:32]
    return context.deployment_layout.candidates / f".lyraflock-candidate-abort-{digest}.tombstone"


def _candidate_cleanup_directory_state(
    context: DeploymentPlanContext,
    *,
    tombstone: Path,
) -> tuple[bool, bool, dict[str, int] | None]:
    """闭合 source/tombstone 二选一状态并返回不随原子 rename 变化的目录身份。"""

    source_present = path_entry_exists(context.candidate_root)
    tombstone_present = path_entry_exists(tombstone)
    if source_present and tombstone_present:
        raise control_error(
            "CANDIDATE_CLEANUP_SCOPE_INVALID",
            "candidate directory",
            "候选 source 与 plan 绑定 tombstone 同时存在",
            "零删除并人工核对精确候选目录",
        )
    selected = context.candidate_root if source_present else tombstone if tombstone_present else None
    if selected is None:
        return False, False, None
    normalized = validated_remove_tree_target(selected, context.deployment_layout.candidates)
    try:
        metadata = normalized.lstat()
    except OSError as exc:
        raise control_error(
            "CANDIDATE_CLEANUP_SCOPE_INVALID",
            "candidate directory",
            "候选清理目录身份无法稳定读取",
            "零删除并修复控制目录后重试",
        ) from exc
    return (
        source_present,
        tombstone_present,
        {
            "device": metadata.st_dev,
            "inode": metadata.st_ino,
        },
    )


def _candidate_cleanup_scope_evidence(
    context: DeploymentPlanContext,
    run: Mapping[str, Any],
    runner: CommandRunner,
    *,
    require_storage: bool = True,
) -> dict[str, object]:
    """证明 abort 将删除的目录、容器、网络与存储只属于登记 candidate。"""

    _source_present, _tombstone_present, directory_identity = _candidate_cleanup_directory_state(
        context,
        tombstone=_candidate_abort_tombstone(context),
    )
    if directory_identity is None:
        raise control_error(
            "CANDIDATE_CLEANUP_SCOPE_INVALID",
            "candidate directory",
            "候选清理范围尚未登记 source 或 plan 绑定 tombstone 身份",
            "零删除并核对原始 run journal",
        )

    project_name = str(context.plan["candidate"]["project_name"])
    project_filter = f"label={COMPOSE_PROJECT_LABEL}={project_name}"
    container_ids = output_identifiers(
        runner.run(
            (
                "docker",
                "container",
                "ls",
                "--all",
                "--no-trunc",
                "--filter",
                project_filter,
                "--format",
                "{{.ID}}",
            )
        ).stdout
    )
    image_ids = run.get("image_ids")
    expected_services = {
        context.topology.backend.compose_service_name: "backend",
        context.topology.gateway.compose_service_name: "gateway",
        _CANDIDATE_SELF_CHECK_SERVICE: "backend",
    }
    seen_services: set[str] = set()
    if not isinstance(image_ids, Mapping) or len(container_ids) > len(expected_services):
        raise control_error(
            "CANDIDATE_CLEANUP_SCOPE_INVALID",
            "candidate containers",
            "候选清理范围缺少镜像闭集或包含多余容器",
            "零删除并核对该 plan 的 Compose 项目",
        )
    for container_id in container_ids:
        try:
            document = single_inspect_document(runner.run(("docker", "container", "inspect", container_id)).stdout)
            config = document.get("Config")
            labels = config.get("Labels") if isinstance(config, Mapping) else None
            service = labels.get(COMPOSE_SERVICE_LABEL) if isinstance(labels, Mapping) else None
            role = expected_services.get(str(service))
            if (
                document.get("Id") != container_id
                or not isinstance(labels, Mapping)
                or labels.get(COMPOSE_PROJECT_LABEL) != project_name
                or (
                    context.instance_binding is not None
                    and labels.get(DEPLOYMENT_INSTANCE_LABEL) != context.instance_binding["instance_id"]
                )
                or role is None
                or str(service) in seen_services
                or document.get("Image") != image_ids.get(role)
            ):
                raise ValueError
            seen_services.add(str(service))
        except (KeyError, TypeError, ValueError) as exc:
            raise control_error(
                "CANDIDATE_CLEANUP_SCOPE_INVALID",
                "candidate containers",
                "候选容器的项目、服务或冻结镜像身份不属于登记 plan",
                "零删除并人工核对精确 Docker 对象",
            ) from exc
    network_ids = output_identifiers(
        runner.run(
            (
                "docker",
                "network",
                "ls",
                "--no-trunc",
                "--filter",
                project_filter,
                "--format",
                "{{.ID}}",
            )
        ).stdout
    )
    if len(network_ids) > 1:
        raise control_error(
            "CANDIDATE_CLEANUP_SCOPE_INVALID",
            "candidate network",
            "登记候选项目关联了多个网络",
            "零删除并核对该 plan 的网络对象",
        )
    if network_ids:
        try:
            network = single_inspect_document(runner.run(("docker", "network", "inspect", network_ids[0])).stdout)
            labels = network.get("Labels")
            ipam = network.get("IPAM")
            configs = ipam.get("Config") if isinstance(ipam, Mapping) else None
            config = configs[0] if isinstance(configs, list) and len(configs) == 1 else None
            attached = network.get("Containers")
            if (
                network.get("Id") != network_ids[0]
                or network.get("Driver") != context.candidate_topology.network_driver
                or not isinstance(labels, Mapping)
                or labels.get(COMPOSE_PROJECT_LABEL) != project_name
                or labels.get(COMPOSE_NETWORK_LABEL) != context.candidate_topology.compose_network_name
                or (
                    context.instance_binding is not None
                    and labels.get(DEPLOYMENT_INSTANCE_LABEL) != context.instance_binding["instance_id"]
                )
                or not isinstance(config, Mapping)
                or config.get("Subnet") != str(context.candidate_topology.network_subnet)
                or config.get("Gateway") != str(context.candidate_topology.network_gateway)
                or not isinstance(attached, Mapping)
                or not set(attached).issubset(set(container_ids))
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise control_error(
                "CANDIDATE_CLEANUP_SCOPE_INVALID",
                "candidate network",
                "候选网络的项目、拓扑或容器成员不属于登记 plan",
                "零删除并人工核对精确 Docker 网络",
            ) from exc
    if require_storage:
        storage = _storage_command(context, runner, StorageGenerationCommand.STATUS)
        active = storage.get("active")
        if (
            storage.get("phase") != "active"
            or not isinstance(active, Mapping)
            or active.get("generation_ref") != context.plan["candidate"]["generation_ref"]
            or active.get("instance_ref") != context.plan["candidate"]["instance_ref"]
        ):
            raise control_error(
                "CANDIDATE_CLEANUP_SCOPE_INVALID",
                "candidate storage",
                "候选存储不属于登记 generation 与 instance",
                "零删除并核对该 plan 的候选存储状态",
            )
    scope: dict[str, object] = {
        "container_count": len(container_ids),
        "network_count": len(network_ids),
        "storage_scope_verified": int(require_storage),
        "candidate_root_identity": directory_identity,
        "container_identity_sha256": [sha256_bytes(identifier.encode("utf-8")) for identifier in sorted(container_ids)],
        "network_identity_sha256": [sha256_bytes(identifier.encode("utf-8")) for identifier in sorted(network_ids)],
        "project_identity_sha256": sha256_bytes(project_name.encode("utf-8")),
        "storage_identity_sha256": sha256_bytes(
            canonical_json_bytes(
                {
                    "generation_ref": context.plan["candidate"]["generation_ref"],
                    "instance_ref": context.plan["candidate"]["instance_ref"],
                }
            )
        ),
    }
    postgres_scope = run.get("candidate_postgres_cleanup")
    if postgres_scope is None:
        postgres_scope = prepare_postgres_cleanup(context, runner)
    else:
        validate_postgres_cleanup(context, postgres_scope, runner)
    scope["postgres_cleanup"] = postgres_scope
    scope["identity_sha256"] = sha256_bytes(canonical_json_bytes(scope))
    return scope


def _candidate_cleanup_scope_is_subset(
    current: Mapping[str, object],
    original: Mapping[str, object],
) -> bool:
    """仅当当前剩余对象是写前冻结身份的子集时允许恢复清理。"""

    for key in ("project_identity_sha256", "storage_identity_sha256", "candidate_root_identity", "postgres_cleanup"):
        if current.get(key) != original.get(key):
            return False
    for key in ("container_identity_sha256", "network_identity_sha256"):
        current_values = current.get(key)
        original_values = original.get(key)
        if (
            not isinstance(current_values, list)
            or not isinstance(original_values, list)
            or not set(current_values).issubset(set(original_values))
        ):
            return False
    return True


def _candidate_cleanup_absence_evidence(
    context: DeploymentPlanContext,
    runner: CommandRunner,
) -> dict[str, bool]:
    """在 abort 恢复时严格证明该 plan 的容器、网络与候选根全部消失。"""

    project_filter = f"label={COMPOSE_PROJECT_LABEL}={context.plan['candidate']['project_name']}"
    containers = runner.run(
        (
            "docker",
            "container",
            "ls",
            "--all",
            "--no-trunc",
            "--filter",
            project_filter,
            "--format",
            "{{.ID}}",
        )
    ).stdout
    networks = runner.run(
        (
            "docker",
            "network",
            "ls",
            "--no-trunc",
            "--filter",
            project_filter,
            "--format",
            "{{.ID}}",
        )
    ).stdout
    evidence = {
        "candidate_root_absent": not path_entry_exists(context.candidate_root),
        "candidate_tombstone_absent": not path_entry_exists(_candidate_abort_tombstone(context)),
        "project_containers_absent": not containers.strip(),
        "project_networks_absent": not networks.strip(),
        "postgres_resources_absent": postgres_cleanup_absent(context, _registered_postgres_cleanup(context), runner),
    }
    if not all(evidence.values()):
        raise control_error(
            "CANDIDATE_CLEANUP_INCOMPLETE",
            "candidate abort recovery",
            "候选资源并未形成可提交取消状态的严格缺失证明",
            "仅在剩余身份属于写前范围时恢复精确清理",
        )
    return evidence


class CandidateExecutor:
    """按唯一阶段注册表执行、续跑并逆序清理隔离候选。"""

    def __init__(
        self,
        context: DeploymentPlanContext,
        runner: CommandRunner,
    ) -> None:
        """绑定一个 plan 的候选上下文、命令边界和唯一 run journal。

        参数:
            context（DeploymentPlanContext）表示当前候选的冻结输入和私有执行值。
            runner（CommandRunner）表示全部外部命令的无 shell 执行边界。
        """

        self.context = context
        self.runner = runner
        self.run_path = context.deployment_layout.run_file(str(context.plan["plan_id"]))
        self.run: dict[str, Any] = self._load_or_create_run()
        self.temporary_owner = TemporaryContainerOwner(self.run, self._persist)

    def _load_or_create_run(self) -> dict[str, Any]:
        """加载同 plan journal 或创建规范初始状态。

        返回:
            dict[str, Any]: 已确认 plan 身份一致的既有 journal，或尚未完成任何阶段的新 journal。

        异常:
            DeploymentControlError: 既有 journal 的 Schema 或 plan 标识发生漂移时抛出。
        """

        if path_entry_exists(self.run_path):
            value = load_json_file(self.run_path, label="deployment run")
            if value.get("schema") != RUN_SCHEMA or value.get("plan_id") != self.context.plan["plan_id"]:
                raise control_error(
                    "RUN_JOURNAL_DRIFT",
                    "deployment run",
                    "既有 run journal 不属于当前 plan",
                    "停止续跑并核对登记对象",
                )
            return value
        return {
            "schema": RUN_SCHEMA,
            "plan_id": self.context.plan["plan_id"],
            "status": DeploymentRunStatus.RUNNING.value,
            "candidate_validation_attempt": (new_candidate_validation_attempt_document(1)),
            "completed_phases": [],
            "inflight_phase": None,
            "phase_evidence": {},
            "image_ids": {},
            "acceptance": None,
            "deployment_self_check": None,
            "updated_at": utc_now(),
        }

    def _persist(self) -> None:
        """原子持久化候选 journal 并刷新统一更新时间。"""

        persist_run_document(self.run_path, self.run)

    def _registered_image_id(self, role: str) -> str:
        """返回 run journal 中一个中央镜像职责的非空内容 ID。

        参数:
            role（str）表示 ``DeploymentImageSpec`` 登记的镜像职责。

        返回:
            str: 已由对应完成阶段冻结的 Docker image ID。

        异常:
            DeploymentControlError: 职责未登记或 journal 缺少非空字符串 ID 时抛出。
        """

        image_ids = self.run.get("image_ids")
        value = image_ids.get(role) if isinstance(image_ids, dict) else None
        if (
            role not in deployment_image_specs_by_role()
            or not isinstance(value, str)
            or DOCKER_IMAGE_ID_PATTERN.fullmatch(value) is None
        ):
            raise control_error(
                "RUN_JOURNAL_DRIFT",
                role,
                "候选 journal 缺少已完成镜像阶段的内容 ID",
                "停止续跑并核对唯一镜像阶段证据",
            )
        return value

    def _candidate_backup_policy(self) -> dict[str, str]:
        """从候选实例独立登记读取备份开关，禁止通过阶段证据自行关闭备份。"""
        binding = load_application_postgres_binding(
            application_postgres_binding_path(self.context.candidate_instance_root)
        )
        if binding.instance_id != self.context.plan["candidate"]["instance_ref"]:
            raise ValueError("postgres_backup_candidate_identity_mismatch")
        return application_backup_policy(binding, generation=self.context.plan["candidate"]["generation_ref"])

    def _candidate_backup_reference(self) -> str:
        """返回与当前 plan 及候选验收尝试唯一绑定的备份制品引用。

        返回:
            str: 由已验证 plan ID 和单调候选验收序号派生的安全备份引用。
        """

        plan_id = self.context.plan.get("plan_id")
        attempt = validated_candidate_validation_attempt(
            self.run.get("candidate_validation_attempt"),
        )
        sequence = attempt.get("sequence") if attempt is not None else None
        reference = f"candidate-{plan_id}-v{sequence}"
        if (
            not isinstance(plan_id, str)
            or PLAN_ID_PATTERN.fullmatch(plan_id) is None
            or isinstance(sequence, bool)
            or not isinstance(sequence, int)
            or sequence <= 0
            or _SAFE_REF_PATTERN.fullmatch(reference) is None
        ):
            raise control_error(
                "CANDIDATE_BACKUP_IDENTITY_INVALID",
                "candidate backup",
                "候选 plan 无法派生规范备份验证引用",
                "保持当前服务状态并重新生成 plan",
            )
        return reference

    def _candidate_backup_verification(self, backup_ref: str) -> dict[str, Any]:
        """通过受管宿主入口解密并校验候选备份的密文、清单和 PostgreSQL WAL。

        参数:
            backup_ref（str）表示当前候选 plan 唯一绑定的备份集合引用。

        返回:
            dict[str, Any]: 宿主备份 CLI 返回并通过回执字段校验的制品验证文档。
        """

        return _storage_command(
            self.context,
            self.runner,
            PostgresBackupCommand.VERIFY,
            "--backup-set-ref",
            backup_ref,
        )

    def execute(self) -> Mapping[str, Any]:
        """复核既有证据，并沿同一候选阶段图续跑至自检通过。

        返回:
            Mapping[str, Any]: 自检和精确清理完成且正式基线未变化的 ``candidate_passed`` journal。

        异常:
            DeploymentControlError: journal 不是阶段前缀、证据漂移或任一阶段失败时抛出。
        """

        try:
            run_status = parse_str_enum(DeploymentRunStatus, self.run.get("status"))
        except (TypeError, ValueError) as exc:
            raise control_error(
                "RUN_JOURNAL_DRIFT",
                "deployment run status",
                "run journal 状态不属于中央状态闭集",
                "停止续跑并核对该 plan 的 journal",
            ) from exc
        if not run_status.allows_candidate_revalidation or not promotion_untouched(self.run):
            raise control_error(
                "CANDIDATE_REVALIDATION_BLOCKED",
                "deployment run status",
                "正式发布或 inverse 仍有登记状态，禁止候选命令覆盖 journal",
                "按原计划继续完成首次安装",
            )
        require_candidate_validation_attempt(self.run)
        self.temporary_owner.recover(self.runner)
        _require_candidate_phase_journal_closure(
            self.run,
            require_terminal=run_status.requires_complete_candidate,
        )
        completed = self.run["completed_phases"]
        inflight = self.run.get("inflight_phase")
        if isinstance(inflight, str):
            interrupted_phase = next(phase for phase in CANDIDATE_PHASES if phase.name == inflight)
            self._rollback_completed(current_phase=interrupted_phase)
            self._persist()
            self.require_index_registration(require_registered=False)
            _require_candidate_phase_journal_closure(self.run)
            completed = self.run["completed_phases"]
        try:
            self._verify_completed_evidence()
        except OSError as exc:
            raise control_error(
                "RUN_PHASE_EVIDENCE_DRIFT",
                "deployment run",
                "已完成阶段登记文件不可读取",
                "停止续跑并核对该 plan 的登记对象",
            ) from exc
        try:
            for phase in CANDIDATE_PHASES:
                if phase.name in completed:
                    continue
                if phase.predecessor is not None and phase.predecessor not in completed:
                    raise control_error(
                        "RUN_PHASE_PREDECESSOR_MISSING",
                        phase.name,
                        "候选阶段前置证据缺失",
                        "停止续跑并检查 run journal",
                    )
                self.run["inflight_phase"] = phase.name
                self._persist()
                if isinstance(self.runner, SubprocessCommandRunner):
                    self.runner.clear_failure_evidence()
                phase.action(self)
                completed.append(phase.name)
                self.run["inflight_phase"] = None
                self._persist()
        except BaseException as phase_error:
            self.run["status"] = DeploymentRunStatus.FAILED.value
            phase_name = self.run.get("inflight_phase")
            append_failure_evidence(
                self.run,
                phase_name=phase_name if isinstance(phase_name, str) else "candidate",
                error=phase_error,
                runner=self.runner,
            )
            try:
                self._persist()
            except BaseException:
                failures = self.run.get("failure_evidence")
                if isinstance(failures, list) and failures and isinstance(failures[-1], dict):
                    failures[-1]["initial_persist_failed"] = True
            try:
                current_phase = next(
                    (phase for phase in CANDIDATE_PHASES if phase.name == self.run.get("inflight_phase")),
                    None,
                )
                self._rollback_completed(current_phase=current_phase)
            except BaseException as cleanup_error:
                self.run["status"] = DeploymentRunStatus.CANDIDATE_CLEANUP_FAILED.value
                cleanup_phase = self.run.get("inflight_phase")
                append_failure_evidence(
                    self.run,
                    phase_name=(f"inverse:{cleanup_phase}" if isinstance(cleanup_phase, str) else "candidate-inverse"),
                    error=cleanup_error,
                    runner=self.runner,
                )
                cleanup_diagnostic = Diagnostic(
                    "CANDIDATE_CLEANUP_FAILED",
                    "candidate cleanup",
                    "候选阶段失败后的精确资源清理未完成",
                    "只按该 plan 登记对象恢复清理，再从同一 journal 续跑",
                )
                try:
                    self._persist()
                except Exception as journal_error:
                    journal_diagnostics = (
                        journal_error.diagnostics
                        if isinstance(journal_error, DeploymentControlError)
                        else (
                            Diagnostic(
                                "CANDIDATE_CLEANUP_JOURNAL_FAILED",
                                "deployment run",
                                "候选清理失败状态无法原子持久化",
                                "保留登记对象，修复控制目录后从同一 plan 续跑",
                            ),
                        )
                    )
                    raise DeploymentControlError(
                        cleanup_diagnostic,
                        *journal_diagnostics,
                        human_locations=diagnostic_locations(cleanup_error, journal_error),
                    ) from cleanup_error
                try:
                    self.require_index_registration(require_registered=False)
                except DeploymentControlError as index_error:
                    raise DeploymentControlError(
                        cleanup_diagnostic,
                        *index_error.diagnostics,
                        human_locations=diagnostic_locations(cleanup_error, index_error),
                    ) from cleanup_error
                raise DeploymentControlError(
                    cleanup_diagnostic,
                    human_locations=diagnostic_locations(cleanup_error),
                ) from cleanup_error
            try:
                self._persist()
            except Exception as journal_error:
                journal_diagnostics = (
                    journal_error.diagnostics if isinstance(journal_error, DeploymentControlError) else ()
                )
                raise DeploymentControlError(
                    Diagnostic(
                        "CANDIDATE_CLEANUP_JOURNAL_FAILED",
                        "deployment run",
                        "候选 inverse 已执行但清理结果无法原子持久化",
                        "不要重建对象；修复控制目录后从同一 plan 续跑",
                    ),
                    *journal_diagnostics,
                    human_locations=diagnostic_locations(phase_error, journal_error),
                ) from phase_error
            self.require_index_registration(require_registered=False)
            raise phase_error
        _require_candidate_phase_journal_closure(self.run, require_terminal=True)
        self.run["status"] = DeploymentRunStatus.CANDIDATE_PASSED.value
        self._persist()
        self.require_index_registration(require_registered=True)
        return self.run

    def require_index_registration(self, *, require_registered: bool) -> None:
        """验证已持久化 journal 状态及其对象身份登记。

        参数:
            require_registered（bool）表示当前阶段是否必须已有候选对象索引条目。

        异常:
            DeploymentControlError: journal 状态不闭合或索引身份不一致时抛出。
        """

        try:
            DeploymentRunStatus(self.run["status"])
        except (KeyError, TypeError, ValueError) as exc:
            raise control_error(
                "RUN_JOURNAL_DRIFT",
                "deployment run status",
                "候选 journal 状态不属于中央闭集",
                "停止续跑并核对 run journal",
            ) from exc
        require_index_registration(
            self.context.deployment_layout,
            self.context.plan,
            require_registered=require_registered,
        )

    def _rollback_completed(
        self,
        *,
        current_phase: DeploymentPhaseSpec[CandidateExecutor] | None,
    ) -> None:
        """候选失败或中断后清理登记资源并保留合法阶段前缀。

        参数:
            current_phase（DeploymentPhaseSpec[CandidateExecutor] | None）表示可能只执行一部分的当前阶段。

        异常:
            DeploymentControlError: 精确候选资源未能全部清理时失败关闭。
        """

        self.temporary_owner.recover(self.runner)
        completed = self.run.get("completed_phases", [])
        rollback_boundary = next(
            (index for index, phase in enumerate(CANDIDATE_PHASES) if phase.rollback is not None),
            len(CANDIDATE_PHASES),
        )
        completed_rollback_phases = [
            phase for phase in CANDIDATE_PHASES if phase.name in completed and phase.rollback is not None
        ]
        rollback_phase = (
            current_phase
            if current_phase is not None and current_phase.rollback is not None
            else (completed_rollback_phases[-1] if completed_rollback_phases else None)
        )
        if rollback_phase is not None:
            rollback = rollback_phase.rollback
            if rollback is None:
                raise RuntimeError("候选回退阶段缺少 inverse")
            rollback(self)
            retained_names = [phase.name for phase in CANDIDATE_PHASES[:rollback_boundary] if phase.name in completed]
            self.run["completed_phases"] = retained_names
            self.run["phase_evidence"] = {
                key: value
                for key, value in self.run.get(
                    "phase_evidence",
                    {},
                ).items()
                if key in retained_names
            }
            self.run["status"] = DeploymentRunStatus.FAILED_CANDIDATE_CLEANED.value
            self.run["acceptance"] = None
            self.run["deployment_self_check"] = None
            self.run.pop("production_baseline_unchanged", None)
            # 回退已证明旧资源全部缺席；下一次首装必须冻结新资源，不能沿用已删除对象的身份。
            self.run.pop("candidate_postgres_cleanup", None)
        if current_phase is not None and current_phase.name not in self.run.get("completed_phases", ()):
            evidence = self.run.get("phase_evidence")
            if isinstance(evidence, dict):
                evidence.pop(current_phase.name, None)
        self.run["inflight_phase"] = None

    def _verify_completed_evidence(self) -> None:
        """续跑前按阶段登记的验证器复核证据，不建立阶段名分支表。"""

        completed = self.run["completed_phases"]
        evidence_by_phase = self.run["phase_evidence"]
        latest_by_domain = {
            phase.resume_verification_domain: phase.name
            for phase in CANDIDATE_PHASES
            if (phase.name in completed and phase.resume_verification_domain is not None)
        }
        for phase in CANDIDATE_PHASES:
            if phase.name not in completed:
                continue
            if (
                phase.resume_verification_domain is not None
                and latest_by_domain[phase.resume_verification_domain] != phase.name
            ):
                continue
            evidence = evidence_by_phase.get(phase.name)
            verifier = phase.resume_verifier
            if not isinstance(evidence, dict) or verifier is None:
                raise control_error(
                    "RUN_PHASE_EVIDENCE_MISSING",
                    phase.name,
                    "已完成阶段缺少结构化证据或登记验证器",
                    "停止续跑并核对 DeploymentPhaseSpec 与 run journal",
                )
            verifier(self, phase, evidence)

    def _verify_host_preflight(
        self,
        phase: DeploymentPhaseSpec[CandidateExecutor],
        evidence: Mapping[str, Any],
    ) -> None:
        """复核宿主能力和私密文件合同摘要。

        参数:
            phase（DeploymentPhaseSpec[CandidateExecutor]）表示当前宿主预检阶段登记。
            evidence（Mapping[str, Any]）表示先前保存的宿主预检证据。
        """

        if evidence != host_capability_preflight(self.context, self.runner):
            raise self._phase_evidence_drift(phase, "宿主 Docker 或文件契约证据发生漂移")

    def _verify_snapshot(
        self,
        phase: DeploymentPhaseSpec[CandidateExecutor],
        evidence: Mapping[str, Any],
    ) -> None:
        """复核 release、plan 和 Profile 快照身份。

        参数:
            phase（DeploymentPhaseSpec[CandidateExecutor]）表示当前快照阶段登记。
            evidence（Mapping[str, Any]）表示先前保存的快照证据。
        """

        verify_release_snapshot(self.context)
        verify_registered_release(self.context.plan, self.context.release_root)
        registered_plan = load_json_file(
            self.context.deployment_layout.plan_file(str(self.context.plan["plan_id"])),
            label="deployment plan",
        )
        profile_values = parse_env_file(
            self.context.release_layout.profile_snapshot,
            label="release profile",
        )
        expected = {
            "plan_id": self.context.plan["plan_id"],
            "profile_digest": self.context.plan["inputs"]["profile_digest"],
        }
        if (
            evidence != expected
            or canonical_json_bytes(registered_plan) != canonical_json_bytes(self.context.plan)
            or sha256_bytes(render_env(profile_values)) != self.context.plan["inputs"]["profile_digest"]
        ):
            raise self._phase_evidence_drift(phase, "登记 plan、Profile 或 release 快照发生漂移")

    def _verify_materialized(
        self,
        phase: DeploymentPhaseSpec[CandidateExecutor],
        evidence: Mapping[str, Any],
    ) -> None:
        """复核候选 Compose override 与完整 resolved env。

        参数:
            phase（DeploymentPhaseSpec[CandidateExecutor]）表示当前材料生成阶段登记。
            evidence（Mapping[str, Any]）表示先前保存的材料摘要。
        """

        expected_override = sha256_bytes(_candidate_override(self.context))
        expected_environment = self.context.plan["inputs"]["candidate_resolved_env_digest"]
        if (
            sha256_bytes(read_entire_stable_file(self.context.candidate_layout.compose_override)) != expected_override
            or sha256_bytes(read_entire_stable_file(self.context.release_layout.resolved_environment))
            != expected_environment
            or evidence.get("override_digest") != expected_override
            or evidence.get("resolved_env_digest") != expected_environment
        ):
            raise self._phase_evidence_drift(phase, "候选 Compose override 或 resolved env 发生漂移")

    def _verify_built_image(
        self,
        phase: DeploymentPhaseSpec[CandidateExecutor],
        evidence: Mapping[str, Any],
    ) -> None:
        """按阶段登记镜像职责复核内容 ID 和构建族根镜像身份绑定。

        参数:
            phase（DeploymentPhaseSpec[CandidateExecutor]）表示带唯一镜像职责的构建阶段。
            evidence（Mapping[str, Any]）表示先前保存的镜像身份。
        """

        role = phase.resource_role
        if role is None:
            raise self._phase_evidence_drift(phase, "镜像阶段缺少登记职责")
        image_spec = deployment_image_specs_by_role()[role]
        build_family_root_image_id: str | None = None
        if image_spec.build_family_root_role is not None:
            build_family_root_image_id = self._registered_image_id(image_spec.build_family_root_role)
        actual_id = _verified_image_id(
            self.context,
            self.runner,
            role,
            expected_build_family_root_image_id=build_family_root_image_id,
        )
        if self.run["image_ids"].get(role) != actual_id or evidence.get("image_id") != actual_id:
            raise self._phase_evidence_drift(phase, "已完成构建阶段的镜像 ID 发生漂移")

    def _verify_storage(
        self,
        phase: DeploymentPhaseSpec[CandidateExecutor],
        evidence: Mapping[str, Any],
    ) -> None:
        """复核候选应用 PG 数据库活动代次和 revision。

        参数:
            phase（DeploymentPhaseSpec[CandidateExecutor]）表示当前存储准备阶段登记。
            evidence（Mapping[str, Any]）表示先前保存的应用 PG 数据库 CAS 证据。
        """

        current_storage = _storage_command(
            self.context,
            self.runner,
            StorageGenerationCommand.STATUS,
        )
        active = current_storage.get("active")
        if (
            current_storage.get("phase") != "active"
            or not isinstance(active, dict)
            or current_storage.get("revision") != evidence.get("revision")
            or active.get("generation_ref") != self.context.plan["candidate"]["generation_ref"]
            or active.get("instance_ref") != self.context.plan["candidate"]["instance_ref"]
        ):
            raise self._phase_evidence_drift(phase, "候选应用 PG 数据库阶段证据发生漂移")
        backup = self._candidate_backup_policy()
        if backup["status"] == "enabled":
            backup_ref = self._candidate_backup_reference()
            verification = self._candidate_backup_verification(backup_ref)
            backup.update(
                status="verified", backup_set_ref=backup_ref,
                verification_digest=sha256_bytes(canonical_json_bytes(verification)),
            )
        if evidence.get("backup") != backup:
            raise self._phase_evidence_drift(
                phase,
                "候选 PostgreSQL 备份制品校验证据发生漂移",
            )

    def _verify_preflight(
        self,
        phase: DeploymentPhaseSpec[CandidateExecutor],
        evidence: Mapping[str, Any],
    ) -> None:
        """复核完整配置预检使用的 Compose 摘要。

        参数:
            phase（DeploymentPhaseSpec[CandidateExecutor]）表示当前配置预检阶段登记。
            evidence（Mapping[str, Any]）表示先前保存的 Compose 摘要。
        """

        compose_digest = sha256_bytes(read_entire_stable_file(self.context.candidate_layout.rendered_compose))
        if evidence.get("compose_digest") != compose_digest:
            raise self._phase_evidence_drift(phase, "预检使用的 Compose 证据发生漂移")

    def _verify_accepted(
        self,
        phase: DeploymentPhaseSpec[CandidateExecutor],
        evidence: Mapping[str, Any],
    ) -> None:
        """候选仍运行时复核 backend 验收；清理后只复核留存证据。

        参数:
            phase（DeploymentPhaseSpec[CandidateExecutor]）表示当前候选验收阶段登记。
            evidence（Mapping[str, Any]）表示先前保存的验收摘要。
        """

        cleaned = any(
            item.destroys_candidate_runtime and item.name in self.run["completed_phases"] for item in CANDIDATE_PHASES
        )
        expected_backend_image_id = self._registered_image_id(
            self.context.topology.backend.role.value,
        )
        acceptance = self.run.get("acceptance")
        tls_evidence = acceptance.get("tls_gateway") if isinstance(acceptance, dict) else None
        expected_tls_evidence = {
            "tls_identity": "verified",
            "backend_route": "verified",
            "authentication_boundary": "enforced",
            "forwarded_source_injected": False,
            "gateway_image_id_digest": sha256_bytes(
                self._registered_image_id(self.context.topology.gateway.role.value).encode("utf-8")
            ),
            "gateway_container_absent": True,
            "published_port_binding_released": True,
        }
        if tls_evidence != expected_tls_evidence:
            raise self._phase_evidence_drift(phase, "候选 TLS gateway 验收或关闭证据发生漂移")
        if not cleaned:
            runtime_acceptance = dict(acceptance) if isinstance(acceptance, dict) else {}
            runtime_acceptance.pop("tls_gateway", None)
            if (
                _candidate_runtime_evidence(
                    self.context,
                    self.runner,
                    expected_backend_image_id=expected_backend_image_id,
                )
                != runtime_acceptance
            ):
                raise self._phase_evidence_drift(phase, "候选 backend 运行证据发生漂移")
        if not isinstance(acceptance, dict) or evidence.get("acceptance_digest") != sha256_bytes(
            canonical_json_bytes(acceptance)
        ):
            raise self._phase_evidence_drift(phase, "候选 backend 验收摘要缺失或漂移")

    def _verify_self_check(
        self,
        phase: DeploymentPhaseSpec[CandidateExecutor],
        evidence: Mapping[str, Any],
    ) -> None:
        """复核镜像内自检收据及延后写入的独立候选证据文件。"""

        self_check = self.run.get("deployment_self_check")
        if not isinstance(self_check, dict) or evidence.get("self_check_digest") != sha256_bytes(
            canonical_json_bytes(self_check)
        ):
            raise self._phase_evidence_drift(phase, "候选镜像内自检摘要缺失或漂移")
        _require_candidate_phase_journal_closure(self.run)
        if phase.name not in self.run["completed_phases"]:
            raise self._phase_evidence_drift(phase, "候选镜像内自检尚未形成完成阶段")
        expected_document = _candidate_evidence_projection(self.context.plan, self.run)
        evidence_path = self.context.deployment_layout.candidate_evidence_file(str(self.context.plan["plan_id"]))
        persisted_document = load_json_file(evidence_path, label="candidate evidence")
        if evidence.get("evidence_digest") != sha256_bytes(
            canonical_json_bytes(expected_document)
        ) or canonical_json_bytes(persisted_document) != canonical_json_bytes(expected_document):
            raise self._phase_evidence_drift(phase, "候选自检后的独立证据缺失或漂移")
        cleaned = any(
            item.destroys_candidate_runtime and item.name in self.run["completed_phases"] for item in CANDIDATE_PHASES
        )
        if not cleaned:
            expected_backend_image_id = self._registered_image_id(
                self.context.topology.backend.role.value,
            )
            acceptance = self.run.get("acceptance")
            runtime_acceptance = dict(acceptance) if isinstance(acceptance, Mapping) else {}
            runtime_acceptance.pop("tls_gateway", None)
            if (
                _candidate_runtime_evidence(
                    self.context,
                    self.runner,
                    expected_backend_image_id=expected_backend_image_id,
                )
                != runtime_acceptance
            ):
                raise self._phase_evidence_drift(phase, "候选自检后的 backend 运行证据发生漂移")
            _require_candidate_preserved_production(self.context, self.runner)

    def _verify_cleaned(
        self,
        phase: DeploymentPhaseSpec[CandidateExecutor],
        evidence: Mapping[str, Any],
    ) -> None:
        """复核候选精确清理和独立验收证据文件。

        参数:
            phase（DeploymentPhaseSpec[CandidateExecutor]）表示当前候选清理阶段登记。
            evidence（Mapping[str, Any]）表示先前保存的资源消失证据。
        """

        if (
            path_entry_exists(self.context.candidate_root)
            or path_entry_exists(_candidate_abort_tombstone(self.context))
            or phase.predecessor is None
        ):
            raise self._phase_evidence_drift(phase, "候选运行目录在清理完成后重新出现")
        business_phase_evidence = self.run["phase_evidence"].get(phase.predecessor)
        expected_evidence = _candidate_evidence_document(
            self.context.plan,
            self.run,
        )
        persisted_evidence = load_json_file(
            self.context.deployment_layout.candidate_evidence_file(str(self.context.plan["plan_id"])),
            label="candidate evidence",
        )
        if (
            not isinstance(business_phase_evidence, dict)
            or business_phase_evidence.get("evidence_digest") != sha256_bytes(canonical_json_bytes(expected_evidence))
            or canonical_json_bytes(persisted_evidence) != canonical_json_bytes(expected_evidence)
            or any(
                evidence.get(key) is not True
                for key in (
                    "candidate_root_absent",
                    "candidate_tombstone_absent",
                    "project_containers_absent",
                    "project_networks_absent",
                )
            )
        ):
            raise self._phase_evidence_drift(phase, "候选验收或清理证据缺失")

    @staticmethod
    def _phase_evidence_drift(
        phase: DeploymentPhaseSpec[CandidateExecutor],
        reason: str,
    ) -> DeploymentControlError:
        """为登记阶段生成统一、无阶段名副本的漂移诊断。

        参数:
            phase（DeploymentPhaseSpec[CandidateExecutor]）表示发生漂移的唯一阶段登记。
            reason（str）表示不包含敏感值的稳定原因。

        返回:
            DeploymentControlError: 可由调用点直接抛出的统一诊断。
        """

        return control_error(
            "RUN_PHASE_EVIDENCE_DRIFT",
            phase.name,
            reason,
            "停止续跑并按该 plan 登记对象修复后重试",
        )

    def _inflight_phase(self) -> DeploymentPhaseSpec[CandidateExecutor]:
        """返回 journal 当前登记的唯一进行中候选阶段。

        返回:
            DeploymentPhaseSpec[CandidateExecutor]: 与 journal 进行中名称精确匹配的阶段。
        """

        inflight = self.run.get("inflight_phase")
        phase = next(
            (item for item in CANDIDATE_PHASES if item.name == inflight),
            None,
        )
        if phase is None:
            raise control_error(
                "RUN_JOURNAL_DRIFT",
                "inflight phase",
                "阶段实现没有绑定唯一进行中登记项",
                "修复 DeploymentPhaseSpec 调度关系",
            )
        return phase

    def _record_inflight_evidence(self, evidence: Mapping[str, Any]) -> None:
        """把结构化证据写入当前登记阶段，不由实现重复阶段名。

        参数:
            evidence（Mapping[str, Any]）表示不含 Secret 的阶段证据。
        """

        self.run["phase_evidence"][self._inflight_phase().name] = dict(evidence)

    def _phase_snapshot(self) -> None:
        """持久化 release、Profile、plan 和候选索引证据。"""

        copy_release_snapshot(self.context)
        ensure_private_directory_chain(
            self.context.release_root,
            self.context.release_layout.profile_snapshot.parent,
        )
        atomic_write(
            self.context.release_layout.profile_snapshot,
            render_env(self.context.profile),
            mode=0o600,
        )
        atomic_write(
            self.context.release_layout.resolved_environment, render_env(self.context.candidate_environment), mode=0o600
        )
        if self.context.knowledge_query_binding is not None:
            from deploy.control_plane.knowledge_query import materialize_knowledge_query

            materialize_knowledge_query(self.context.knowledge_query_binding, self.context.release_layout)
        plan_path = self.context.deployment_layout.plan_file(str(self.context.plan["plan_id"]))
        atomic_write(
            plan_path,
            canonical_json_bytes(self.context.plan) + b"\n",
            mode=0o600,
        )
        update_index(
            self.context.deployment_layout,
            plan_id=str(self.context.plan["plan_id"]),
            release_id=str(self.context.plan["release"]["release_id"]),
            candidate_ref=str(self.context.plan["release"]["candidate_ref"]),
        )
        self._record_inflight_evidence(
            {
                "plan_id": self.context.plan["plan_id"],
                "profile_digest": self.context.plan["inputs"]["profile_digest"],
            }
        )

    def _phase_host_preflight(self) -> None:
        """执行构建前宿主能力和私密文件合同预检。"""

        self._record_inflight_evidence(
            host_capability_preflight(
                self.context,
                self.runner,
            )
        )

    def _phase_materialize(self) -> None:
        """写入候选 Compose 覆盖，并登记快照阶段已冻结的环境摘要。"""

        ensure_private_directory_chain(
            self.context.deployment_layout.candidates,
            self.context.candidate_root,
        )
        ensure_private_directory_chain(
            self.context.release_root,
            self.context.release_layout.resolved_environment.parent,
        )
        atomic_write(
            self.context.candidate_layout.compose_override,
            _candidate_override(self.context),
            mode=0o600,
        )
        self._record_inflight_evidence(
            {
                "override_digest": sha256_bytes(_candidate_override(self.context)),
                "resolved_env_digest": self.context.plan["inputs"]["candidate_resolved_env_digest"],
            }
        )

    def _phase_build_image(self) -> None:
        """闭合 builder 与镜像身份，先持久化内容 ID，再运行检查并记录阶段通过证据。

        内容 ID 仅证明资源归属；运行检查失败时保留它供精确清理，重试仍须通过相同检查。

        异常:
            DeploymentControlError: 阶段与镜像规格未闭合或镜像身份校验失败时抛出。
        """

        phase = self._inflight_phase()
        role = phase.resource_role
        image_spec = deployment_image_specs_by_role().get(role) if role is not None else None
        if image_spec is None or role is None:
            raise control_error(
                "IMAGE_PHASE_CONTRACT_INVALID",
                phase.name,
                "镜像构建阶段未与权威镜像目录闭合",
                "修复 DeploymentPhaseSpec 与 DeploymentImageSpec 注册关系",
            )
        build_family_root_image_id: str | None = None
        if image_spec.build_family_root_role is not None:
            build_family_root_image_id = self._registered_image_id(image_spec.build_family_root_role)
        prebuilt = plan_package_input(self.context.plan) is not None
        ensured_project_builder = None if prebuilt else _ensure_project_builder(self.context, self.runner)
        image_ids = self.run.get("image_ids")
        existing_image_id = image_ids.get(role) if isinstance(image_ids, dict) else None
        if existing_image_id is not None:
            actual_image_id = _verified_image_id(
                self.context,
                self.runner,
                role,
                expected_build_family_root_image_id=build_family_root_image_id,
            )
            if existing_image_id != actual_image_id:
                raise control_error(
                    "CANDIDATE_IMAGE_EVIDENCE_DRIFT",
                    role,
                    "复用候选验收前登记镜像内容身份发生漂移",
                    "保持当前服务状态并从同一 plan 重新构建候选镜像",
                )
            image_id = actual_image_id
        else:
            if prebuilt:
                image_id = _load_prebuilt_image(self.context, self.runner, role,
                                               build_family_root_image_id=build_family_root_image_id)
            else:
                _build_image(
                    self.context, self.runner, role,
                    build_family_root_image_id=build_family_root_image_id,
                    ensured_project_builder=ensured_project_builder,
                )
                image_id = _verified_image_id(
                    self.context, self.runner, role,
                    expected_build_family_root_image_id=build_family_root_image_id,
                )
            self.run["image_ids"][role] = image_id
            self._persist()
        _verify_runtime_module_imports(
            self.context.release_root,
            image_role=role,
            image_reference=image_id,
            runner=self.runner,
            temporary_owner=self.temporary_owner,
        )
        self._record_inflight_evidence({"image_id": image_id, "reused": existing_image_id is not None})

    def _rollback_materialization(self) -> None:
        """先关闭已登记的外部数据库材料，再清理尚未完成物化的候选目录。"""

        self._freeze_postgres_cleanup()
        retire_postgres(self.context, _registered_postgres_cleanup(self.context), self.runner)
        if path_entry_exists(self.context.candidate_root):
            safe_remove_tree(
                self.context.candidate_root,
                self.context.deployment_layout.candidates,
            )

    def _rollback_cleanup(self) -> None:
        """失败或中断时精确清理候选对象，不伪造完成阶段证据。"""

        self._freeze_postgres_cleanup()
        _cleanup_candidate(self.context, self.runner)

    def _freeze_postgres_cleanup(self) -> None:
        """任何候选清理前将独占数据库清单写入 journal，失败后不重新发现扩大范围。"""
        if self.run.get("candidate_postgres_cleanup") is None:
            scope = prepare_postgres_cleanup(self.context, self.runner)
            if scope is not None:
                self.run["candidate_postgres_cleanup"] = scope
                self._persist()

    def _phase_prepare_storage(self) -> None:
        """初始化候选应用 PostgreSQL；备份启用时创建并校验全量制品，否则登记关闭状态。"""

        _initialize_candidate_storage(self.context, self.runner, temporary_owner=self.temporary_owner)
        active = _prepare_candidate_storage(self.context, self.runner)
        backup = self._candidate_backup_policy()
        if backup["status"] == "enabled":
            backup_ref = self._candidate_backup_reference()
            _storage_command(
                self.context,
                self.runner,
                PostgresBackupCommand.CREATE,
                "--backup-set-ref",
                backup_ref,
            )
            verification = self._candidate_backup_verification(backup_ref)
            backup.update(
                status="verified", backup_set_ref=backup_ref,
                verification_digest=sha256_bytes(canonical_json_bytes(verification)),
            )
        self._record_inflight_evidence(
            {
                "revision": active["revision"],
                "backup": backup,
            }
        )

    def _phase_preflight(self) -> None:
        """运行完整配置、Compose、Schema 与存储预检。"""

        compose_digest = _render_and_preflight(self.context, self.runner, temporary_owner=self.temporary_owner)
        self._record_inflight_evidence({"compose_digest": compose_digest})

    def _phase_accept(self) -> None:
        """验收 backend 后经生产 TLS 候选 gateway 验证认证边界，并立即关闭入口。"""

        expected_backend_image_id = self._registered_image_id(
            self.context.topology.backend.role.value,
        )
        self.run["acceptance"] = _start_and_accept_candidate(
            self.context,
            self.runner,
            expected_backend_image_id=expected_backend_image_id,
        )
        tls_evidence = _run_candidate_tls_boundary_probe(
            self.context,
            self.runner,
            expected_gateway_image_id=self._registered_image_id(
                self.context.topology.gateway.role.value,
            ),
            operations_image_id=self._registered_image_id("operations"),
            temporary_owner=self.temporary_owner,
        )
        self.run["acceptance"]["tls_gateway"] = tls_evidence
        _require_candidate_preserved_production(self.context, self.runner)
        self.run["production_baseline_unchanged"] = True
        self._record_inflight_evidence(
            {
                "acceptance_digest": sha256_bytes(canonical_json_bytes(self.run["acceptance"])),
            }
        )

    def _phase_self_check(self) -> None:
        """连接候选 PostgreSQL 并以固定样本运行镜像内业务自检，随后原子保存候选证据。"""

        _require_candidate_preserved_production(self.context, self.runner)
        expected_backend_image_id = self._registered_image_id(
            self.context.topology.backend.role.value,
        )
        self.run["deployment_self_check"] = _run_candidate_self_check(
            self.context,
            self.runner,
            backend_image_id=expected_backend_image_id,
        )
        _require_candidate_preserved_production(self.context, self.runner)
        self.run["production_baseline_unchanged"] = True
        evidence_document = _candidate_self_check_evidence_document(
            self.context.plan,
            self.run,
        )
        evidence_path = self.context.deployment_layout.candidate_evidence_file(str(self.context.plan["plan_id"]))
        ensure_private_directory_chain(
            self.context.deployment_layout.evidence,
            evidence_path.parent,
        )
        atomic_write(
            evidence_path,
            canonical_json_bytes(evidence_document) + b"\n",
            mode=0o600,
        )
        self._record_inflight_evidence(
            {
                "self_check_digest": sha256_bytes(canonical_json_bytes(self.run["deployment_self_check"])),
                "evidence_digest": sha256_bytes(canonical_json_bytes(evidence_document)),
            }
        )

    def _phase_cleanup(self) -> None:
        """精确删除候选运行对象并保存缺失证明。"""

        self.temporary_owner.recover(self.runner)
        self._freeze_postgres_cleanup()
        self._record_inflight_evidence(_cleanup_candidate(self.context, self.runner))


def execute_candidate(
    *,
    profile_path: Path,
    source_root: Path,
    runner: CommandRunner,
    planned_context: DeploymentPlanContext,
    confirmation_prefix: str,
    confirmation: str | None = None,
    require_confirmation: bool = True,
) -> Mapping[str, Any]:
    """确认、锁内复核并执行 production-target 隔离候选。

    参数:
        profile_path（Path）表示稀疏生产 Profile 路径。
        source_root（Path）表示 root 独占的待发布源码快照。
        runner（CommandRunner）表示全部受控外部查询与候选命令的边界。
        planned_context（DeploymentPlanContext）表示调用方在确认前解析的新计划或原登记计划。确认后
            新计划重采输入，原计划只复核自身冻结材料，两者均在锁内比较。
        confirmation_prefix（str）表示命令合同登记的候选确认职责前缀。
        confirmation（str | None）表示上层提供的精确确认词；独立候选执行要求与计划匹配。
        require_confirmation（bool）表示低层机器入口是否要求独立 candidate 确认；高层 ``deploy`` 在
            已确认交互终端后设为假，并只在正式切换前请求一次 PROMOTE 确认。

    返回:
        Mapping[str, Any]: 隔离候选、自检与发布前生产基线均验证通过的候选 journal。

    异常:
        DeploymentControlError: 宿主权限、确认、计划复核或任一候选阶段失败时抛出。
    """

    if type(require_confirmation) is not bool:
        raise TypeError("候选确认策略必须是布尔值")
    if require_confirmation:
        require_confirmation_prefix(
            confirmation_prefix,
            expected=CANDIDATE_CONFIRMATION_PREFIX,
        )
        require_confirmation_text(confirmation)
    elif confirmation is not None:
        raise control_error(
            "CANDIDATE_CONFIRMATION_CONTRACT_INVALID",
            "candidate confirmation",
            "高层 deploy 候选阶段不得混入独立确认值",
            "只在正式切换前提供 PROMOTE 确认",
        )
    registered_resume = False
    plan_id = str(planned_context.plan["plan_id"])
    if (
        path_entry_exists(planned_context.deployment_layout.deployment_index_file)
        and plan_id in load_deployment_index(planned_context.deployment_layout)["deployments"]
    ):
        registered_plan, _layout, registered_run = load_registered_run(
            planned_context.deployment_layout.plan_file(plan_id),
        )
        if (
            canonical_json_bytes(registered_plan) != canonical_json_bytes(planned_context.plan)
            or not DeploymentRunStatus(registered_run["status"]).allows_candidate_revalidation
        ):
            raise control_error(
                "CANDIDATE_RUN_STATE_INVALID",
                "candidate recovery",
                "预览的登记计划或候选状态已变化",
                "使用原事务入口核对 plan 与 run",
            )
        registered_resume = True
    if not registered_resume and (
        planned_context.profile_path != profile_path
        or planned_context.source_root != source_root
        or planned_context.plan.get("mode") != "candidate"
    ):
        raise control_error(
            "PLAN_CONTEXT_IDENTITY_DRIFT",
            "candidate",
            "调用方展示的候选计划不属于本次源码或 Profile",
            "保持当前服务状态并从同一源码与 Profile 重新生成发布摘要",
        )
    _require_candidate_preserved_production(planned_context, runner)
    if require_confirmation:
        expected = confirmation_word(
            prefix=confirmation_prefix,
            plan_id=planned_context.plan.get("plan_id"),
        )
        verify_confirmation(expected, confirmation)
    ensure_control_layout(planned_context.deployment_layout)
    with deployment_lock(planned_context.deployment_layout):
        if registered_resume:
            registered_plan, registered_layout, _ = load_registered_run(
                planned_context.deployment_layout.plan_file(str(planned_context.plan["plan_id"])),
            )
            verified = _registered_candidate_context(
                registered_plan,
                registered_layout,
            )
        else:
            verified = build_plan(
                profile_path=profile_path,
                source_root=source_root,
                mode="candidate",
                runner=runner,
                package_input=planned_context.plan.get("schema") == PACKAGE_PLAN_SCHEMA,
            )
        if canonical_json_bytes(planned_context.plan) != canonical_json_bytes(verified.plan):
            raise control_error(
                "PLAN_INPUT_DRIFT",
                "candidate",
                "确认前后部署输入发生漂移",
                "检查源码、Profile、网络和活动状态后重新确认",
            )
        _require_candidate_preserved_production(verified, runner)
        require_profile_protected_instances(verified.profile, knowledge_binding=verified.knowledge_query_binding,
                                            plan=verified.plan)
        return CandidateExecutor(verified, runner).execute()


def _candidate_abort_can_start(
    plan: Mapping[str, Any],
    run: Mapping[str, Any],
) -> bool:
    """仅允许取消候选或尚未确认且没有正式副作用的 readiness 尝试。"""

    status = run.get("status")
    if plan.get("schema") not in SUPPORTED_PLAN_SCHEMAS:
        return False
    allowed_statuses = {
        DeploymentRunStatus.RUNNING.value,
        DeploymentRunStatus.FAILED.value,
        DeploymentRunStatus.FAILED_CANDIDATE_CLEANED.value,
        DeploymentRunStatus.CANDIDATE_CLEANUP_FAILED.value,
        DeploymentRunStatus.CANDIDATE_PASSED.value,
    }
    try:
        attempt = validated_promotion_attempt(run.get("promotion_attempt"))
    except DeploymentControlError:
        return False
    # readiness 先登记尝试身份，但确认和任何正式 mutation 尚未发生时仍可精确取消候选。
    if attempt is not None and (status != DeploymentRunStatus.CANDIDATE_PASSED.value or attempt["sequence"] != 1):
        return False
    return (
        status in allowed_statuses
        and run.get("promotion_confirmation") is None
        and promotion_untouched(run)
        and run.get("install_storage_intent") is None
        and run.get("install_storage_binding") is None
        and run.get("install_network") is None
        and run.get("install_commit_point") is None
        and run.get("install_inverse_completed") is None
        and run.get("new_backend") is None
        and run.get("new_gateway") is None
        and run.get("promoted_at") is None
    )


def _candidate_abort_initial_scope(
    context: DeploymentPlanContext,
    run: Mapping[str, Any],
    runner: CommandRunner,
) -> dict[str, object]:
    """冻结候选删除范围；已清理 candidate 使用不可扩张的缺席哨兵。"""

    try:
        absence = _candidate_cleanup_absence_evidence(context, runner)
    except DeploymentControlError:
        completed = run.get("completed_phases")
        inflight = run.get("inflight_phase")
        storage_phase_index = next(
            index for index, phase in enumerate(CANDIDATE_PHASES) if phase.name == "storage_prepared"
        )
        completed_names = completed if isinstance(completed, list) else []
        reached_storage = "storage_prepared" in completed_names
        if isinstance(inflight, str):
            inflight_index = next(
                (index for index, phase in enumerate(CANDIDATE_PHASES) if phase.name == inflight),
                -1,
            )
            reached_storage = reached_storage or inflight_index >= storage_phase_index
        return _candidate_cleanup_scope_evidence(
            context,
            run,
            runner,
            require_storage=reached_storage,
        )
    scope: dict[str, object] = {
        "schema": "lyraflockDeploymentCandidateAbsentScope/v1",
        "candidate_absent": True,
        "absence_sha256": sha256_bytes(canonical_json_bytes(absence)),
    }
    scope["identity_sha256"] = sha256_bytes(canonical_json_bytes(scope))
    return scope


def abort_candidate(
    plan_path: Path,
    *,
    runner: CommandRunner,
    confirmation_prefix: str,
    confirmation: str | None = None,
) -> Mapping[str, Any]:
    """显式取消尚未进入正式发布的当前候选，或恢复同一清理 intent。

    参数:
        plan_path（Path）表示登记当前 candidate plan 的规范绝对路径。
        runner（CommandRunner）表示候选资源身份复核和精确清理共用的外部命令边界。
        confirmation_prefix（str）表示调用入口冻结的候选取消确认前缀。
        confirmation（str | None）表示与 plan ID 精确绑定的操作者确认词。

    返回:
        Mapping[str, Any]: 状态为 ``cancelled_candidate_cleaned`` 的 run journal。

    异常:
        DeploymentControlError: 候选已进入正式发布、确认或资源归属不成立、清理无法证明时抛出。
    """

    require_confirmation_prefix(
        confirmation_prefix,
        expected=CANDIDATE_ABORT_CONFIRMATION_PREFIX,
    )
    require_confirmation_text(confirmation)
    plan, layout, run = load_registered_run(plan_path)
    run_status = run.get("status")
    resumable_abort = run_status == DeploymentRunStatus.CANDIDATE_CLEANUP_FAILED.value and isinstance(
        run.get("candidate_abort"), Mapping
    )
    if plan.get("mode") != "candidate" or (not _candidate_abort_can_start(plan, run) and not resumable_abort):
        raise control_error(
            "CANDIDATE_ABORT_STATE_INVALID",
            "deployment run",
            "只有未进入正式发布的当前 candidate 或同一 abort intent 可以取消",
            "保持对象不动并查询原 plan 状态",
        )
    expected = confirmation_word(
        prefix=confirmation_prefix,
        plan_id=plan.get("plan_id"),
    )
    verify_confirmation(expected, confirmation)
    ensure_control_layout(layout)
    with deployment_lock(layout):
        locked_plan, locked_layout, locked_run = load_registered_run(plan_path)
        locked_status = locked_run.get("status")
        locked_abort = locked_run.get("candidate_abort")
        if (
            locked_layout.root != layout.root
            or canonical_json_bytes(locked_plan) != canonical_json_bytes(plan)
            or (
                not _candidate_abort_can_start(locked_plan, locked_run)
                and not (
                    locked_status == DeploymentRunStatus.CANDIDATE_CLEANUP_FAILED.value
                    and isinstance(locked_abort, Mapping)
                )
            )
        ):
            raise control_error(
                "CANDIDATE_ABORT_STATE_DRIFT",
                "deployment run",
                "确认前后 candidate plan 或可取消状态发生变化",
                "零删除并重新读取登记状态",
            )
        restore_environment = locked_run.get("promotion_attempt") is not None and _candidate_abort_can_start(
            locked_plan, locked_run
        )
        context = _registered_candidate_context(
            locked_plan,
            locked_layout,
            allow_production_projection=restore_environment,
        )
        mutable_run = dict(locked_run)
        run_path = layout.run_file(str(plan["plan_id"]))
        TemporaryContainerOwner(
            mutable_run,
            lambda: persist_run_document(run_path, mutable_run),
        ).recover(runner)
        if restore_environment:
            _restore_candidate_environment(
                context.release_layout.resolved_environment,
                locked_plan["inputs"],
                context.candidate_environment,
            )
        if not isinstance(locked_abort, Mapping):
            _require_candidate_preserved_production(context, runner)
            scope = _candidate_abort_initial_scope(context, locked_run, runner)
            abort_document: dict[str, object] = {
                "schema": _CANDIDATE_ABORT_SCHEMA,
                "plan_id": plan["plan_id"],
                "status": "cleaning",
                "scope": scope,
                "scope_sha256": sha256_bytes(canonical_json_bytes(scope)),
                "started_at": utc_now(),
            }
            mutable_run["status"] = DeploymentRunStatus.CANDIDATE_CLEANUP_FAILED.value
            mutable_run["candidate_abort"] = abort_document
            if scope.get("postgres_cleanup") is not None:
                mutable_run["candidate_postgres_cleanup"] = scope["postgres_cleanup"]
            persist_run_document(run_path, mutable_run)
        else:
            recovered_scope = locked_abort.get("scope")
            if (
                locked_abort.get("schema") != _CANDIDATE_ABORT_SCHEMA
                or locked_abort.get("plan_id") != plan["plan_id"]
                or locked_abort.get("status") not in {"cleaning", "cleanup_failed", "cleaned"}
                or not isinstance(recovered_scope, Mapping)
                or locked_abort.get("scope_sha256") != sha256_bytes(canonical_json_bytes(recovered_scope))
            ):
                raise control_error(
                    "CANDIDATE_ABORT_INTENT_INVALID",
                    "candidate abort",
                    "清理失败事务的 plan、范围摘要或状态不闭合",
                    "零删除并核对原始 run journal",
                )
            scope = dict(recovered_scope)
            abort_document = copy.deepcopy(dict(locked_abort))

        cleanup: dict[str, bool] | None = None
        try:
            try:
                cleanup = _candidate_cleanup_absence_evidence(context, runner)
            except DeploymentControlError as absence_error:
                current_scope = _candidate_cleanup_scope_evidence(
                    context,
                    mutable_run,
                    runner,
                    require_storage=False,
                )
                if not _candidate_cleanup_scope_is_subset(current_scope, scope):
                    raise control_error(
                        "CANDIDATE_CLEANUP_SCOPE_INVALID",
                        "candidate abort recovery",
                        "剩余候选对象不是写前冻结清理范围的可证明子集",
                        "零删除并人工核对完整对象身份",
                        human_locations=diagnostic_locations(absence_error),
                    ) from absence_error
                cleanup = _cleanup_candidate(context, runner, frozen_scope=scope)
            abort_document["status"] = "cleaned"
            abort_document["cleanup"] = cleanup
            abort_document["cleaned_at"] = utc_now()
            mutable_run["candidate_abort"] = abort_document
            mutable_run["status"] = DeploymentRunStatus.CANDIDATE_CLEANUP_FAILED.value
            persist_run_document(run_path, mutable_run)

            _require_candidate_preserved_production(context, runner)
            mutable_run["status"] = DeploymentRunStatus.CANCELLED_CANDIDATE_CLEANED.value
            mutable_run["inflight_phase"] = None
            mutable_run["completed_phases"] = [
                phase.name
                for phase in CANDIDATE_PHASES
                if phase.candidate_lifetime is CandidatePhaseLifetime.PLAN_INVARIANT
                and phase.name in locked_run.get("completed_phases", ())
            ]
            evidence = locked_run.get("phase_evidence")
            mutable_run["phase_evidence"] = {
                name: copy.deepcopy(value)
                for name, value in (evidence.items() if isinstance(evidence, Mapping) else ())
                if name in mutable_run["completed_phases"]
            }
            mutable_run["acceptance"] = None
            mutable_run.pop("production_baseline_unchanged", None)
            abort_document["status"] = "completed"
            abort_document["completed_at"] = utc_now()
            mutable_run["candidate_abort"] = abort_document
            persist_run_document(run_path, mutable_run)
            return mutable_run
        except BaseException as exc:
            mutable_run["status"] = DeploymentRunStatus.CANDIDATE_CLEANUP_FAILED.value
            if cleanup is None:
                abort_document["status"] = "cleanup_failed"
            else:
                abort_document["status"] = "cleaned"
                abort_document.pop("completed_at", None)
            abort_document["last_failure_at"] = utc_now()
            mutable_run["candidate_abort"] = abort_document
            journal_error: BaseException | None = None
            try:
                persist_run_document(run_path, mutable_run)
            except BaseException as persist_error:
                journal_error = persist_error
            diagnostics = [
                Diagnostic(
                    "CANDIDATE_CLEANUP_FAILED",
                    "candidate abort",
                    "候选取消未能闭合清理、资源缺失证明或最终 journal",
                    "保持当前服务状态并从同一 plan 重试 candidate-abort",
                )
            ]
            if journal_error is not None:
                diagnostics.append(
                    Diagnostic(
                        "CANDIDATE_CLEANUP_JOURNAL_FAILED",
                        "deployment run",
                        "候选取消失败状态无法原子持久化",
                        "保留现有对象与 journal，修复控制目录后从同一 plan 恢复",
                    )
                )
            location_sources = (exc,) if journal_error is None else (exc, journal_error)
            raise DeploymentControlError(
                *diagnostics,
                human_locations=diagnostic_locations(*location_sources),
            ) from exc


def _registered_candidate_context(
    plan: Mapping[str, Any],
    layout: DeploymentLayout,
    *,
    allow_production_projection: bool = False,
) -> DeploymentPlanContext:
    """只从当前 plan、release 快照和候选材料重建验证上下文。

    默认要求登记环境仍是冻结的候选投影。调用方验证恢复状态资格后，可允许从冻结的正式投影
    只读重建候选值；两份摘要都必须与 plan 一致，实际环境写入由持锁执行入口负责。
    """

    if plan.get("schema") not in SUPPORTED_PLAN_SCHEMAS or plan.get("mode") != "candidate":
        raise control_error(
            "CANDIDATE_CLEANUP_PLAN_REQUIRED",
            "deployment plan",
            "候选清理只接受当前 candidate plan",
            "使用当前控制面生成并登记 candidate plan",
        )
    release = plan.get("release")
    candidate = plan.get("candidate")
    inputs = plan.get("inputs")
    if not isinstance(release, Mapping) or not isinstance(candidate, Mapping) or not isinstance(inputs, Mapping):
        raise control_error(
            "PLAN_REGISTRATION_INVALID",
            "candidate plan",
            "登记 candidate plan 缺少 release、candidate 或输入闭集",
            "使用未修改的登记 plan",
        )
    release_root = registered_release_root(plan, layout)
    verify_registered_release(plan, release_root)
    release_layout = layout.release_layout(str(release["release_id"]))
    manifest = load_json_file(release_layout.snapshot_manifest, label="release snapshot")
    files = manifest.get("files")
    if not isinstance(files, Mapping) or not all(isinstance(name, str) for name in files):
        raise control_error(
            "RELEASE_SNAPSHOT_DRIFT",
            "release snapshot",
            "登记 release 缺少可重建候选上下文的文件闭集",
            "保持当前服务状态并核对原始 release 快照",
        )
    profile_path = release_layout.profile_snapshot
    policy = load_release_runtime_policy(release_root)
    topology = load_topology(release_root)
    profile = load_profile(profile_path, profile_contract(release_root))
    edge_identity = require_plan_edge_public_identity(
        profile=profile,
        plan=plan,
        require_host_contract=True,
    )
    candidate_ref = release.get("candidate_ref")
    slot = candidate.get("network_slot")
    project_name = candidate.get("project_name")
    if (
        not isinstance(candidate_ref, str)
        or _SAFE_REF_PATTERN.fullmatch(candidate_ref) is None
        or type(slot) is not int
        or not isinstance(project_name, str)
        or project_name != DEPLOYMENT_PROJECT_NAME_POLICY.candidate_from_ref(candidate_ref)
    ):
        raise control_error(
            "CANDIDATE_NETWORK_REGISTRATION_INVALID",
            "candidate identity",
            "登记候选引用、项目名或网络槽位无法重建",
            "保持候选不动并核对原始 plan",
        )
    subnets = tuple(topology.candidate_network.pool.subnets(new_prefix=topology.candidate_network.subnet_prefix))
    if not 0 <= slot < len(subnets):
        raise control_error(
            "CANDIDATE_NETWORK_REGISTRATION_INVALID",
            "candidate network",
            "登记候选网络槽位超出 release 拓扑",
            "保持候选不动并恢复原始拓扑",
        )
    candidate_topology = topology.for_candidate(subnets[slot])
    candidate_environment = parse_env_file(
        release_layout.resolved_environment,
        label="candidate resolved env",
    )
    environment_digest = sha256_bytes(render_env(candidate_environment))
    if (
        allow_production_projection
        and environment_digest == inputs.get("production_resolved_env_digest")
        and environment_digest != inputs.get("candidate_resolved_env_digest")
    ):
        source, build = plan.get("source"), plan.get("build")
        if not isinstance(source, Mapping) or not isinstance(build, Mapping):
            raise control_error(
                "CANDIDATE_CLEANUP_PLAN_REQUIRED", "candidate plan", "候选计划缺少冻结的源码或构建身份",
                "保持候选不动并核对原始 plan",
            )
        try:
            restored = resolve_environment(
                profile=profile,
                source_root=release_root,
                contract=profile_contract(release_root),
                policy=policy,
                commit=source["commit"],
                build_time=build["build_time"],
                recipe_digest=build["recipe_digest"],
                image_tag=build["image_tag"],
                project_name=project_name,
                instance_root=layout.candidate_layout(candidate_ref).instance_root,
                storage_generation=candidate["generation_ref"],
                topology=candidate_topology,
                candidate_policy=topology.candidate_network,
                candidate_allocation=topology.candidate_network.resolve(subnets[slot]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise control_error(
                "CANDIDATE_CLEANUP_PLAN_REQUIRED", "candidate plan", "候选计划无法重建冻结环境",
                "保持候选不动并核对原始 plan",
            ) from exc
        candidate_environment = restored
        environment_digest = sha256_bytes(render_env(candidate_environment))
    if environment_digest != inputs.get("candidate_resolved_env_digest"):
        raise control_error(
            "RELEASE_ENVIRONMENT_DRIFT",
            "candidate resolved env",
            "登记候选环境不再匹配 plan 冻结摘要",
            "保持当前服务状态并恢复原始候选环境",
        )
    return DeploymentPlanContext(
        plan=plan,
        profile=profile,
        profile_path=profile_path,
        source_root=release_root,
        tracked_files=tuple(files),
        deployment_layout=layout,
        release_layout=release_layout,
        candidate_layout=layout.candidate_layout(candidate_ref),
        candidate_topology=candidate_topology,
        candidate_environment=candidate_environment,
        production_environment=None,
        edge_public_identity_ipv4s=edge_identity.public_ipv4s,
        runtime_policy=policy,
        topology=topology,
        instance_binding=load_json_file(release_layout.instance_binding, label="instance binding"),
        knowledge_query_binding=load_json_file(release_layout.knowledge_query_binding, label="knowledge query binding"),
    )


def _restore_candidate_environment(
    path: Path, inputs: Mapping[str, Any], candidate_environment: Mapping[str, str]
) -> None:
    """按冻结摘要幂等恢复候选环境，拒绝任意投影漂移。"""

    candidate_bytes = render_env(candidate_environment)
    candidate_digest = sha256_bytes(candidate_bytes)
    actual_digest = sha256_bytes(read_entire_stable_file(path))
    if (
        candidate_digest != inputs.get("candidate_resolved_env_digest")
        or actual_digest not in (candidate_digest, inputs.get("production_resolved_env_digest"))
    ):
        raise control_error(
            "RELEASE_ENVIRONMENT_DRIFT", "candidate resolved env", "待恢复的正式或候选环境不匹配冻结摘要",
            "保持候选不动并核对原始 plan 与环境文件",
        )
    if actual_digest != candidate_digest:
        atomic_write(path, candidate_bytes, mode=0o600)


def _verify_persisted_candidate_evidence(
    plan: Mapping[str, Any],
    layout: DeploymentLayout,
    run: Mapping[str, Any],
) -> None:
    """正式发布及恢复入口复核候选验收文件与 run journal 的完整等价性。

    参数:
        plan（Mapping[str, Any]）表示候选身份、网络槽位和 release 身份的登记计划。
        layout（DeploymentLayout）表示独立候选证据的唯一规范路径。
        run（Mapping[str, Any]）表示镜像 ID 与验收结果的候选 journal。

    异常:
        DeploymentControlError: plan/run 闭集不完整或持久证据逐字节语义不等价时抛出。
    """

    plan_id = plan.get("plan_id")
    if not isinstance(plan_id, str):
        raise control_error(
            "CANDIDATE_EVIDENCE_INVALID",
            "candidate evidence",
            "plan 或 run 缺少候选验收闭集",
            "核对原 plan/run 身份及其独立持久化的候选验收证据",
        )
    expected = _candidate_evidence_document(plan, run)
    persisted = load_json_file(
        layout.candidate_evidence_file(plan_id),
        label="candidate evidence",
    )
    if canonical_json_bytes(persisted) != canonical_json_bytes(expected):
        raise control_error(
            "CANDIDATE_EVIDENCE_DRIFT",
            "candidate evidence",
            "持久候选验收证据与 plan/run 不一致",
            "核对原 plan/run 身份及其独立持久化的候选验收证据",
        )


CANDIDATE_PHASES: Final[tuple[DeploymentPhaseSpec[CandidateExecutor], ...]] = linear_phase_registry(
    DeploymentPhaseSpec(
        name="release_snapshotted",
        action=CandidateExecutor._phase_snapshot,
        resume_verifier=CandidateExecutor._verify_snapshot,
        candidate_lifetime=CandidatePhaseLifetime.PLAN_INVARIANT,
    ),
    DeploymentPhaseSpec(
        name="host_preflight_passed",
        action=CandidateExecutor._phase_host_preflight,
        resume_verifier=CandidateExecutor._verify_host_preflight,
        candidate_lifetime=CandidatePhaseLifetime.PLAN_INVARIANT,
    ),
    DeploymentPhaseSpec(
        name="candidate_materialized",
        action=CandidateExecutor._phase_materialize,
        rollback=CandidateExecutor._rollback_materialization,
        resume_verifier=CandidateExecutor._verify_materialized,
        resume_verification_domain=DeploymentResumeVerificationDomain.CANDIDATE_RUNTIME,
        candidate_lifetime=CandidatePhaseLifetime.VALIDATION_ATTEMPT,
    ),
    DeploymentPhaseSpec(
        name="backend_built",
        action=CandidateExecutor._phase_build_image,
        rollback=CandidateExecutor._rollback_cleanup,
        resume_verifier=CandidateExecutor._verify_built_image,
        resource_role="backend",
        candidate_lifetime=CandidatePhaseLifetime.PLAN_IMAGE,
    ),
    DeploymentPhaseSpec(
        name="operations_built",
        action=CandidateExecutor._phase_build_image,
        rollback=CandidateExecutor._rollback_cleanup,
        resume_verifier=CandidateExecutor._verify_built_image,
        resource_role="operations",
        candidate_lifetime=CandidatePhaseLifetime.PLAN_IMAGE,
    ),
    DeploymentPhaseSpec(
        name="storage_prepared",
        action=CandidateExecutor._phase_prepare_storage,
        rollback=CandidateExecutor._rollback_cleanup,
        resume_verifier=CandidateExecutor._verify_storage,
        resume_verification_domain=DeploymentResumeVerificationDomain.CANDIDATE_RUNTIME,
        candidate_lifetime=CandidatePhaseLifetime.VALIDATION_ATTEMPT,
    ),
    DeploymentPhaseSpec(
        name="configuration_preflight_passed",
        action=CandidateExecutor._phase_preflight,
        rollback=CandidateExecutor._rollback_cleanup,
        resume_verifier=CandidateExecutor._verify_preflight,
        resume_verification_domain=DeploymentResumeVerificationDomain.CANDIDATE_RUNTIME,
        candidate_lifetime=CandidatePhaseLifetime.VALIDATION_ATTEMPT,
    ),
    DeploymentPhaseSpec(
        name="gateway_built",
        action=CandidateExecutor._phase_build_image,
        rollback=CandidateExecutor._rollback_cleanup,
        resume_verifier=CandidateExecutor._verify_built_image,
        resource_role="gateway",
        candidate_lifetime=CandidatePhaseLifetime.PLAN_IMAGE,
    ),
    DeploymentPhaseSpec(
        name="candidate_accepted",
        action=CandidateExecutor._phase_accept,
        rollback=CandidateExecutor._rollback_cleanup,
        resume_verifier=CandidateExecutor._verify_accepted,
        resume_verification_domain=DeploymentResumeVerificationDomain.CANDIDATE_RUNTIME,
        candidate_lifetime=CandidatePhaseLifetime.VALIDATION_ATTEMPT,
    ),
    DeploymentPhaseSpec(
        name="candidate_self_checked",
        action=CandidateExecutor._phase_self_check,
        rollback=CandidateExecutor._rollback_cleanup,
        resume_verifier=CandidateExecutor._verify_self_check,
        resume_verification_domain=DeploymentResumeVerificationDomain.CANDIDATE_RUNTIME,
        candidate_lifetime=CandidatePhaseLifetime.VALIDATION_ATTEMPT,
    ),
    DeploymentPhaseSpec(
        name="candidate_cleaned",
        action=CandidateExecutor._phase_cleanup,
        resume_verifier=CandidateExecutor._verify_cleaned,
        resume_verification_domain=DeploymentResumeVerificationDomain.CANDIDATE_RUNTIME,
        destroys_candidate_runtime=True,
        candidate_lifetime=CandidatePhaseLifetime.VALIDATION_ATTEMPT,
    ),
)


def _require_candidate_phase_journal_closure(
    run: Mapping[str, Any],
    *,
    require_terminal: bool = False,
) -> None:
    """在执行或消费候选证据前闭合阶段、证据与镜像身份。

    参数:
        run（Mapping[str, Any]）表示待恢复或待消费的候选 journal。
        require_terminal（bool）表示是否要求完整候选阶段、全部登记镜像职责和临时容器清理完成。

    异常:
        DeploymentControlError: 阶段、证据、镜像职责或临时容器归属不闭合时抛出。
    """

    pending_container_id = pending_temporary_container_id(run)
    progress = phase_progress(run, CANDIDATE_PHASES, promotion=False)
    image_ids = run.get("image_ids")
    if not isinstance(image_ids, dict):
        raise control_error("RUN_JOURNAL_DRIFT", "candidate journal", "候选镜像身份结构非法",
                            "停止续跑并核对原始 run journal")
    image_specs = deployment_image_specs_by_role()
    if any(
        role not in image_specs or not isinstance(image_id, str) or DOCKER_IMAGE_ID_PATTERN.fullmatch(image_id) is None
        for role, image_id in image_ids.items()
    ):
        raise control_error(
            "RUN_JOURNAL_DRIFT",
            "candidate image ids",
            "候选镜像身份包含未知职责或非规范 Docker 内容 ID",
            "停止续跑并核对原始 run journal",
        )
    cacheable_image_roles = {
        phase.resource_role
        for phase in CANDIDATE_PHASES
        if (phase.resource_role is not None and phase.candidate_lifetime is CandidatePhaseLifetime.PLAN_IMAGE)
    }
    if not set(image_ids) <= cacheable_image_roles:
        raise control_error(
            "RUN_JOURNAL_DRIFT",
            "candidate image ids",
            "候选镜像身份包含不属于 plan 级可复核镜像阶段的职责",
            "停止续跑并核对镜像阶段登记与原始 run journal",
        )
    if require_terminal and (
        len(progress.completed) != len(CANDIDATE_PHASES)
        or progress.inflight is not None
        or set(image_ids) != set(image_specs)
        or pending_container_id is not None
    ):
        raise control_error(
            "RUN_JOURNAL_DRIFT",
            "candidate terminal journal",
            "候选通过状态未闭合完整阶段、证据、镜像职责及临时容器清理",
            "保持当前服务状态并重新完成当前候选验收",
        )
