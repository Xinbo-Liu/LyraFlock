"""查询已登记发布的容器、入口、网络和服务状态，核对实测证据。"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_contracts.deployment.configuration import (
    deployment_input_specs_by_derived_value_kind,
)
from agent_contracts.deployment.container import (
    DeploymentServiceRole,
)
from agent_contracts.deployment.instance import (
    DEPLOYMENT_INSTANCE_LABEL,
)
from agent_contracts.deployment.layout import (
    DeploymentReleaseLayout,
)
from agent_contracts.deployment.release import (
    DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS,
)
from agent_contracts.foundation.enumeration import parse_str_enum
from agent_contracts.runtime_topology import (
    RuntimeServiceEndpoint,
    RuntimeServiceRole,
    RuntimeTopologyProjection,
)
from deploy.control_plane.contracts import (
    _SAFE_REF_PATTERN,
    CommandExecutionPolicy,
    CommandRunner,
    CompletedCommand,
    _StableContainerStatus,
)
from deploy.control_plane.diagnostics import (
    control_error,
)
from deploy.control_plane.instance import load_release_instance_binding
from deploy.control_plane.local_io import (
    SHA256_HEX_PATTERN,
    output_identifiers,
    parse_env_file,
    read_entire_stable_file,
    single_inspect_document,
)
from deploy.control_plane.planning import (
    COMPOSE_NETWORK_LABEL,
    COMPOSE_PROJECT_LABEL,
    COMPOSE_SERVICE_LABEL,
    DOCKER_IMAGE_ID_PATTERN,
    edge_unit_names,
    load_release_runtime_policy,
    load_release_topology,
)
from deploy.edge_probe_control import (
    EdgeProbeError,
    EdgeProbeFailureKind,
    EdgeProbeRequest,
    run_tls_edge_probe,
)
from deploy.temporary_container import TemporaryContainerOwner, run_temporary_container
from scripts.operations.edge_security.runtime import (
    EdgeRuntimePolicyDocument,
    ProductionEdgeExposure,
    ProductionEdgeExposureError,
    host_mutation_lock,
)


def probe_tls_edge(
    *,
    material_release_root: Path,
    operations_image_release_root: Path,
    policy: EdgeRuntimePolicyDocument,
    environment: Mapping[str, str],
    tls_identity_ipv4s: tuple[str, ...],
    operations_image: str,
    gateway_container_id: str,
    runner: CommandRunner,
    temporary_owner: TemporaryContainerOwner | None = None,
    isolated_source_ipv4: str | None = None,
) -> dict[str, str]:
    """从一次性 operations 容器经正式或隔离候选 TLS 边缘验证认证拒绝边界。

    参数:
        material_release_root（Path）表示提供中央 backend 拓扑、策略与环境材料的登记 release 根。
        operations_image_release_root（Path）表示 ``operations_image`` 构建输入所属 release；只用于
            绑定 runtime module 执行授权，不得由 gateway 或拓扑材料归属替代。
        policy（EdgeRuntimePolicyDocument）表示正式端点、来源 ACL 与 TLS 绑定的类型化策略。
        environment（Mapping[str, str]）表示冻结正式环境，仅用于解析宿主监听、客户端来源和叶证书文件。
        tls_identity_ipv4s（tuple[str, ...]）表示公共身份文档登记、由叶证书完整覆盖的外部 IPv4 集合。
        operations_image（str）表示已在安装前验证身份的 operations 镜像内容 ID。
        gateway_container_id（str）表示提供正式 TLS 监听器的精确登记 gateway 容器 ID。
        runner（CommandRunner）表示启动共享 gateway 网络命名空间的只读探针容器的命令执行器。
        temporary_owner（TemporaryContainerOwner | None）表示当前事务的临时容器登记与恢复边界。
        isolated_source_ipv4（str | None）表示仅供候选网络使用、由冻结 bridge ``/32`` 派生的探针来源；
            为空时必须按完整正式暴露合同校验宿主监听、端口和客户端来源。

    返回:
        dict[str, str]: TLS 身份、后端路由和认证拒绝边界的固定通过证据。
    """

    source_cidr = environment.get(policy.policy.acl.source_cidr_environment)
    try:
        if isolated_source_ipv4 is None:
            exposure = ProductionEdgeExposure.from_environment(environment, policy.policy.acl)
        else:
            if not isinstance(source_cidr, str):
                raise ValueError
            source_network = ipaddress.IPv4Network(source_cidr, strict=True)
            source_address = ipaddress.IPv4Address(isolated_source_ipv4)
            if (
                str(source_network) != source_cidr
                or source_network.prefixlen != 32
                or source_network.network_address != source_address
                or str(source_address) != isolated_source_ipv4
                or source_address.is_loopback
                or source_address.is_unspecified
                or source_address.is_multicast
                or source_address.is_reserved
                or source_address.is_link_local
            ):
                raise ValueError
            exposure = ProductionEdgeExposure.parse(
                public_bindings=environment[policy.policy.acl.bindings_environment],
                source_cidr=source_cidr, candidate=True,
            )
    except (KeyError, TypeError, ValueError) as exc:
        raise control_error(
            "TLS_EDGE_PROBE_INPUT_INVALID",
            "edge probe source",
            "TLS 边缘探针的正式暴露或隔离来源不符合闭合合同",
            "保持现网并核对冻结端点及候选 bridge 来源",
        ) from exc
    except ProductionEdgeExposureError as exc:
        raise control_error(
            "TLS_EDGE_PROBE_INPUT_INVALID",
            "production edge",
            "正式 TLS 边缘暴露不符合闭合合同",
            "保持现网并核对冻结监听、端口与客户端来源",
        ) from exc
    certificate_value = environment.get(policy.policy.tls.certificate_host_environment)
    if not isinstance(certificate_value, str) or not certificate_value:
        raise control_error(
            "TLS_PROBE_INPUT_INVALID",
            "certificate",
            "正式 TLS 探针缺少登记叶证书",
            "从冻结生产 Profile 恢复 TLS 文件绑定",
        )
    topology = load_release_topology(material_release_root)
    identities = tls_identity_ipv4s
    try:
        results = [run_tls_edge_probe(
            EdgeProbeRequest(
                operations_image=operations_image,
                operations_image_release_root=operations_image_release_root,
                gateway_container_id=gateway_container_id,
                certificate_file=Path(certificate_value),
                tls_identity_ipv4=identity,
                gateway_port=topology.gateway.internal_http_port,
                public_port=exposure.bindings[0][1],
                backend_host=topology.backend.compose_service_name,
                backend_port=topology.backend.internal_http_port,
                registered_ipv4s=identities,
            ),
            run_container=lambda command: run_temporary_container(
                command,
                runner=runner,
                owner=temporary_owner,
                check=False,
                execution_policy=CommandExecutionPolicy(DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS),
            ),
        ) for identity in identities]
        if not results:
            raise EdgeProbeError(EdgeProbeFailureKind.INPUT)
        result = results[-1]
        return {
            "tls_identity": result["tls_identity"],
            "backend_route": result["backend_route"],
            "authentication_boundary": result["authentication_boundary"],
        }
    except EdgeProbeError as exc:
        if exc.kind is EdgeProbeFailureKind.INPUT:
            raise control_error(
                "TLS_EDGE_PROBE_INPUT_INVALID",
                "production edge",
                "正式 TLS 边缘探针输入不符合闭合合同",
                "保持现网并核对冻结端点、证书与 operations 镜像",
            ) from exc
        raise control_error(
            ("TLS_EDGE_PROBE_FAILED" if exc.kind is EdgeProbeFailureKind.EXECUTION else "TLS_EDGE_PROBE_INVALID"),
            "production edge",
            "正式 TLS 身份、后端路由或认证拒绝边界验收失败",
            "核对正式 TLS 身份、后端路由和认证拒绝边界，修复对应边缘运行材料",
        ) from exc


def compose_for_release(
    release_root: Path,
    runner: CommandRunner,
    *arguments: str,
) -> CompletedCommand:
    """对一个精确 release 的 Compose 项目执行受控命令。

    参数:
        release_root（Path）表示已登记且通过身份校验的 release 根。
        runner（CommandRunner）表示外部命令唯一执行边界。
        arguments（str）表示已经拆分的 Compose 子命令参数。

    返回:
        CompletedCommand: Compose 命令的退出码与已经完整验证的 UTF-8 输出。
    """

    if arguments[0] == "up":
        # 容器及网络创建在短期宿主锁内；up --wait 在锁外承担健康等待。
        with host_mutation_lock():
            runner.run(compose_release_args(release_root, "create", "--no-build", "--no-recreate", arguments[-1]))
    if arguments[0] == "create":
        with host_mutation_lock():
            return runner.run(compose_release_args(release_root, *arguments))
    return runner.run(compose_release_args(release_root, *arguments))


def compose_release_args(
    release_root: Path,
    *arguments: str,
) -> tuple[str, ...]:
    """为一个精确 release 构造策略登记的 Compose 参数。

    参数:
        release_root（Path）表示提供私有 env 和 Compose 真源的 release 根。
        arguments（str）表示追加的 Compose 子命令参数。

    返回:
        tuple[str, ...]: 可直接交给无 shell 执行器的参数序列。
    """

    compose_policy = load_release_runtime_policy(release_root).policy.compose
    compose_files = compose_policy.files(
        release_root,
        override_file=release_root / compose_policy.production_override_file,
    )
    command = [
        "docker",
        "compose",
        "--env-file",
        str(DeploymentReleaseLayout(release_root).resolved_environment),
    ]
    for compose_file in compose_files:
        command.extend(("-f", str(compose_file)))
    command.extend(arguments)
    return tuple(command)


def production_bindings_override(
    *, topology: RuntimeTopologyProjection, exposure: ProductionEdgeExposure,
) -> bytes:
    """一个网关内部 TLS 端口对应所有精确宿主绑定，由控制面唯一生成。"""
    return ("services:\n" + f"  {topology.gateway.compose_service_name}:\n    ports: !override\n" + "".join(
        f"      - target: {topology.gateway.internal_http_port}\n        published: \"{port}\"\n"
        f"        host_ip: \"{address}\"\n        protocol: tcp\n" for address, port in exposure.bindings
     )).encode("utf-8")


def registered_instance_id(release_root: Path) -> str:
    """在查询容器或网络前核实已登记的实例。未物化的源码目录没有运行身份。"""
    binding = load_release_instance_binding(release_root)
    if binding is None:
        raise control_error(
            "INSTANCE_BINDING_DRIFT", "instance", "查询运行状态时缺少实例登记",
            "核对已安装实例的登记目录和绑定文件",
        )
    return str(binding["instance_id"])


def inspect_service_container_runtime(
    container_id: str,
    role: RuntimeServiceRole,
    runner: CommandRunner,
    *,
    expected_project: str | None = None,
    expected_service: str | None = None,
    require_content_addressed_identity: bool = False,
    expected_instance_id: str,
) -> dict[str, object]:
    """把一个已发现容器解析为统一的职责运行证据。

    参数:
        container_id（str）表示发现边界返回并待 inspect 复核的容器身份。
        role（RuntimeServiceRole）表示拓扑登记的 backend 或 gateway 职责。
        runner（CommandRunner）表示执行单容器 Docker inspect 的无 shell 边界。
        expected_project（str | None）表示标签发现时必须精确匹配的 Compose 项目；事务发现时为空。
        expected_service（str | None）表示标签发现时必须精确匹配的 Compose 服务；事务发现时为空。
        require_content_addressed_identity（bool）表示是否要求完整容器 ID 与 sha256 镜像 ID。
        expected_instance_id（str）表示已登记且必须与实际容器标签一致的实例标识。

    返回:
        dict[str, object]: 公共容器身份、运行与重启证据，以及职责专属健康或生命周期字段。

    异常:
        ValueError: inspect 身份、标签、镜像、状态或职责专属证据不闭合时抛出。
    """

    document = single_inspect_document(runner.run(("docker", "container", "inspect", container_id)).stdout)
    config = document.get("Config")
    labels = config.get("Labels") if isinstance(config, dict) else None
    state = document.get("State")
    image_id = document.get("Image")
    restart_count = document.get("RestartCount")
    if (
        (expected_project is None) is not (expected_service is None)
        or document.get("Id") != container_id
        or not isinstance(state, dict)
        or not isinstance(image_id, str)
        or not image_id
        or type(restart_count) is not int
        or restart_count < 0
        or not isinstance(state.get("Running"), bool)
        or (
            require_content_addressed_identity
            and (
                SHA256_HEX_PATTERN.fullmatch(container_id) is None
                or DOCKER_IMAGE_ID_PATTERN.fullmatch(image_id) is None
            )
        )
        or not expected_instance_id
        or not isinstance(labels, dict)
        or labels.get(DEPLOYMENT_INSTANCE_LABEL) != expected_instance_id
        or (
            expected_project is not None
            and (
                labels.get(COMPOSE_PROJECT_LABEL) != expected_project
                or labels.get(COMPOSE_SERVICE_LABEL) != expected_service
            )
        )
    ):
        raise ValueError("服务容器公共证据不闭合")
    evidence: dict[str, object] = {
        "container_id": container_id,
        "image_id": image_id,
        "running": state["Running"],
        "restart_count": restart_count,
    }
    if role is RuntimeServiceRole.BACKEND:
        health = state.get("Health")
        if not isinstance(health, dict) or not isinstance(health.get("Status"), str):
            raise ValueError("backend 健康证据不闭合")
        evidence["health"] = health["Status"]
    elif role is RuntimeServiceRole.GATEWAY:
        status = parse_str_enum(_StableContainerStatus, state.get("Status"))
        if state["Running"] is not status.is_running:
            raise ValueError("gateway 生命周期证据不闭合")
        evidence.update({"present": True, "status": status.value})
    else:
        raise ValueError("运行服务角色没有容器证据投影")
    return evidence


@dataclass(frozen=True)
class RegisteredReleaseQuery:
    """一次只读查询共用的 release 材料；事务动作在各自校验边界重新读取。"""

    release_root: Path
    policy: EdgeRuntimePolicyDocument
    topology: RuntimeTopologyProjection
    environment: Mapping[str, str]
    instance_id: str

    @classmethod
    def read(cls, release_root: Path, *, policy: EdgeRuntimePolicyDocument | None = None) -> RegisteredReleaseQuery:
        """核验实例绑定并读取冻结拓扑和环境；policy 可复用同次查询已校验的策略。"""

        instance_id = registered_instance_id(release_root)
        return cls(
            release_root,
            load_release_runtime_policy(release_root) if policy is None else policy,
            load_release_topology(release_root),
            parse_env_file(
                DeploymentReleaseLayout(release_root).resolved_environment, label="registered release resolved env"
            ),
            instance_id,
        )


def registered_service_runtime_evidence(
    release_root: Path,
    role: DeploymentServiceRole,
    runner: CommandRunner,
    *,
    query: RegisteredReleaseQuery | None = None,
) -> dict[str, object]:
    """按活动 release 登记的项目与服务标签读取唯一容器证据。

    运维查询不重放 Compose。正式覆盖文件只参与创建和切换；发布完成后，容器自身的精确
    ``com.docker.compose.project`` 与 ``com.docker.compose.service`` 标签用于定位容器，再核对
    inspect 与冻结材料；实例化 release 还必须匹配实例归属标签。只读定位不依赖生成的 Compose 覆盖文件。

    参数:
        release_root（Path）表示提供完整 resolved env、拓扑和策略的登记 release 根。
        role（DeploymentServiceRole）表示需要查询的 backend 或 gateway 职责。
        runner（CommandRunner）表示执行精确标签查询和单容器 inspect 的命令边界。
        query（RegisteredReleaseQuery | None）表示同次只读查询已核验的 release 材料；为空时独立读取，
            不得传入其他 release 的材料。

    返回:
        dict[str, object]: 容器 ID、镜像 ID、运行状态、重启次数及职责专属健康字段。

    异常:
        DeploymentControlError: 项目/服务登记不闭合、容器不唯一或 inspect 与标签身份漂移时抛出。
    """

    try:
        runtime_role = RuntimeServiceRole(role)
    except (TypeError, ValueError) as exc:
        raise control_error(
            "DEPLOYMENT_SERVICE_ROLE_INVALID",
            "service role",
            "运行查询职责不在部署服务闭集",
            "使用登记的 backend 或 gateway 职责",
        ) from exc
    material = RegisteredReleaseQuery.read(release_root) if query is None else query
    if material.release_root != release_root:
        raise control_error(
            "REGISTERED_SERVICE_IDENTITY_INVALID", role, "查询材料不属于目标 release", "重新读取目标 release 材料"
        )
    policy = material.policy.policy
    environment = material.environment
    project_name = environment.get(policy.compose.project_environment)
    topology = material.topology
    endpoint_binding = topology.service_bindings.get(runtime_role)
    endpoint: RuntimeServiceEndpoint | None = endpoint_binding[0] if endpoint_binding is not None else None
    service_name = endpoint.compose_service_name if endpoint is not None else None
    if (
        not isinstance(project_name, str)
        or _SAFE_REF_PATTERN.fullmatch(project_name) is None
        or not isinstance(service_name, str)
        or _SAFE_REF_PATTERN.fullmatch(service_name) is None
    ):
        raise control_error(
            "REGISTERED_SERVICE_IDENTITY_INVALID",
            role,
            "活动 release 的 Compose 项目或服务登记非法",
            "保持服务不变并恢复该 release 的完整环境与拓扑",
        )
    listed = runner.run(
        (
            "docker",
            "container",
            "ls",
            "--all",
            "--no-trunc",
            "--filter",
            f"label={COMPOSE_PROJECT_LABEL}={project_name}",
            "--filter",
            f"label={COMPOSE_SERVICE_LABEL}={service_name}",
            "--format",
            "{{.ID}}",
        )
    )
    identifiers = output_identifiers(listed.stdout)
    if not identifiers:
        raise control_error(
            "REGISTERED_SERVICE_CONTAINER_UNAVAILABLE",
            role,
            "活动 release 的精确项目与服务标签没有登记容器",
            "保持服务不变并核对该 release 的登记容器标签",
        )
    if len(identifiers) != 1 or SHA256_HEX_PATTERN.fullmatch(identifiers[0]) is None:
        raise control_error(
            "REGISTERED_SERVICE_CONTAINER_INVALID",
            role,
            "活动 release 的精确项目与服务标签匹配多个容器或非法身份",
            "保持服务不变并消除该 release 的容器身份冲突",
        )
    container_id = identifiers[0]
    try:
        evidence = inspect_service_container_runtime(
            container_id,
            runtime_role,
            runner,
            expected_project=project_name,
            expected_service=service_name,
            require_content_addressed_identity=True,
            expected_instance_id=material.instance_id,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise control_error(
            "REGISTERED_SERVICE_CONTAINER_INVALID",
            role,
            "活动 release 的容器实物与精确项目/服务登记不一致",
            "保持服务不变并核对 Docker 容器身份与标签",
        ) from exc
    return evidence


def gateway_runtime_evidence(
    release_root: Path,
    runner: CommandRunner,
) -> dict[str, object]:
    """读取 gateway 的完整容器身份，供创建阶段与稳定投影共同消费。

    参数:
        release_root（Path）表示需要查询的已登记 release 根。
        runner（CommandRunner）表示执行 Compose ps 与 Docker inspect 的命令边界。

    返回:
        dict[str, object]: gateway 是否存在；存在时包含容器 ID、镜像 ID、稳定生命周期、运行状态与
            重启次数。

    异常:
        DeploymentControlError: 同一服务出现多个容器或 inspect 结构不完整时抛出。
    """

    instance_id = registered_instance_id(release_root)
    topology = load_release_topology(release_root)
    identifiers = output_identifiers(
        compose_for_release(
            release_root,
            runner,
            "ps",
            "--all",
            "-q",
            topology.gateway.compose_service_name,
        ).stdout
    )
    if not identifiers:
        return {"present": False}
    if len(identifiers) != 1:
        raise control_error(
            "GATEWAY_RUNTIME_EVIDENCE_INVALID",
            topology.gateway.compose_service_name,
            "登记 release 的 gateway 容器身份不唯一",
            "不改变服务，核对该 release 的 Compose 项目",
        )
    try:
        evidence = inspect_service_container_runtime(
            identifiers[0],
            RuntimeServiceRole.GATEWAY,
            runner,
            expected_instance_id=instance_id,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise control_error(
            "GATEWAY_RUNTIME_EVIDENCE_INVALID",
            topology.gateway.compose_service_name,
            "gateway 容器证据结构不完整",
            "不改变服务，检查 Docker Engine",
        ) from exc
    return evidence


def valid_gateway_runtime_evidence(
    evidence: Mapping[str, object],
) -> bool:
    """判断 gateway 证据是否完整表达不存在或精确容器运行态。

    参数:
        evidence（Mapping[str, object]）表示待验证的 gateway 恢复证据。

    返回:
        bool: 证据精确属于“不存在”或“存在且含容器、镜像、稳定生命周期、运行态与重启次数”
            结构时为真。
    """

    if evidence.get("present") is False:
        return set(evidence) == {"present"}
    restart_count = evidence.get("restart_count")
    try:
        status = parse_str_enum(_StableContainerStatus, evidence.get("status"))
    except (TypeError, ValueError):
        return False
    return (
        evidence.get("present") is True
        and set(evidence)
        == {
            "present",
            "container_id",
            "image_id",
            "running",
            "status",
            "restart_count",
        }
        and isinstance(evidence.get("container_id"), str)
        and SHA256_HEX_PATTERN.fullmatch(str(evidence["container_id"])) is not None
        and isinstance(evidence.get("image_id"), str)
        and bool(evidence["image_id"])
        and isinstance(evidence.get("running"), bool)
        and evidence["running"] is status.is_running
        and isinstance(restart_count, int)
        and not isinstance(restart_count, bool)
        and restart_count >= 0
    )


def _release_compose_project_name(release_root: Path) -> str:
    """从 release 私有环境读取已冻结 Compose 项目身份。

    参数:
        release_root（Path）表示包含受控 resolved env 的登记 release 根。

    返回:
        str: 通过安全引用格式校验的 Compose 项目名。

    异常:
        DeploymentControlError: 私有环境缺失登记派生键或项目名不安全时抛出。
    """

    project_input = deployment_input_specs_by_derived_value_kind()["compose_project"]
    values = parse_env_file(
        DeploymentReleaseLayout(release_root).resolved_environment,
        label="release resolved env",
    )
    project_name = values.get(project_input.name)
    if not isinstance(project_name, str) or _SAFE_REF_PATTERN.fullmatch(project_name) is None:
        raise control_error(
            "COMPOSE_PROJECT_IDENTITY_INVALID",
            project_input.name,
            "release 私有环境缺少安全 Compose 项目身份",
            "不改变容器；从登记 plan 恢复 resolved env",
        )
    return project_name


def _container_network_attachment(
    *,
    container_id: str,
    expected_address: ipaddress.IPv4Address,
    expected_status: _StableContainerStatus,
    runner: CommandRunner,
    knowledge_binding: Mapping[str, Any] | None = None,
) -> tuple[str, str | None]:
    """验证原容器的唯一 AI 网络附件，并返回名称与可见物理网络 ID。

    Docker 对运行容器提供当前 ``NetworkID``；对 ``created`` 或 ``exited`` 容器可能只保留网络名和
    ``IPAMConfig``。停止态因此可以返回 ``None``，由调用方读取并验证该名称对应的物理网络对象；
    该容器实际启动后仍须按网络端点证据复核同一 ID。

    参数:
        container_id（str）表示已由 Compose 证据冻结的精确容器 ID。
        expected_address（ipaddress.IPv4Address）表示拓扑为该容器角色登记的静态地址。
        expected_status（_StableContainerStatus）表示本阶段允许的精确稳定生命周期状态。
        runner（CommandRunner）表示 Docker inspect 的受控执行边界。
        knowledge_binding（Mapping[str, Any] | None）表示原 release 的查询绑定；非空时先核验后端
            三个附件，再分离两个 KB 附件，继续核验唯一 AI 附件。

    返回:
        tuple[str, str | None]: 唯一 AI 网络名称，以及 Docker 当前可见的物理 network ID；稳定停止态
            未提供 ID 时第二项为 ``None``。

    异常:
        DeploymentControlError: 容器身份、状态、网络闭集、角色地址或可见 network ID 不符合契约时
            抛出。
    """

    inspected = runner.run(("docker", "container", "inspect", container_id))
    try:
        document = single_inspect_document(inspected.stdout)
        if document.get("Id") != container_id:
            raise ValueError("容器查询与 inspect 身份不一致")
        state = document.get("State")
        network_settings = document.get("NetworkSettings")
        networks = network_settings.get("Networks") if isinstance(network_settings, dict) else None
        if knowledge_binding is not None:
            from deploy.control_plane.knowledge_query import verify_query_container_networks

            verify_query_container_networks(
                knowledge_binding, document, runner, candidate=False, running=expected_status.is_running
            )
            assert isinstance(networks, dict)
            knowledge_names = {entry["name"] for entry in knowledge_binding["networks"].values()}
            networks = {name: value for name, value in networks.items() if name not in knowledge_names}
        if (
            not isinstance(state, dict)
            or not isinstance(expected_status, _StableContainerStatus)
            or state.get("Status") != expected_status.value
            or state.get("Running") is not expected_status.is_running
            or not isinstance(networks, dict)
            or len(networks) != 1
        ):
            raise ValueError("容器状态或网络闭集非法")
        network_name, attachment = next(iter(networks.items()))
        if (
            not isinstance(network_name, str)
            or _SAFE_REF_PATTERN.fullmatch(network_name) is None
            or not isinstance(attachment, dict)
        ):
            raise ValueError("容器网络身份非法")
        ipam = attachment.get("IPAMConfig")
        raw_network_id = attachment.get("NetworkID")
        address = attachment.get("IPAddress")
        if raw_network_id == "":
            network_id: str | None = None
        elif isinstance(raw_network_id, str) and SHA256_HEX_PATTERN.fullmatch(raw_network_id) is not None:
            network_id = raw_network_id
        else:
            raise ValueError("容器正式网络 ID 非法")
        if (
            not isinstance(ipam, dict)
            or ipam.get("IPv4Address") != str(expected_address)
            or (expected_status.is_running and network_id is None)
            or not isinstance(address, str)
            or address not in {"", str(expected_address)}
            or (expected_status.is_running and (address != str(expected_address)))
        ):
            raise ValueError("容器正式网络地址或运行绑定非法")
    except (KeyError, TypeError, ValueError) as exc:
        raise control_error(
            "INSTALL_CONTAINER_NETWORK_INVALID",
            "install container network",
            "原容器未形成可恢复的唯一正式网络绑定",
            "不停止服务；核对原容器、Compose 与运行拓扑",
        ) from exc
    return network_name, network_id


def _validated_release_network_document(
    *,
    release_root: Path,
    network_reference: str,
    runner: CommandRunner,
) -> dict[str, object]:
    """按 release 拓扑验证一个精确 Docker 网络对象。

    参数:
        release_root（Path）表示提供正式网络物理合同和 Compose 网络角色的 release。
        network_reference（str）表示 journal 冻结的精确 Docker network ID 或受控引用。
        runner（CommandRunner）表示执行单对象 Docker network inspect 的命令边界。

    返回:
        dict[str, object]: 已通过 ID、名称、driver、IPAM 和角色地址合同校验的原始 inspect 对象。

    异常:
        DeploymentControlError: 网络不存在、结构歧义或任一物理合同字段漂移时抛出。
    """

    instance_id = registered_instance_id(release_root)
    inspected = runner.run(
        ("docker", "network", "inspect", network_reference),
        check=False,
    )
    if inspected.returncode != 0:
        raise control_error(
            "INSTALL_NETWORK_UNAVAILABLE",
            "install network",
            "原 release 的精确 Docker 网络不可读取",
            "不停止服务；恢复登记网络后重试",
        )
    topology = load_release_topology(release_root)
    owning_policy = load_release_runtime_policy(release_root).policy
    compose_policy = owning_policy.compose
    try:
        document = single_inspect_document(inspected.stdout)
        network_id = document.get("Id")
        network_name = document.get("Name")
        labels = document.get("Labels")
        ipam = document.get("IPAM")
        configurations = ipam.get("Config") if isinstance(ipam, dict) else None
        configuration = configurations[0] if isinstance(configurations, list) and len(configurations) == 1 else None
        containers = document.get("Containers")
        config_from = document.get("ConfigFrom")
        ip_range = configuration.get("IPRange") if isinstance(configuration, dict) else None
        auxiliary = (
            configuration.get("AuxAddress", configuration.get("AuxiliaryAddresses"))
            if isinstance(configuration, dict)
            else None
        )
        if (
            not isinstance(network_id, str)
            or SHA256_HEX_PATTERN.fullmatch(network_id) is None
            or not isinstance(network_name, str)
            or _SAFE_REF_PATTERN.fullmatch(network_name) is None
            or document.get("Scope") != "local"
            or document.get("Driver") != topology.network_driver
            or document.get("EnableIPv4", True) is not True
            or document.get("EnableIPv6") is not False
            or document.get("Internal") is not False
            or document.get("Attachable") is not False
            or document.get("Ingress") is not False
            or document.get("ConfigOnly") is not False
            or document.get("Options") not in ({}, None)
            or config_from not in (None, {"Network": ""})
            or not isinstance(labels, dict)
            or labels.get(DEPLOYMENT_INSTANCE_LABEL) != instance_id
            or not isinstance(labels.get(COMPOSE_PROJECT_LABEL), str)
            or _SAFE_REF_PATTERN.fullmatch(
                str(labels[COMPOSE_PROJECT_LABEL]),
            )
            is None
            or not isinstance(labels.get(COMPOSE_NETWORK_LABEL), str)
            or _SAFE_REF_PATTERN.fullmatch(
                str(labels[COMPOSE_NETWORK_LABEL]),
            )
            is None
            or not isinstance(ipam, dict)
            or ipam.get("Driver") != "default"
            or ipam.get("Options") not in (None, {})
            or not isinstance(configuration, dict)
            or configuration.get("Subnet") != str(topology.network_subnet)
            or configuration.get("Gateway") != str(topology.network_gateway)
            or ip_range not in (None, "")
            or auxiliary not in (None, {})
            or not isinstance(containers, dict)
        ):
            raise ValueError("Docker 网络结构与 release 拓扑不一致")
    except (KeyError, TypeError, ValueError) as exc:
        raise control_error(
            "INSTALL_NETWORK_CONTRACT_INVALID",
            "install network",
            "原 Docker 网络与登记 release 拓扑不一致",
            "不停止服务；先恢复标准 Compose bridge 网络合同",
        ) from exc
    production_override_content = read_entire_stable_file(release_root / compose_policy.production_override_file)
    environment = parse_env_file(release_root / compose_policy.environment_file, label="registered release env")
    exposure = ProductionEdgeExposure.from_environment(environment, owning_policy.acl)
    install_override = production_bindings_override(topology=topology, exposure=exposure)
    if (
        production_override_content != install_override
        or labels[COMPOSE_PROJECT_LABEL] != _release_compose_project_name(release_root)
        or labels[COMPOSE_NETWORK_LABEL] != topology.compose_network_name
    ):
        raise control_error(
            "INSTALL_NETWORK_CONTRACT_INVALID",
            "install network",
            "运行网络的创建者、逻辑名称或端口覆盖文件与登记实例不一致",
            "保持服务状态并核对本实例的 Compose 网络及端口绑定",
        )
    return document


def capture_install_network_evidence(
    *,
    release_root: Path,
    backend: Mapping[str, object],
    gateway: Mapping[str, object],
    runner: CommandRunner,
) -> dict[str, str]:
    """冻结原容器共享正式网络的精确对象身份，不保存地址原文。

    参数:
        release_root（Path）表示提供安装拓扑和 Compose 身份的活动 release。
        backend（Mapping[str, object]）表示已登记、处于稳定生命周期的当前 backend 容器证据。
        gateway（Mapping[str, object]）表示当前 gateway 的存在性与稳定生命周期证据。
        runner（CommandRunner）表示 Docker inspect 的受控执行边界。

    返回:
        dict[str, str]: 仅包含原物理 network ID 与名称的 journal 证据。

    异常:
        DeploymentControlError: 原容器、网络声明、物理对象或端点闭集无法形成唯一可恢复关系时抛出。
    """

    from deploy.control_plane.knowledge_query import load_release_query_binding

    topology = load_release_topology(release_root)
    backend_id = backend.get("container_id")
    if (
        not isinstance(backend_id, str)
        or SHA256_HEX_PATTERN.fullmatch(backend_id) is None
        or not isinstance(backend.get("running"), bool)
    ):
        raise control_error(
            "INSTALL_NETWORK_EVIDENCE_INVALID",
            "installed backend",
            "原 backend 证据不足以冻结正式网络",
            "重新采集已登记容器的身份与稳定状态",
        )
    backend_status = _StableContainerStatus.RUNNING if backend["running"] else _StableContainerStatus.EXITED
    network_name, network_id = _container_network_attachment(
        container_id=backend_id,
        expected_address=topology.backend_ipv4_address,
        expected_status=backend_status,
        runner=runner,
        knowledge_binding=load_release_query_binding(DeploymentReleaseLayout(release_root)),
    )
    if network_id is None:
        document = _validated_release_network_document(
            release_root=release_root, network_reference=network_name, runner=runner,
        )
        if document["Name"] != network_name:
            raise control_error(
                "INSTALL_NETWORK_EVIDENCE_INVALID", "installed backend network",
                "停止态 backend 的网络名称与物理对象不一致", "核对登记容器和正式网络对象",
            )
        network_id = str(document["Id"])
    gateway_id = gateway.get("container_id")
    if gateway.get("present") is True:
        try:
            gateway_status = parse_str_enum(_StableContainerStatus, gateway.get("status"))
        except (TypeError, ValueError) as exc:
            raise control_error(
                "INSTALL_NETWORK_EVIDENCE_INVALID",
                "installed gateway",
                "原 gateway 生命周期状态不属于稳定闭集",
                "不停止服务；重新采集原容器证据",
            ) from exc
        if (
            not isinstance(gateway_id, str)
            or SHA256_HEX_PATTERN.fullmatch(gateway_id) is None
            or not isinstance(gateway.get("running"), bool)
            or gateway.get("running") is not gateway_status.is_running
        ):
            raise control_error(
                "INSTALL_NETWORK_EVIDENCE_INVALID",
                "installed gateway",
                "原 gateway 证据不足以冻结正式网络",
                "不停止服务；重新采集原容器证据",
            )
        gateway_network_name, gateway_network_id = _container_network_attachment(
            container_id=gateway_id,
            expected_address=topology.gateway_ipv4_address,
            expected_status=gateway_status,
            runner=runner,
        )
        if gateway_network_name != network_name or (
            gateway_network_id is not None and gateway_network_id != network_id
        ):
            raise control_error(
                "INSTALL_CONTAINER_NETWORK_INVALID",
                "installed gateway network",
                "原 gateway 未与 backend 共享唯一正式网络",
                "不停止服务；恢复登记 Compose 拓扑",
            )
    expected_connected: dict[str, ipaddress.IPv4Address] = {}
    if backend_status.is_running:
        expected_connected[backend_id] = topology.backend_ipv4_address
    if gateway.get("present") is True and gateway.get("running") is True and isinstance(gateway_id, str):
        expected_connected[gateway_id] = topology.gateway_ipv4_address
    evidence = {
        "network_id": network_id,
        "network_name": network_name,
    }
    assert_install_network_state(
        release_root=release_root,
        evidence=evidence,
        expected_endpoints=expected_connected,
        runner=runner,
    )
    return evidence


def valid_install_network_evidence(evidence: Mapping[str, object]) -> bool:
    """判断 journal 是否只保存原网络的精确对象身份。

    参数:
        evidence（Mapping[str, object]）表示待判断的原网络 journal 子对象。

    返回:
        bool: 对象只含合法 network ID 与安全名称时为真；缺失、多余或格式非法时为假。
    """

    return (
        set(evidence) == {"network_id", "network_name"}
        and isinstance(evidence.get("network_id"), str)
        and SHA256_HEX_PATTERN.fullmatch(str(evidence["network_id"])) is not None
        and isinstance(evidence.get("network_name"), str)
        and _SAFE_REF_PATTERN.fullmatch(str(evidence["network_name"])) is not None
    )


def assert_install_network_state(
    *,
    release_root: Path,
    evidence: Mapping[str, object],
    expected_endpoints: Mapping[str, ipaddress.IPv4Address],
    runner: CommandRunner,
) -> None:
    """要求登记网络对象身份不变，且只含当前阶段显式允许的运行端点。

    参数:
        release_root（Path）表示提供登记网络物理合同和服务角色地址的 release。
        evidence（Mapping[str, object]）表示 journal 冻结的 network ID 与名称。
        expected_endpoints（Mapping[str, ipaddress.IPv4Address]）表示当前阶段允许存在的容器 ID 与角色
            地址闭集。
        runner（CommandRunner）表示读取该精确 Docker 网络对象的命令边界。

    异常:
        DeploymentControlError: journal 身份、实际对象名称或网络端点闭集漂移时抛出。
    """

    if not valid_install_network_evidence(evidence):
        raise control_error(
            "INSTALL_NETWORK_EVIDENCE_INVALID",
            "install network",
            "run journal 中的原网络对象身份不闭合",
            "核对原 journal 中冻结的精确网络 ID 与名称",
        )
    document = _validated_release_network_document(
        release_root=release_root,
        network_reference=str(evidence["network_id"]),
        runner=runner,
    )
    if document.get("Name") != evidence["network_name"]:
        raise control_error(
            "INSTALL_NETWORK_IDENTITY_DRIFT",
            "install network",
            "原正式网络对象 ID 或名称发生变化",
            "按 journal 核对登记网络的精确 ID 与名称",
        )
    containers = document.get("Containers")
    if not isinstance(containers, dict) or set(containers) != set(
        expected_endpoints,
    ):
        raise control_error(
            "INSTALL_NETWORK_ENDPOINT_DRIFT",
            "install network",
            "原正式网络包含未登记端点或缺少登记端点",
            "核对 journal 中的精确容器身份与允许的网络端点闭集",
        )
    try:
        for container_id, expected_address in expected_endpoints.items():
            if SHA256_HEX_PATTERN.fullmatch(container_id) is None:
                raise ValueError("容器 ID 非法")
            endpoint = containers[container_id]
            if (
                not isinstance(endpoint, dict)
                or ipaddress.IPv4Interface(
                    str(endpoint.get("IPv4Address")),
                ).ip
                != expected_address
            ):
                raise ValueError("网络端点地址不一致")
    except (KeyError, ValueError) as exc:
        raise control_error(
            "INSTALL_NETWORK_ENDPOINT_DRIFT",
            "install network",
            "原正式网络端点地址与登记服务角色不一致",
            "核对登记容器端点地址与冻结运行拓扑的角色地址",
        ) from exc


def assert_backend_runtime(
    evidence: Mapping[str, object],
    *,
    expected_image_id: str | None = None,
    registered_backend: Mapping[str, object] | None = None,
) -> None:
    """验证 backend healthy，并按需绑定目标镜像或原容器身份。

    参数:
        evidence（Mapping[str, object]）表示当前 backend 的精确运行证据。
        expected_image_id（str | None）表示新 backend 必须使用的冻结镜像 ID。
        registered_backend（Mapping[str, object] | None）表示当前安装已登记的 容器、镜像与
            restart count 证据。

    异常:
        DeploymentControlError: 健康或镜像身份任一不匹配时抛出。
    """

    valid = evidence.get("running") is True and evidence.get("health") == "healthy"
    if expected_image_id is not None:
        valid = valid and evidence.get("image_id") == expected_image_id
    if registered_backend is not None:
        valid = (
            valid
            and evidence.get("container_id") == registered_backend.get("container_id")
            and evidence.get("image_id") == registered_backend.get("image_id")
            and evidence.get("restart_count") == registered_backend.get("restart_count")
        )
    if not valid:
        raise control_error(
            "BACKEND_RUNTIME_EVIDENCE_DRIFT",
            "backend",
            "backend 健康、容器或登记镜像身份不一致",
            "核对登记 backend 的健康、容器、镜像和重启次数，不要扫描其他 Compose 项目",
        )


def unit_states(
    policy: EdgeRuntimePolicyDocument,
    runner: CommandRunner,
) -> dict[str, str]:
    """查询策略登记 unit 的有限活动状态。

    参数:
        policy（EdgeRuntimePolicyDocument）表示提供边缘 unit 身份的运行策略。
        runner（CommandRunner）表示执行 systemctl 只读查询的命令边界。

    返回:
        dict[str, str]: 以 unit 名称索引的有限 systemd 状态映射。

    异常:
        DeploymentControlError: 任一 unit 返回未登记或空状态、查询被信号终止，或退出码与状态不符时抛出。
    """

    result: dict[str, str] = {}
    allowed_states = {
        "active",
        "inactive",
        "failed",
        "activating",
        "deactivating",
    }
    for unit in edge_unit_names(policy):
        command = runner.run(
            ("systemctl", "is-active", unit),
            check=False,
        )
        state = command.stdout.strip()
        if (
            state not in allowed_states
            or command.returncode < 0
            or ((state == "active") != (command.returncode == 0))
        ):
            raise control_error(
                "SYSTEMD_STATE_INVALID",
                unit,
                "systemd unit 状态不可判定",
                "不改变服务，修复 systemd 查询后重试",
            )
        result[unit] = state
    return result
