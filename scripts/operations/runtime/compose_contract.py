"""当前单实例 Compose 渲染结果、Secret 拓扑与部署输入合同。

本模块从运行拓扑读取登记服务，从 Settings 元数据派生环境键全集，并从部署绑定与运行目录契约派生
宿主 Secret、backend 写挂载、只读运行锁、内部网络、无凭据健康检查及服务加固。未登记服务、UI、
Basic Auth、维护监听和固定业务 Bearer 均不属于允许结构。实例标签绑定同次冻结身份，不能跨部署根复用。
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_INPUT_SPECS,
    DEPLOYMENT_SECRET_BINDINGS,
    DEPLOYMENT_TLS_BINDINGS,
    deployment_input_specs_by_derived_value_kind,
    deployment_input_specs_by_role,
)
from agent_contracts.deployment.container import (
    DEPLOYMENT_CONTAINER_FILESYSTEM,
    DEPLOYMENT_IMAGE_SPECS,
    DeploymentComposeRuntimeSpec,
    deployment_image_specs_by_role,
)
from agent_contracts.deployment.instance import DEPLOYMENT_INSTANCE_LABEL
from agent_contracts.deployment.knowledge_query import (
    knowledge_query_compose_fragment,
    knowledge_query_network_addresses,
)
from agent_contracts.deployment.layout import DeploymentReleaseLayout
from agent_contracts.deployment.release import (
    DEPLOYMENT_IDENTITY_POLICY,
    deployment_release_input_specs_by_digest_key,
    validated_docker_compose_project_name,
)
from agent_contracts.deployment.runtime_layout import (
    LOCAL_CONTROL_PATH,
    LOCAL_STATE_PATH,
    MODEL_RESOURCE_LOCK_DIRECTORY_PATH,
    OPERATION_LOCK_FILE_NAME,
    OPERATION_LOCK_RUNTIME_TARGET,
    PLUGIN_CONFIGURATION_RUNTIME_FILE,
    PLUGIN_CONFIGURATION_RUNTIME_ROOT,
    ComposeRuntimeSourceKind,
    compose_runtime_directory_specs,
)
from agent_contracts.foundation.references import is_managed_storage_reference
from agent_contracts.foundation.strict_json import StrictJsonError, loads_strict_json
from agent_contracts.runtime_topology import (
    RUNTIME_TOPOLOGY_SCHEMA,
    RuntimeServiceRole,
    RuntimeTopologyProjection,
    load_frozen_runtime_topology,
)
from app.settings.config import (
    ConfigComposeManagedValueKind,
    ConfigDeploymentTarget,
    Settings,
    config_environment_name,
    runtime_compose_managed_environment_value_kinds,
    runtime_deployment_environment_names,
)
from scripts.common.repository_layout import EDGE_RUNTIME_POLICY_PATH
from scripts.operations.edge_security.runtime import (
    EdgeRuntimePolicy,
    EdgeSecurityError,
    load_edge_runtime_policy,
    read_stable_bounded_file,
)

_FROZEN_RUNTIME_TOPOLOGY = load_frozen_runtime_topology()

_MAX_COMPOSE_CONFIG_BYTES: Final[int] = 1024 * 1024
EDGE_RUNTIME_POLICY: Final[EdgeRuntimePolicy] = load_edge_runtime_policy(EDGE_RUNTIME_POLICY_PATH)


class ComposeGatewayExposureMode(StrEnum):
    """区分正式固定发布端口与候选 loopback 临时端口。"""

    PRODUCTION = "production"
    CANDIDATE_LOOPBACK_EPHEMERAL = "candidate_loopback_ephemeral"


def _validate_edge_tls_policy_projection() -> None:
    """要求边缘策略只投影中央 TLS、拓扑角色和发布身份目录。"""

    for binding in DEPLOYMENT_TLS_BINDINGS:
        if (
            getattr(
                EDGE_RUNTIME_POLICY.tls,
                binding.policy_host_environment_field,
            )
            != binding.host_environment_name
            or getattr(
                EDGE_RUNTIME_POLICY.tls,
                binding.policy_container_path_field,
            )
            != binding.container_path
            or getattr(
                EDGE_RUNTIME_POLICY.tls,
                binding.policy_host_mode_field,
            )
            != binding.host_mode
            or getattr(
                EDGE_RUNTIME_POLICY.tls,
                binding.policy_max_bytes_field,
            )
            != binding.max_bytes
            or getattr(
                EDGE_RUNTIME_POLICY.tls,
                binding.policy_gateway_owner_field,
            )
            is not binding.requires_gateway_user_owner
        ):
            raise RuntimeError("边缘策略 TLS 投影与 DeploymentTlsBinding 不一致")
    release_identity_path = deployment_release_input_specs_by_digest_key()["release_identity_digest"].relative_path
    if (
        EDGE_RUNTIME_POLICY.compose.topology_schema != RUNTIME_TOPOLOGY_SCHEMA
        or EDGE_RUNTIME_POLICY.compose.backend_role != RuntimeServiceRole.BACKEND.value
        or EDGE_RUNTIME_POLICY.compose.gateway_role != RuntimeServiceRole.GATEWAY.value
        or EDGE_RUNTIME_POLICY.compose.release_identity_file.as_posix() != release_identity_path
    ):
        raise RuntimeError("边缘策略拓扑或发布身份投影与中央契约不一致")


_validate_edge_tls_policy_projection()


class ComposeDeploymentContractError(ValueError):
    """表示部署输入或 Compose 渲染结果越过当前单实例边界。"""


@dataclass(frozen=True, slots=True)
class ComposeBuildMetadata:
    """同一次 Compose 渲染与镜像身份使用的非敏感构建快照。

    属性:
        build_commit（str）表示镜像 tag 与 OCI revision 使用的完整 Git 提交。
        build_time（str）表示 Git 提交与 OCI created 共用的时区明确时间。
        build_recipe_digest（str）表示构建配方的完整小写 SHA-256。
        image_tag（str）表示由完整提交、配方摘要及实例身份唯一派生的镜像 tag。
        instance_id（str | None）表示冻结实例绑定中的身份；独立镜像验收时为空。
    """

    build_commit: str
    build_time: str
    build_recipe_digest: str
    image_tag: str
    instance_id: str | None = None

    def __post_init__(self) -> None:
        """校验提交、时间、配方摘要、实例与镜像 tag 形成唯一冻结身份。

        异常:
            ComposeDeploymentContractError: 字段类型、字符集或长度非法时抛出。
        """

        try:
            expected_image_tag = DEPLOYMENT_IDENTITY_POLICY.image_tag(
                self.build_commit,
                self.build_recipe_digest,
                instance_id=self.instance_id,
            )
            DEPLOYMENT_IDENTITY_POLICY.build_time(self.build_time)
        except ValueError as exc:
            raise ComposeDeploymentContractError("构建身份字段非法") from exc
        if self.image_tag != expected_image_tag:
            raise ComposeDeploymentContractError("镜像 tag 与冻结提交、配方及实例身份不一致")


@dataclass(frozen=True, slots=True)
class HostSecretFileRequirement:
    """一个 Compose 宿主 Secret 文件的权限与大小合同。

    属性:
        environment_name（str）表示 ``deploy/.env`` 中只保存路径的键。
        allow_empty（bool）表示未启用可选 provider 时是否允许空占位文件。
        owner_uid（str）与 owner_gid（str）表示宿主文件固定数值归属。
        mode（int）表示中央绑定声明的 POSIX 精确文件权限。
        max_bytes（int）表示有界读取上限。
        parent_owner_uid（str）与 parent_owner_gid（str）表示直接父目录固定归属。
        parent_mode（int）表示中央绑定声明的直接父目录精确权限。
    """

    environment_name: str
    allow_empty: bool
    owner_uid: str
    owner_gid: str
    mode: int
    max_bytes: int
    parent_owner_uid: str
    parent_owner_gid: str
    parent_mode: int


def _compose_managed_setting_values(
    topology: RuntimeTopologyProjection,
    metadata: ComposeBuildMetadata,
    deployment_values: Mapping[str, str] | None = None,
) -> Mapping[str, str]:
    """从 Settings 字段职责派生 Compose 直接管理的 backend 值。

    参数:
        topology（RuntimeTopologyProjection）表示当前正式或候选运行的完整服务拓扑。
        metadata（ComposeBuildMetadata）表示当前镜像构建身份。
        deployment_values（Mapping[str, str] | None）表示当前目标的完整部署值；提供时运行环境标签
            同时作为真实 deploy profile，避免 Compose 把所有目标伪装成 preprod。

    返回:
        Mapping[str, str]: 从 Settings 元数据发现的环境键到管理值的只读映射。

    异常:
        RuntimeError: 管理值职责没有唯一解析器时抛出，禁止漏检后依靠默认值启动。
    """

    environment_name = config_environment_name("environment")
    deploy_profile = deployment_values.get(environment_name) if deployment_values is not None else "preprod"
    if not isinstance(deploy_profile, str) or not deploy_profile:
        raise ComposeDeploymentContractError("部署目标缺少可用的运行环境标签")
    values_by_kind = {
        ConfigComposeManagedValueKind.BACKEND_BIND_HOST: "0.0.0.0",
        ConfigComposeManagedValueKind.BACKEND_PORT: str(topology.backend.internal_http_port),
        ConfigComposeManagedValueKind.DEPLOY_PLATFORM: "docker_compose",
        ConfigComposeManagedValueKind.DEPLOY_PROFILE: deploy_profile,
        ConfigComposeManagedValueKind.BUILD_COMMIT: metadata.build_commit,
        ConfigComposeManagedValueKind.BUILD_TIME: metadata.build_time,
        ConfigComposeManagedValueKind.PLUGIN_CONFIGURATION_FILE: str(PLUGIN_CONFIGURATION_RUNTIME_FILE),
    }
    if set(values_by_kind) != set(ConfigComposeManagedValueKind):
        raise RuntimeError("Compose 管理值职责缺少唯一解析器")
    return MappingProxyType(
        {
            environment_name: values_by_kind[kind]
            for environment_name, kind in runtime_compose_managed_environment_value_kinds().items()
        }
    )


_MANAGED_BACKEND_DEPLOYMENT_VALUES: Final[Mapping[str, str]] = MappingProxyType(
    {
        spec.backend_environment_name: spec.name
        for spec in DEPLOYMENT_INPUT_SPECS
        if spec.backend_environment_name is not None
    }
)


def host_secret_file_requirements() -> tuple[HostSecretFileRequirement, ...]:
    """返回当前部署全部必需凭据的宿主权限约束。

    返回:
        tuple[HostSecretFileRequirement, ...]: 按 Compose secret 登记顺序排列的不可变需求。
    """

    return tuple(
        HostSecretFileRequirement(
            environment_name=contract.host_environment_name,
            allow_empty=contract.allow_empty,
            owner_uid=str(contract.owner_uid),
            owner_gid=str(contract.owner_gid),
            mode=contract.mode,
            max_bytes=contract.max_bytes,
            parent_owner_uid=str(contract.parent_owner_uid),
            parent_owner_gid=str(contract.parent_owner_gid),
            parent_mode=contract.parent_mode,
        )
        for contract in DEPLOYMENT_SECRET_BINDINGS
    )


def deployment_environment_names() -> frozenset[str]:
    """返回 release 的 ``deploy/.env`` 允许使用的全部键。

    返回:
        frozenset[str]: Settings 操作员键、宿主 Secret 路径键和部署专用非敏感键。未启用的 Secret
        绑定也在此集合中，其宿主路径键可省略。
    """

    deployment_inputs = frozenset(spec.name for spec in DEPLOYMENT_INPUT_SPECS if spec.exposure != "profile_only")
    tls_inputs = frozenset(binding.host_environment_name for binding in DEPLOYMENT_TLS_BINDINGS)
    return (
        runtime_deployment_environment_names(ConfigDeploymentTarget.ENV_TEMPLATE)
        | deployment_inputs
        | tls_inputs
        | frozenset(contract.host_environment_name for contract in DEPLOYMENT_SECRET_BINDINGS)
    )


def direct_secret_environment_names() -> frozenset[str]:
    """返回生产 ``deploy/.env`` 禁止出现的直接 Secret 值键。

    返回:
        frozenset[str]: 方向专用 Secret 的规范直接环境入口；正式部署只允许对应 ``*_FILE``。
    """

    return frozenset(
        config_environment_name(binding.settings_field_name)
        for binding in DEPLOYMENT_SECRET_BINDINGS
        if binding.settings_input_kind == "secret_value"
    )


def settings_deployment_source_names() -> Mapping[str, str]:
    """返回 Settings 字段到操作员实际可定位部署来源键的映射。

    返回:
        Mapping[str, str]: 普通字段映射到规范 ``LYRAFLOCK_AI_*``；Secret 与凭证路径字段映射到宿主
            ``*_HOST_FILE`` 键。
    """

    result = {field_name: config_environment_name(field_name) for field_name in Settings.model_fields}
    secret_field_bindings = {
        binding.settings_field_name: binding.host_environment_name for binding in DEPLOYMENT_SECRET_BINDINGS
    }
    result.update(secret_field_bindings)
    result["plugin_configuration_file"] = "PLUGIN_CONFIGURATION_HOST_FILE"
    return MappingProxyType(result)


def validate_build_repository_sources(deployment_values: Mapping[str, str]) -> None:
    """校验中央仍登记的构建仓库 URL，不把宿主资产位置带入运行环境。

    参数:
        deployment_values（Mapping[str, str]）表示严格解析后的部署 env。

    异常:
        ComposeDeploymentContractError: URL scheme、userinfo、query、fragment、host 或控制字符不安全时抛出。
    """

    for spec in DEPLOYMENT_INPUT_SPECS:
        if spec.value_kind != "build_source":
            continue
        value = deployment_values.get(spec.name, "")
        try:
            normalized = spec.parse(value)
        except (TypeError, ValueError) as exc:
            raise ComposeDeploymentContractError(f"{spec.name} 未通过 DeploymentInputSpec 构建源合同") from exc
        if normalized != value:
            raise ComposeDeploymentContractError(f"{spec.name} 不是规范构建源文本")


def _resolve_deployment_host_files(
    env_file: Path,
    deployment_values: Mapping[str, str],
    names: Sequence[str],
) -> Mapping[str, Path]:
    """按各自绑定的环境键解析宿主文件；相对路径只能落在部署 env 所在目录内。"""

    if not env_file.is_absolute():
        raise ComposeDeploymentContractError("部署 env 文件路径必须是绝对路径")
    parent = Path(os.path.normpath(str(env_file.parent)))
    result: dict[str, Path] = {}
    for name in names:
        raw = deployment_values.get(name, "")
        if not raw or raw != raw.strip() or any(character in raw for character in "\x00\r\n"):
            raise ComposeDeploymentContractError(f"{name} 必须是非空本地路径")
        candidate = Path(raw)
        normalized = Path(os.path.normpath(str(candidate if candidate.is_absolute() else parent / candidate)))
        if not normalized.is_absolute():
            raise ComposeDeploymentContractError(f"{name} 无法解析为绝对路径")
        if not candidate.is_absolute():
            try:
                normalized.relative_to(parent)
            except ValueError as exc:
                raise ComposeDeploymentContractError(f"{name} 相对路径不得逃逸 env 目录") from exc
        result[name] = normalized
    return MappingProxyType(result)


def resolve_compose_host_files(
    env_file: Path,
    deployment_values: Mapping[str, str],
) -> Mapping[str, Path]:
    """从已验证的部署值解析中央 Secret 绑定，返回环境键到词法绝对路径的只读映射。

    env_file 必须绝对；相对 Secret 路径只以其父目录为锚点。输入为空、含控制字符或相对路径
    逃逸该目录时抛出 ComposeDeploymentContractError。
    """
    return _resolve_deployment_host_files(
        env_file, deployment_values, tuple(binding.host_environment_name for binding in DEPLOYMENT_SECRET_BINDINGS),
    )


def resolve_edge_tls_host_files(
    env_file: Path,
    deployment_values: Mapping[str, str],
) -> Mapping[str, Path]:
    """从已验证的部署值解析中央 TLS 绑定，返回环境键到独立证书、私钥词法绝对路径的只读映射。

    env_file 必须绝对；相对路径只以其父目录为锚点。输入为空、含控制字符、相对路径逃逸或
    证书与私钥共用文件时抛出 ComposeDeploymentContractError。
    本函数只解析路径；TLS 文件权限由边缘运行预检验证，不并入 backend Secret 权限合同。
    """

    result = _resolve_deployment_host_files(
        env_file, deployment_values, tuple(binding.host_environment_name for binding in DEPLOYMENT_TLS_BINDINGS),
    )
    if len(set(result.values())) != len(DEPLOYMENT_TLS_BINDINGS):
        raise ComposeDeploymentContractError("gateway TLS 证书与私钥必须使用独立宿主文件")
    return result


def load_rendered_compose_config(compose_config_file: Path) -> dict[str, object]:
    """有界读取 Compose 渲染结果，拒绝重复键和非有限数值。

    参数:
        compose_config_file（Path）表示 ``docker compose config --format json`` 输出文件。

    返回:
        dict[str, object]: 顶层 object。

    异常:
        ComposeDeploymentContractError: 文件缺失、超限、编码、重复键、JSON 或顶层类型非法时抛出。
    """

    try:
        raw = read_stable_bounded_file(
            compose_config_file,
            maximum_bytes=_MAX_COMPOSE_CONFIG_BYTES,
            label="Compose 渲染结果",
        )
    except EdgeSecurityError as exc:
        raise ComposeDeploymentContractError(str(exc)) from exc
    try:
        value = loads_strict_json(raw.decode("utf-8"))
    except (UnicodeDecodeError, StrictJsonError) as exc:
        raise ComposeDeploymentContractError("Compose 渲染结果不是合法 UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise ComposeDeploymentContractError("Compose 渲染结果顶层必须是 object")
    return value


def validated_compose_runtime_environment(
    *,
    compose_config_file: Path,
    env_file: Path,
    deployment_values: Mapping[str, str],
    host_files: Mapping[str, Path],
    build_metadata: ComposeBuildMetadata,
    instance_root: Path,
    storage_generation_ref: str | None = None,
    runtime_topology: RuntimeTopologyProjection = _FROZEN_RUNTIME_TOPOLOGY,
    backend_healthcheck_interval_seconds: int | None = None,
    gateway_exposure_mode: ComposeGatewayExposureMode = ComposeGatewayExposureMode.PRODUCTION,
    knowledge_query_binding: Mapping[str, Any] | None = None,
    application_root: Path | None = None,
) -> dict[str, str]:
    """验证完整单实例 Compose 结构并返回 backend 真实环境。

    参数:
        compose_config_file（Path）表示真实 Compose JSON。
        env_file（Path）表示部署 env 路径，用于绑定 Secret 相对路径。
        deployment_values（Mapping[str, str]）表示已闭合的部署 env 值。
        host_files（Mapping[str, Path]）表示由同一 env 解析的登记宿主 Secret 路径。
        build_metadata（ComposeBuildMetadata）表示同次渲染的提交与构建时间。
        instance_root（Path）表示审计和备份挂载必须归属的稳定实例根。
        storage_generation_ref（str | None）表示可选外层冻结代次；提供时必须等于 Settings 部署值。
        runtime_topology（RuntimeTopologyProjection）表示待校验 Compose 应实现的正式或候选拓扑。
        backend_healthcheck_interval_seconds（int | None）表示候选策略登记的快速探针间隔；
            为空时使用 backend 运行规格的稳定间隔。
        gateway_exposure_mode（ComposeGatewayExposureMode）表示正式固定发布端口或候选 loopback
            原子临时端口的显式校验职责；默认只接受正式发布合同。

    返回:
        dict[str, str]: 精确覆盖 Settings Compose 环境键的 backend 环境副本。

    异常:
        ComposeDeploymentContractError: 路径、服务、镜像、构建、环境、Secret、挂载、网络、健康检查、
            资源加固或发布端口任一漂移时抛出。
    """

    if not env_file.is_absolute() or not instance_root.is_absolute():
        raise ComposeDeploymentContractError("Compose 预检路径必须全部是绝对路径")
    input_roles = deployment_input_specs_by_role()
    derived_inputs = deployment_input_specs_by_derived_value_kind()
    if (
        build_metadata.instance_id is not None
        and deployment_values.get(derived_inputs["deployment_instance_id"].name) != build_metadata.instance_id
    ):
        raise ComposeDeploymentContractError("部署环境与冻结实例身份不一致")
    instance_root_name = input_roles["instance_root"].name
    configured_instance_root = _absolute_deployment_path(deployment_values, instance_root_name)
    if configured_instance_root != Path(os.path.normpath(str(instance_root))):
        raise ComposeDeploymentContractError(f"{instance_root_name} 与预检稳定实例根不一致")
    application_state_name = derived_inputs["application_state"].name
    generation_name = derived_inputs["storage_generation"].name
    application_state = _absolute_deployment_path(deployment_values, application_state_name)
    generation_ref = deployment_values.get(generation_name, "")
    if not is_managed_storage_reference(generation_ref) or (
        storage_generation_ref is not None and generation_ref != storage_generation_ref
    ):
        raise ComposeDeploymentContractError("应用存储代次与外层冻结值不一致")
    if application_state != configured_instance_root / LOCAL_STATE_PATH:
        raise ComposeDeploymentContractError("应用状态挂载必须绑定唯一 backup.key 根，不能挂载 PGDATA")
    expected_host_files = resolve_compose_host_files(env_file, deployment_values)
    if dict(host_files) != dict(expected_host_files):
        raise ComposeDeploymentContractError("宿主 Secret 路径投影不一致")
    edge_tls_host_files = resolve_edge_tls_host_files(env_file, deployment_values)

    compose = load_rendered_compose_config(compose_config_file)
    _require_exact_keys(compose, {"name", "services", "networks", "secrets"}, "Compose 顶层")
    if compose.get("name") != _compose_project_name(deployment_values):
        raise ComposeDeploymentContractError("Compose 项目名与部署身份不一致")
    services = _required_mapping(compose, "services", "Compose services")
    backend_name = runtime_topology.backend.compose_service_name
    gateway_name = runtime_topology.gateway.compose_service_name
    _require_exact_keys(services, {backend_name, gateway_name}, "Compose services")
    backend = _required_mapping(services, backend_name, "backend service")
    gateway = _required_mapping(services, gateway_name, "gateway service")
    knowledge = None
    if knowledge_query_binding is not None:
        if application_root is None:
            raise ComposeDeploymentContractError("知识查询预检缺少冻结 release 根")
        knowledge = knowledge_query_compose_fragment(
            knowledge_query_binding,
            DeploymentReleaseLayout(application_root),
            network_addresses=knowledge_query_network_addresses(
                knowledge_query_binding,
                candidate=gateway_exposure_mode is ComposeGatewayExposureMode.CANDIDATE_LOOPBACK_EPHEMERAL,
            ),
        )
    backend_environment = _required_string_mapping(backend, "environment", "backend environment")
    lock_environment = config_environment_name("model_resource_lock_directory")
    if (
        knowledge is not None
        and backend_environment.get(config_environment_name("model_gateway_provider_ref"))
        and backend_environment.get(lock_environment) != str(MODEL_RESOURCE_LOCK_DIRECTORY_PATH)
    ):
        raise ComposeDeploymentContractError("受管知识查询必须与评测共用正式模型资源锁目录")
    expected_backend_names = runtime_deployment_environment_names(ConfigDeploymentTarget.COMPOSE)
    if frozenset(backend_environment) != expected_backend_names:
        raise ComposeDeploymentContractError("backend 运行环境键全集与 Settings 元数据不一致")
    _validate_backend_environment(
        backend_environment,
        deployment_values=deployment_values,
        build_metadata=build_metadata,
        runtime_topology=runtime_topology,
    )
    _validate_secret_topology(
        compose,
        backend,
        gateway,
        expected_host_files,
        project_name=_compose_project_name(deployment_values),
    )
    _validate_images(
        backend,
        gateway,
        deployment_values,
        build_metadata,
        runtime_topology=runtime_topology,
    )
    plugin_file = _absolute_deployment_path(deployment_values, "PLUGIN_CONFIGURATION_HOST_FILE")
    plugin_root = _absolute_deployment_path(deployment_values, "PLUGIN_CONFIGURATION_HOST_ROOT")
    if plugin_file.name != "plugins.json" or plugin_file.parent != plugin_root:
        raise ComposeDeploymentContractError("插件配置目录必须由宿主文件路径唯一派生")
    _validate_runtime_services(
        backend,
        gateway,
        instance_root=configured_instance_root,
        application_state=application_state,
        plugin_configuration_root=plugin_root,
        public_bindings=(_public_bindings(deployment_values)
                         if gateway_exposure_mode is ComposeGatewayExposureMode.PRODUCTION else ()),
        edge_source_cidrs=deployment_values[EDGE_RUNTIME_POLICY.acl.source_cidr_environment],
        edge_tls_host_files=edge_tls_host_files,
        runtime_topology=runtime_topology,
        backend_healthcheck_interval_seconds=backend_healthcheck_interval_seconds,
        gateway_exposure_mode=gateway_exposure_mode,
        knowledge=knowledge,
        instance_id=build_metadata.instance_id,
    )
    _validate_network(
        compose,
        backend,
        gateway,
        runtime_topology=runtime_topology,
        knowledge=knowledge,
        instance_id=build_metadata.instance_id,
    )
    return dict(backend_environment)


def _validate_backend_environment(
    environment: Mapping[str, str],
    *,
    deployment_values: Mapping[str, str],
    build_metadata: ComposeBuildMetadata,
    runtime_topology: RuntimeTopologyProjection,
) -> None:
    """校验 backend 每个环境值来自唯一登记来源。

    参数:
        environment（Mapping[str, str]）表示 Compose 渲染后的 backend 环境。
        deployment_values（Mapping[str, str]）表示已解析的完整部署环境值。
        build_metadata（ComposeBuildMetadata）表示构建快照。
        runtime_topology（RuntimeTopologyProjection）表示 backend 端口等管理值的唯一拓扑来源。

    异常:
        ComposeDeploymentContractError: 任一值被 Compose 重绑、Secret 目标或固定边界漂移时抛出。
    """

    operator_names = runtime_deployment_environment_names(ConfigDeploymentTarget.ENV_TEMPLATE)
    managed_settings = _compose_managed_setting_values(
        runtime_topology,
        build_metadata,
        deployment_values,
    )
    secret_names = {contract.runtime_environment_name for contract in DEPLOYMENT_SECRET_BINDINGS}
    consumed_names = (
        set(operator_names) | set(managed_settings) | set(_MANAGED_BACKEND_DEPLOYMENT_VALUES) | secret_names
    )
    expected_names = runtime_deployment_environment_names(ConfigDeploymentTarget.COMPOSE)
    if consumed_names != set(expected_names):
        raise ComposeDeploymentContractError("backend 环境值来源未与 Settings 元数据和部署绑定形成唯一闭集")
    for name in operator_names:
        expected = deployment_values.get(name)
        if expected is None or environment.get(name) != expected:
            raise ComposeDeploymentContractError(f"backend 操作员配置被 Compose 重绑: {name}")
    for name, expected in managed_settings.items():
        if environment.get(name) != expected:
            raise ComposeDeploymentContractError(f"backend Compose 管理值漂移: {name}")
    for name, deployment_name in _MANAGED_BACKEND_DEPLOYMENT_VALUES.items():
        if environment.get(name) != deployment_values[deployment_name]:
            raise ComposeDeploymentContractError(f"backend Compose 部署值漂移: {name}")
    for contract in DEPLOYMENT_SECRET_BINDINGS:
        expected = str(DEPLOYMENT_CONTAINER_FILESYSTEM.secret_target(contract.target_name))
        if environment.get(contract.runtime_environment_name) != expected:
            raise ComposeDeploymentContractError(f"backend Secret 文件入口漂移: {contract.runtime_environment_name}")


def _validate_secret_topology(
    compose: Mapping[str, object],
    backend: Mapping[str, object],
    gateway: Mapping[str, object],
    host_files: Mapping[str, Path],
    *,
    project_name: str,
) -> None:
    """校验中央登记 Secret 只挂载 backend 且宿主文件绑定精确。

    参数:
        compose（Mapping[str, object]）表示完整 Compose object。
        backend（Mapping[str, object]）表示唯一承载应用 Secret 与备份密钥的后端服务。
        gateway（Mapping[str, object]）表示不挂载任何应用 Secret 的 HTTPS 网关服务。
        host_files（Mapping[str, Path]）表示预期宿主文件绝对路径。
        project_name（str）表示已经由部署身份合同验证的 Compose 项目名，用于校验 Compose 渲染器
            派生的运行时 Secret 名称。

    异常:
        ComposeDeploymentContractError: 资源集合、宿主文件或服务挂载出现缺失、复用或额外项时抛出。
    """

    secrets = _required_mapping(compose, "secrets", "Compose secrets")
    active_bindings = tuple(contract for contract in DEPLOYMENT_SECRET_BINDINGS
                            if contract.host_environment_name in host_files)
    expected_sources = {contract.compose_source_name for contract in active_bindings}
    _require_exact_keys(secrets, expected_sources, "Compose secrets")
    for contract in active_bindings:
        definition = _required_mapping(
            secrets,
            contract.compose_source_name,
            "Compose secret definition",
        )
        definition_keys = set(definition)
        if definition_keys not in ({"file"}, {"file", "name"}):
            raise ComposeDeploymentContractError(f"Compose secret {contract.compose_source_name} 字段全集漂移")
        if "name" in definition:
            expected_runtime_name = f"{project_name}_{contract.compose_source_name}"
            if definition.get("name") != expected_runtime_name:
                raise ComposeDeploymentContractError(f"Compose Secret 运行时名称漂移: {contract.compose_source_name}")
        actual_file = Path(os.path.normpath(str(definition.get("file", ""))))
        if actual_file != host_files[contract.host_environment_name]:
            raise ComposeDeploymentContractError(f"Compose Secret 宿主文件漂移: {contract.compose_source_name}")
    raw_mounts = backend.get("secrets")
    if not isinstance(raw_mounts, list) or len(raw_mounts) != len(active_bindings):
        raise ComposeDeploymentContractError("backend Secret 挂载集合不完整")
    actual_mounts: set[tuple[str, str]] = set()
    for item in raw_mounts:
        if not isinstance(item, Mapping) or set(item) - {"source", "target", "uid", "gid", "mode"}:
            raise ComposeDeploymentContractError("backend Secret 挂载结构非法")
        source = item.get("source")
        target = item.get("target")
        if not isinstance(source, str) or not isinstance(target, str):
            raise ComposeDeploymentContractError("backend Secret 挂载的 source/target 必须是文本")
        actual_mounts.add((source, target))
    expected_mounts = {(contract.compose_source_name, contract.target_name) for contract in active_bindings}
    if actual_mounts != expected_mounts:
        raise ComposeDeploymentContractError("backend Secret 挂载的 source/target 集合漂移")
    if gateway.get("secrets") not in (None, []):
        raise ComposeDeploymentContractError("gateway 不得挂载任何 Secret")


def _validate_images(
    backend: Mapping[str, object],
    gateway: Mapping[str, object],
    deployment_values: Mapping[str, str],
    metadata: ComposeBuildMetadata,
    *,
    runtime_topology: RuntimeTopologyProjection,
) -> None:
    """校验 Compose 登记服务只引用控制器预先构建的镜像。

    参数:
        backend（Mapping[str, object]）表示后端服务配置。
        gateway（Mapping[str, object]）表示网关服务配置。
        deployment_values（Mapping[str, str]）表示冻结构建身份。
        metadata（ComposeBuildMetadata）表示同次构建身份。
        runtime_topology（RuntimeTopologyProjection）表示服务名与镜像角色对应关系的唯一来源。

    异常:
        ComposeDeploymentContractError: 镜像身份漂移或 Compose 重新引入构建入口时抛出。
    """

    derived_inputs = deployment_input_specs_by_derived_value_kind()
    expected_build_values = {
        derived_inputs["build_commit"].name: metadata.build_commit,
        derived_inputs["build_time"].name: metadata.build_time,
        derived_inputs["build_recipe_digest"].name: metadata.build_recipe_digest,
        derived_inputs["image_tag"].name: metadata.image_tag,
    }
    for environment_name, expected in expected_build_values.items():
        if deployment_values.get(environment_name) != expected:
            raise ComposeDeploymentContractError(f"{environment_name} 与预检冻结构建身份不一致")

    services_by_role = {
        runtime_topology.backend.role.value: backend,
        runtime_topology.gateway.role.value: gateway,
    }
    for image_spec in DEPLOYMENT_IMAGE_SPECS:
        if not image_spec.compose_service:
            continue
        service_name = image_spec.role
        service = services_by_role.get(service_name)
        if service is None:
            raise ComposeDeploymentContractError(f"{service_name} 镜像角色没有运行拓扑服务")
        expected_image = f"{image_spec.repository}:{metadata.image_tag}"
        if service.get("image") != expected_image:
            raise ComposeDeploymentContractError(f"{service_name} 镜像引用与构建提交不一致")
        if "build" in service:
            raise ComposeDeploymentContractError(f"{service_name} 不得在部署 Compose 中保留第二构建入口")


def _validate_runtime_services(
    backend: Mapping[str, object],
    gateway: Mapping[str, object],
    *,
    instance_root: Path,
    application_state: Path,
    plugin_configuration_root: Path,
    public_bindings: tuple[tuple[str, str], ...],
    edge_source_cidrs: str,
    edge_tls_host_files: Mapping[str, Path],
    runtime_topology: RuntimeTopologyProjection,
    backend_healthcheck_interval_seconds: int | None,
    gateway_exposure_mode: ComposeGatewayExposureMode,
    knowledge: Mapping[str, Any] | None = None,
    instance_id: str | None = None,
) -> None:
    """校验端口、写挂载、健康检查、依赖与容器加固。

    参数:
        backend（Mapping[str, object]）表示不得发布宿主端口的后端运行服务。
        gateway（Mapping[str, object]）表示唯一发布工作台 HTTPS 端口的网关服务。
        instance_root（Path）表示审计与备份宿主根。
        application_state（Path）表示 只含应用 backup.key 的固定状态根。
        plugin_configuration_root（Path）表示宿主根控、向 backend 只读暴露的插件配置目录。
        public_bindings（tuple[tuple[str, str], ...]）表示精确的宿主 IPv4 与发布端口对集合。
        edge_source_cidrs（str）表示部署环境中允许访问网关的客户端来源集合。
        edge_tls_host_files（Mapping[str, Path]）表示独立解析的 gateway 证书与私钥宿主文件。
        runtime_topology（RuntimeTopologyProjection）表示端口、服务名和角色地址的唯一来源。
        backend_healthcheck_interval_seconds（int | None）表示候选快速探针间隔；
            为空时使用稳定运行规格。
        gateway_exposure_mode（ComposeGatewayExposureMode）表示 gateway 端口必须匹配正式固定发布合同，
            或匹配候选固定 loopback 地址与 ``published=0`` 原子分配合同。
        instance_id（str | None）表示冻结实例身份；各服务必须携带相同的唯一归属标签。

    异常:
        ComposeDeploymentContractError: 运行边界或资源加固任一漂移时抛出。
    """

    image_specs = deployment_image_specs_by_role()
    backend_runtime = image_specs[runtime_topology.backend.role.value].compose_runtime
    gateway_runtime = image_specs[runtime_topology.gateway.role.value].compose_runtime
    if backend_runtime is None or gateway_runtime is None:
        raise ComposeDeploymentContractError("运行拓扑服务缺少 Compose 运行规格")
    _validate_common_hardening(
        backend,
        service_name=runtime_topology.backend.compose_service_name,
        runtime=backend_runtime,
        healthcheck_interval_seconds=backend_healthcheck_interval_seconds,
        instance_id=instance_id,
    )
    _validate_common_hardening(
        gateway,
        service_name=runtime_topology.gateway.compose_service_name,
        runtime=gateway_runtime,
        instance_id=instance_id,
    )
    if backend.get("expose") != [str(runtime_topology.backend.internal_http_port)]:
        raise ComposeDeploymentContractError("backend expose 端口漂移")
    writable_directory_specs = compose_runtime_directory_specs()
    volumes = backend.get("volumes")
    knowledge_volumes = knowledge["services"]["backend"]["volumes"] if knowledge is not None else []
    if not isinstance(volumes, list) or len(volumes) != len(writable_directory_specs) + 2 + len(knowledge_volumes):
        raise ComposeDeploymentContractError("backend 必须精确挂载登记写目录、只读运行锁和只读插件配置目录")
    expected_writable_volumes: set[tuple[str, str]] = set()
    for spec in writable_directory_specs:
        source_kind, expected_target = spec.require_compose_binding()
        if source_kind is ComposeRuntimeSourceKind.INSTANCE_ROOT:
            expected_source = instance_root / spec.relative_path
        elif source_kind is ComposeRuntimeSourceKind.APPLICATION_STATE:
            expected_source = application_state
        else:
            raise ComposeDeploymentContractError("登记写目录缺少显式 Compose source 类型")
        expected_writable_volumes.add((str(expected_source), expected_target.as_posix()))
    expected_lock_volume = (
        str(instance_root / LOCAL_CONTROL_PATH / OPERATION_LOCK_FILE_NAME),
        OPERATION_LOCK_RUNTIME_TARGET.as_posix(),
    )
    actual_writable_volumes: set[tuple[str, str]] = set()
    actual_lock_volumes: set[tuple[str, str]] = set()
    for item in volumes:
        if not isinstance(item, Mapping) or item.get("type") != "bind":
            raise ComposeDeploymentContractError("backend 运行挂载必须是 bind object")
        bind = item.get("bind")
        if not isinstance(bind, Mapping) or bind.get("create_host_path") is not False:
            raise ComposeDeploymentContractError("backend bind 禁止 Compose 自动创建宿主目录")
        source = item.get("source")
        target = item.get("target")
        if not isinstance(source, str) or not isinstance(target, str):
            raise ComposeDeploymentContractError("backend bind source/target 必须是文本")
        binding = (os.path.normpath(source), target)
        if item.get("read_only") is True:
            actual_lock_volumes.add(binding)
        else:
            actual_writable_volumes.add(binding)
    normalized_expected_writable = {(os.path.normpath(source), target) for source, target in expected_writable_volumes}
    normalized_expected_lock = (
        os.path.normpath(expected_lock_volume[0]),
        expected_lock_volume[1],
    )
    if actual_writable_volumes != normalized_expected_writable:
        raise ComposeDeploymentContractError("backend 写挂载路径与活动应用实例不一致")
    expected_readonly = {
        normalized_expected_lock,
        (os.path.normpath(str(plugin_configuration_root)), str(PLUGIN_CONFIGURATION_RUNTIME_ROOT)),
    } | {
        (os.path.normpath(item["source"]), item["target"]) for item in knowledge_volumes
    }
    if actual_lock_volumes != expected_readonly:
        raise ComposeDeploymentContractError("backend 只读运行锁、插件配置或知识绑定挂载与稳定实例不一致")
    gateway_volumes = gateway.get("volumes")
    if not isinstance(gateway_volumes, list) or len(gateway_volumes) != 2:
        raise ComposeDeploymentContractError("gateway 必须精确只读挂载 TLS 证书与私钥")
    expected_tls_volumes = {
        (
            os.path.normpath(str(edge_tls_host_files[binding.host_environment_name])),
            binding.container_path,
        )
        for binding in DEPLOYMENT_TLS_BINDINGS
    }
    actual_tls_volumes: set[tuple[str, str]] = set()
    for item in gateway_volumes:
        if not isinstance(item, Mapping) or item.get("type") != "bind" or item.get("read_only") is not True:
            raise ComposeDeploymentContractError("gateway TLS 挂载必须是只读 bind object")
        bind = item.get("bind")
        if not isinstance(bind, Mapping) or bind.get("create_host_path") is not False:
            raise ComposeDeploymentContractError("gateway TLS bind 禁止自动创建宿主文件")
        source = item.get("source")
        target = item.get("target")
        if not isinstance(source, str) or not isinstance(target, str):
            raise ComposeDeploymentContractError("gateway TLS bind source/target 必须是文本")
        actual_tls_volumes.add((os.path.normpath(source), target))
    if actual_tls_volumes != expected_tls_volumes:
        raise ComposeDeploymentContractError("gateway TLS 证书或私钥挂载漂移")
    _validate_gateway_dependencies(gateway, runtime_topology=runtime_topology)
    ports = gateway.get("ports")
    if not isinstance(ports, list) or not ports or not all(isinstance(port, Mapping) for port in ports):
        raise ComposeDeploymentContractError("gateway 必须发布登记的结构化端口集合")
    allowed_port_keys = {"host_ip", "mode", "protocol", "published", "target"}
    if any(set(port) - allowed_port_keys for port in ports):
        raise ComposeDeploymentContractError("gateway 发布端口包含未登记字段")
    if gateway_exposure_mode is ComposeGatewayExposureMode.PRODUCTION:
        expected_bindings = set(public_bindings)
    elif gateway_exposure_mode is ComposeGatewayExposureMode.CANDIDATE_LOOPBACK_EPHEMERAL:
        allocation = _FROZEN_RUNTIME_TOPOLOGY.candidate_network.resolve(runtime_topology.network_subnet)
        if (
            backend_healthcheck_interval_seconds
            != _FROZEN_RUNTIME_TOPOLOGY.candidate_network.healthcheck_interval_seconds
            or edge_source_cidrs != str(allocation.bridge_gateway_source_network)
        ):
            raise ComposeDeploymentContractError("候选 gateway 暴露模式未绑定候选健康检查与 bridge 来源")
        expected_bindings = {(str(_FROZEN_RUNTIME_TOPOLOGY.candidate_network.edge_bind_address), "0")}
    else:
        raise ComposeDeploymentContractError("gateway 暴露模式不属于登记闭集")
    if (len(ports) != len(expected_bindings)
            or {(port.get("host_ip"), str(port.get("published"))) for port in ports} != expected_bindings
            or any(port.get("target") != runtime_topology.gateway.internal_http_port
                   or port.get("protocol", "tcp") != "tcp" for port in ports)):
        raise ComposeDeploymentContractError("gateway 发布绑定集合漂移")
    gateway_environment = _required_string_mapping(gateway, "environment", "gateway environment")
    expected_gateway_environment = {
        EDGE_RUNTIME_POLICY.acl.source_cidr_environment: edge_source_cidrs,
        **gateway_runtime.static_environment_mapping,
    }
    if gateway_environment != expected_gateway_environment:
        raise ComposeDeploymentContractError("gateway 环境必须精确绑定工作台客户端来源 CIDR 与内部可写目录")


def _validate_gateway_dependencies(
    gateway: Mapping[str, object],
    *,
    runtime_topology: RuntimeTopologyProjection,
) -> None:
    """校验 gateway 只在 backend 健康后启动，并收窄 Compose 默认字段投影。

    参数:
        gateway（Mapping[str, object]）表示真实 ``docker compose config`` 渲染出的网关服务。
        runtime_topology（RuntimeTopologyProjection）表示 backend 服务身份的唯一拓扑来源。

    异常:
        ComposeDeploymentContractError: 依赖服务、健康条件、默认布尔值或字段闭集漂移时抛出。

    安全不变量:
        Compose 版本可以省略长语法的规范默认值，也可以显式输出 ``required=true`` 或
        ``restart=false``；两种形式语义相同。除此之外不得接受额外依赖、未知字段、非布尔替代值，
        也不得允许 gateway 在 backend 未健康时启动或随 backend 更新被隐式重启。
    """

    dependencies = _required_mapping(gateway, "depends_on", "gateway depends_on")
    backend_name = runtime_topology.backend.compose_service_name
    _require_exact_keys(dependencies, {backend_name}, "gateway depends_on")
    backend_dependency = _required_mapping(
        dependencies,
        backend_name,
        "gateway backend dependency",
    )
    allowed_keys = {"condition", "required", "restart"}
    if set(backend_dependency) - allowed_keys:
        raise ComposeDeploymentContractError("gateway backend 依赖包含未登记字段")
    if backend_dependency.get("condition") != "service_healthy":
        raise ComposeDeploymentContractError("gateway 依赖必须等待 backend healthy")
    if "required" in backend_dependency and backend_dependency["required"] is not True:
        raise ComposeDeploymentContractError("gateway backend 依赖不得关闭 required")
    if "restart" in backend_dependency and backend_dependency["restart"] is not False:
        raise ComposeDeploymentContractError("gateway backend 依赖不得启用级联 restart")


def _validate_common_hardening(
    service: Mapping[str, object],
    *,
    service_name: str,
    runtime: DeploymentComposeRuntimeSpec,
    healthcheck_interval_seconds: int | None = None,
    instance_id: str | None = None,
) -> None:
    """校验登记长期服务完整的运行字段闭集与资源边界。

    参数:
        service（Mapping[str, object]）表示一个 Compose 服务。
        service_name（str）表示脱敏服务名。
        runtime（DeploymentComposeRuntimeSpec）表示该镜像角色登记的完整运行规格。
        healthcheck_interval_seconds（int | None）表示候选策略登记的快速探针间隔。
        instance_id（str | None）表示同次冻结实例身份；提供时必须具备唯一匹配的归属标签。

    异常:
        ComposeDeploymentContractError: 字段闭集、入口、权限、tmpfs、资源、日志、探针或生命周期漂移时抛出。
    """

    _require_exact_keys(
        service,
        set(runtime.compose_field_names) | ({"labels"} if instance_id is not None else set()),
        f"{service_name} service",
    )
    if instance_id is not None and service.get("labels") != {DEPLOYMENT_INSTANCE_LABEL: instance_id}:
        raise ComposeDeploymentContractError(f"{service_name} 实例归属标签漂移")
    try:
        expected = runtime.compose_runtime_projection(
            healthcheck_interval_seconds=healthcheck_interval_seconds,
        )
    except ValueError as exc:
        raise ComposeDeploymentContractError(f"{service_name} 健康探针策略非法") from exc
    for field, expected_value in expected.items():
        if service.get(field) != expected_value:
            raise ComposeDeploymentContractError(f"{service_name} {field} 与运行规格漂移")


def _validate_network(
    compose: Mapping[str, object],
    backend: Mapping[str, object],
    gateway: Mapping[str, object],
    *,
    runtime_topology: RuntimeTopologyProjection,
    knowledge: Mapping[str, Any] | None = None,
    instance_id: str | None = None,
) -> None:
    """校验项目私网或显式既有网络，以及登记服务静态 IP。

    参数:
        compose（Mapping[str, object]）表示完整 Compose object。
        backend（Mapping[str, object]）表示必须使用固定私网地址的后端服务。
        gateway（Mapping[str, object]）表示必须使用固定私网地址的网关服务。
        runtime_topology（RuntimeTopologyProjection）表示网络、子网与角色静态地址的唯一来源。
        instance_id（str | None）表示冻结实例身份，运行网络必须携带对应归属标签。

    异常:
        ComposeDeploymentContractError: 网络集合、driver、IPAM、服务成员或静态地址漂移时抛出。
    """

    networks = _required_mapping(compose, "networks", "Compose networks")
    network_name = runtime_topology.compose_network_name
    knowledge_networks = knowledge["networks"] if knowledge is not None else {}
    _require_exact_keys(networks, {network_name} | set(knowledge_networks), "Compose networks")
    for name, expected in knowledge_networks.items():
        actual = _required_mapping(networks, name, "knowledge external network")
        if (
            set(actual) not in ({"name", "external"}, {"name", "external", "ipam"})
            or actual.get("name") != expected["name"]
            or actual.get("external") is not True
            or actual.get("ipam", {}) != {}
        ):
            raise ComposeDeploymentContractError("知识查询网络必须精确引用既有 external 对象")
    network = _required_mapping(networks, network_name, "runtime network")
    if "external" in network:
        raise ComposeDeploymentContractError("运行网络必须由本实例创建")
    expected_labels = {DEPLOYMENT_INSTANCE_LABEL: instance_id} if instance_id is not None else None
    if network.get("labels") != expected_labels:
        raise ComposeDeploymentContractError("运行网络实例归属标签漂移")
    if network.get("driver") != runtime_topology.network_driver:
        raise ComposeDeploymentContractError("运行网络 driver 漂移")
    ipam = _required_mapping(network, "ipam", "runtime network ipam")
    if ipam.get("config") != [{"subnet": str(runtime_topology.network_subnet)}]:
        raise ComposeDeploymentContractError("运行网络子网漂移")
    services_by_role = {
        runtime_topology.backend.role: backend,
        runtime_topology.gateway.role: gateway,
    }
    for role, (endpoint, expected_address) in runtime_topology.service_bindings.items():
        service = services_by_role[role]
        service_networks = _required_mapping(
            service,
            "networks",
            f"{endpoint.compose_service_name} networks",
        )
        expected_ip = str(expected_address)
        expected_networks = {network_name: {"ipv4_address": expected_ip}}
        if role is runtime_topology.backend.role and knowledge is not None:
            expected_networks.update(knowledge["services"]["backend"]["networks"])
        if service_networks != expected_networks:
            raise ComposeDeploymentContractError(f"{endpoint.compose_service_name} 固定网络地址漂移")


def _public_bindings(values: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    """从宿主 ACL 同一解析器取得完整监听集合，供 Compose 闭集复核。"""
    from scripts.operations.edge_security.runtime import ProductionEdgeExposure, ProductionEdgeExposureError

    try:
        exposure = ProductionEdgeExposure.from_environment(values, EDGE_RUNTIME_POLICY.acl)
    except (KeyError, ProductionEdgeExposureError) as exc:
        raise ComposeDeploymentContractError("APP_PUBLIC_BINDINGS 或工作台客户端来源非法") from exc
    return tuple((str(address), str(port)) for address, port in exposure.bindings)


def _compose_project_name(values: Mapping[str, str]) -> str:
    """读取并验证 Compose 项目运行身份。

    参数:
        values（Mapping[str, str]）表示部署 env。

    返回:
        str: 可与渲染结果、Docker label、验收和精确清理共同绑定的项目名称。

    异常:
        ComposeDeploymentContractError: 名称缺失、不符合 Compose 字符约束或超过 63 字符时抛出。
    """

    environment_name = EDGE_RUNTIME_POLICY.compose.project_environment
    raw = values.get(environment_name, "")
    try:
        return validated_docker_compose_project_name(raw)
    except ValueError as exc:
        raise ComposeDeploymentContractError(f"{environment_name} 不是安全 Compose 项目名") from exc


def _absolute_deployment_path(values: Mapping[str, str], key: str) -> Path:
    """读取一个不含控制字符的绝对部署目录路径。

    参数:
        values（Mapping[str, str]）表示部署 env。
        key（str）表示中央部署输入规格登记的绝对路径环境键。

    返回:
        Path: 词法规范绝对路径。

    异常:
        ComposeDeploymentContractError: 值缺失、相对、含控制字符或点段规范后不绝对时抛出。
    """

    raw = values.get(key, "")
    if not raw or raw != raw.strip() or any(character in raw for character in "\x00\r\n"):
        raise ComposeDeploymentContractError(f"{key} 必须是绝对本地路径")
    path = Path(os.path.normpath(raw))
    if not path.is_absolute():
        raise ComposeDeploymentContractError(f"{key} 必须是绝对本地路径")
    return path


def _required_mapping(
    container: Mapping[str, object],
    key: str,
    label: str,
) -> Mapping[str, object]:
    """读取必需 object 字段。

    参数:
        container（Mapping[str, object]）表示父 object。
        key（str）表示字段名。
        label（str）表示脱敏错误定位。

    返回:
        Mapping[str, object]: 对应 object。

    异常:
        ComposeDeploymentContractError: 字段缺失或不是 object 时抛出。
    """

    value = container.get(key)
    if not isinstance(value, Mapping):
        raise ComposeDeploymentContractError(f"{label} 必须是 object")
    return value


def _required_string_mapping(
    container: Mapping[str, object],
    key: str,
    label: str,
) -> dict[str, str]:
    """读取键值均为文本的必需 object。

    参数:
        container（Mapping[str, object]）表示父 object。
        key（str）表示字段名。
        label（str）表示脱敏错误定位。

    返回:
        dict[str, str]: 独立文本映射。

    异常:
        ComposeDeploymentContractError: object 任一键或值不是文本时抛出。
    """

    value = _required_mapping(container, key, label)
    if any(not isinstance(name, str) or not isinstance(item, str) for name, item in value.items()):
        raise ComposeDeploymentContractError(f"{label} 必须是 string-to-string object")
    return {str(name): str(item) for name, item in value.items()}


def _require_exact_keys(container: Mapping[str, object], expected: set[str], label: str) -> None:
    """要求 object 字段集合精确等于闭集。

    参数:
        container（Mapping[str, object]）表示待检查 object。
        expected（set[str]）表示允许且必需字段全集。
        label（str）表示脱敏错误定位。

    异常:
        ComposeDeploymentContractError: 缺失或多出任一字段时抛出。
    """

    if set(container) != expected:
        raise ComposeDeploymentContractError(f"{label} 字段全集漂移")
