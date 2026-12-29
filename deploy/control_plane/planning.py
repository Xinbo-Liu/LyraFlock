"""从 Profile、源码与宿主事实构造不可变部署计划并核对安装前提。"""

from __future__ import annotations

import dataclasses
import hashlib
import ipaddress
import json
import os
import re
import stat
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any, Final

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_DEFAULT_COMMAND_NAME,
    DEPLOYMENT_INPUT_SPECS,
    DEPLOYMENT_PROFILE_SCHEMA,
    DEPLOYMENT_SECRET_BINDINGS,
    DEPLOYMENT_TLS_BINDINGS,
    DeploymentInputRole,
    DeploymentSecretBinding,
    DeploymentTlsBinding,
    deployment_edge_exposure_specs,
    deployment_input_specs_by_derived_value_kind,
    deployment_input_specs_by_name,
    deployment_input_specs_by_role,
    deployment_secret_bindings_by_field,
    parse_runtime_configuration_deployment,
)
from agent_contracts.deployment.container import (
    DEPLOYMENT_BUILD_RECIPE_SPEC,
    DEPLOYMENT_IMAGE_SPECS,
)
from agent_contracts.deployment.instance import (
    DEPLOYMENT_INSTANCE_BINDING_SCHEMA,
    DEPLOYMENT_INSTANCE_LABEL,
    DeploymentInstanceIdentity,
)
from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.layout import (
    DeploymentLayout,
    DeploymentReleaseLayout,
    InstallationLayout,
)
from agent_contracts.deployment.package import DeploymentPackage
from agent_contracts.deployment.python_runtime import (
    RELEASE_IDENTITY_PATH,
    PythonRuntimeContractError,
    load_python_runtime_requirement_document,
)
from agent_contracts.deployment.release import (
    DEPLOYMENT_IDENTITY_POLICY,
    DEPLOYMENT_PLAN_MODES,
    DEPLOYMENT_PROJECT_NAME_POLICY,
    DEPLOYMENT_RELEASE_INPUT_SPECS,
    deployment_file_tree_digest,
    deployment_release_input_specs_by_digest_key,
)
from agent_contracts.deployment.runtime_layout import (
    LOCAL_STATE_PATH,
    STORAGE_GENERATION_CONTROL_PATH,
)
from agent_contracts.deployment.storage.schema import (
    SchemaIdentity,
)
from agent_contracts.deployment.supply_chain import (
    SupplyChainLock,
    parse_supply_chain_lock_document,
)
from agent_contracts.runtime_topology import (
    CandidateNetworkAllocation,
    CandidateNetworkPolicy,
    RuntimeTopologyContract,
    RuntimeTopologyProjection,
    load_runtime_topology,
    load_runtime_topology_document,
    load_runtime_topology_projection,
)
from deploy.bounded_subprocess import RegisteredPythonExecutable
from deploy.control_plane.contracts import (
    _SAFE_REF_PATTERN,
    PACKAGE_PLAN_SCHEMA,
    PLAN_SCHEMA,
    RUN_SCHEMA,
    SUPPORTED_PLAN_SCHEMAS,
    CommandRunner,
    CompletedCommand,
    DeploymentControlError,
    DeploymentPlanContext,
    DeploymentRunStatus,
    Diagnostic,
    NetworkOccupation,
    ProfileContract,
    _InstallPlanHistoryEntry,
    _InstallPlanHistorySnapshot,
    plan_package_input,
)
from deploy.control_plane.diagnostics import (
    control_error,
    diagnostic_locations,
)
from deploy.control_plane.instance import load_release_instance_binding, project_instance
from deploy.control_plane.knowledge_query import capture_knowledge_query_binding, knowledge_compose_bytes
from deploy.control_plane.local_io import (
    PLAN_ID_HEX_LENGTH,
    SHA256_HEX_PATTERN,
    atomic_write,
    file_state_digest,
    load_json_file,
    parse_env_file,
    path_entry_exists,
    read_entire_stable_file,
    render_env,
    sha256_bytes,
    validate_control_python_runtime,
    validate_source_parent_chain,
)
from deploy.control_plane.state_store import (
    OBSERVATION_CHECKPOINT_SECONDS,
    OBSERVATION_SECONDS,
    DeploymentIndexSnapshot,
    active_release_path,
    active_storage_binding,
    install_plan_history_snapshot,
    install_storage_recovery_state,
    load_registered_plan,
    load_registered_run,
    plan_history_digest,
    registered_candidate_network,
    registered_pointer_path,
    registered_release_input_path,
)
from deploy.edge_public_identity import (
    EdgePublicIdentityError,
    EdgePublicIdentityMaterial,
    load_edge_public_identity,
)
from deploy.host_file_security import (
    canonical_directory_metadata as _canonical_directory_metadata,
)
from deploy.host_file_security import (
    is_root_exclusive_entry as _is_root_exclusive_entry,
)
from deploy.host_file_security import (
    validate_root_exclusive_directory_chain as _validate_root_exclusive_directory_chain,
)
from deploy.host_file_security import (
    validate_root_protected_directory_chain as _validate_root_protected_directory_chain,
)
from deploy.json_contract import canonical_json_bytes
from deploy.network_inventory import docker_bridge_device, is_docker_bridge_route
from deploy.plugin_configuration_files import require_plugin_configuration_files
from deploy.protected_instances import check_protected_instances
from scripts.common.install_source_identity import git_hidden_entries_match_commit, verify_git_source_metadata
from scripts.common.source_archive import is_source_archive, verify_source_archive
from scripts.common.systemd_properties import systemd_property_value
from scripts.operations.edge_security import install as edge_install
from scripts.operations.edge_security.local_bind import (
    LocalEndpointBindError,
    assert_tcp_endpoint_bindable,
)
from scripts.operations.edge_security.runtime import (
    EdgeRuntimePolicyDocument,
    EdgeSecurityError,
    ProductionEdgeExposure,
    ProductionEdgeExposureError,
    ProductionEdgeExposureField,
    host_control_environment,
    load_edge_runtime_policy_document,
)

DOCKER_IMAGE_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")
COMPOSE_PROJECT_LABEL: Final[str] = "com.docker.compose.project"
COMPOSE_SERVICE_LABEL: Final[str] = "com.docker.compose.service"
COMPOSE_NETWORK_LABEL: Final[str] = "com.docker.compose.network"
_HOST_IPV4_ROUTE_QUERY: Final[tuple[str, ...]] = (
    "ip",
    "-4",
    "-j",
    "route",
    "show",
    "table",
    "all",
)
BUILDER_MAX_USED_SPACE: Final[str] = "8gb"
BUILDER_RESERVED_SPACE: Final[str] = "2gb"


def _validate_runtime_policy_projections(
    source_root: Path,
    policy_document: EdgeRuntimePolicyDocument,
    *,
    release_identity_schema: str,
) -> EdgeRuntimePolicyDocument:
    """校验类型化策略与中央路径、拓扑、配置和 TLS 绑定的单向投影。

    参数:
        source_root（Path）表示包含冻结 release 输入的源码根。
        policy_document（EdgeRuntimePolicyDocument）表示已经完成字段和值校验的类型化策略。
        release_identity_schema（str）表示同一 release 身份文件声明并已通过职责边界验证的 Schema。

    返回:
        EdgeRuntimePolicyDocument: 中央投影全部闭合的原类型化策略文档。

    异常:
        DeploymentControlError: Compose、ACL 或 TLS 单向投影发生漂移时抛出。
    """

    release_layout = DeploymentReleaseLayout(source_root)
    compose_policy = policy_document.policy.compose
    topology_path = release_input_path(
        source_root,
        "runtime_topology_digest",
    )
    try:
        topology_document = load_runtime_topology_document(topology_path)
    except (OSError, ValueError) as exc:
        raise control_error(
            "RUNTIME_POLICY_COMPOSE_PROJECTION_DRIFT",
            "runtime-policy.compose",
            "边缘策略引用的 release 拓扑无法按其登记 Schema 解析",
            "恢复该 release 的策略与拓扑版本化投影",
            human_locations=diagnostic_locations(exc, topology_path),
        ) from exc
    compose_project_input = deployment_input_specs_by_derived_value_kind().get("compose_project")
    expected_compose_projection = (
        compose_project_input.name if compose_project_input is not None else None,
        release_layout.resolved_environment.relative_to(source_root),
        release_input_path(
            source_root,
            "compose_digest",
        ).relative_to(source_root),
        release_layout.production_compose_override.relative_to(source_root),
        topology_path.relative_to(source_root),
        topology_document.schema,
        topology_document.projection.backend.role.value,
        topology_document.projection.gateway.role.value,
        release_layout.knowledge_compose.relative_to(source_root),
        release_input_path(
            source_root,
            "release_identity_digest",
        ).relative_to(source_root),
        release_identity_schema,
    )
    actual_compose_projection = (
        compose_policy.project_environment,
        compose_policy.environment_file,
        compose_policy.compose_file,
        compose_policy.production_override_file,
        compose_policy.topology_file,
        compose_policy.topology_schema,
        compose_policy.backend_role,
        compose_policy.gateway_role,
        compose_policy.knowledge_query_file,
        compose_policy.release_identity_file,
        compose_policy.release_identity_schema,
    )
    if actual_compose_projection != expected_compose_projection:
        raise control_error(
            "RUNTIME_POLICY_COMPOSE_PROJECTION_DRIFT",
            "runtime-policy.compose",
            "边缘策略 Compose 路径或项目环境键与中央部署契约不一致",
            "从 DeploymentLayout、DeploymentInputSpec 和 release 输入规格恢复策略投影",
        )
    role_specs = deployment_input_specs_by_role()
    acl_policy = policy_document.policy.acl
    expected_acl_projection = (role_specs["edge_source_cidrs"].name, role_specs["public_bindings"].name)
    if acl_policy.exposure_environment_names != expected_acl_projection:
        raise control_error(
            "RUNTIME_POLICY_ACL_PROJECTION_DRIFT",
            "runtime-policy.acl",
            "边缘策略 ACL 环境键与中央部署输入职责不一致",
            "从 DeploymentInputSpec 职责恢复 runtime-policy 投影",
        )
    tls = policy_document.policy.tls
    for binding in DEPLOYMENT_TLS_BINDINGS:
        if (
            getattr(tls, binding.policy_host_environment_field, None) != binding.host_environment_name
            or getattr(tls, binding.policy_container_path_field, None) != binding.container_path
            or getattr(tls, binding.policy_host_mode_field, None) != binding.host_mode
            or getattr(tls, binding.policy_max_bytes_field, None) != binding.max_bytes
            or getattr(tls, binding.policy_gateway_owner_field, None) is not binding.requires_gateway_user_owner
        ):
            raise control_error(
                "RUNTIME_POLICY_TLS_PROJECTION_DRIFT",
                f"runtime-policy.tls.{binding.role}",
                "边缘策略 TLS 投影与中央绑定不一致",
                "从 DeploymentTlsBinding 恢复 runtime-policy 投影",
            )
    return policy_document


def load_release_runtime_policy(
    release_root: Path,
) -> EdgeRuntimePolicyDocument:
    """加载 release 的运行策略，核对当前 Schema、发布身份与中央路径投影。

    返回已校验的类型化策略；策略或发布身份无法解析、Schema 不受支持或投影不一致时，
    抛出 ``DeploymentControlError``。
    """

    policy_path = release_input_path(release_root, "runtime_policy_digest")
    try:
        policy_document = load_edge_runtime_policy_document(policy_path)
    except (EdgeSecurityError, OSError, ValueError) as exc:
        raise control_error(
            "RUNTIME_POLICY_INVALID",
            "runtime-policy.json",
            "边缘运行策略未通过唯一类型化加载器",
            "修复 runtime-policy 真源的闭集、路径和生命周期字段",
            human_locations=diagnostic_locations(exc, policy_path),
        ) from exc
    release_identity_path = release_input_path(release_root, "release_identity_digest")
    try:
        release_identity_schema = load_python_runtime_requirement_document(release_root).schema
    except (OSError, PythonRuntimeContractError) as exc:
        raise control_error(
            "RUNTIME_POLICY_COMPOSE_PROJECTION_DRIFT",
            "runtime-policy.compose",
            "边缘策略引用的 release 身份无法按当前 Schema 解析",
            "恢复该 release 的策略与发布身份投影",
            human_locations=diagnostic_locations(exc, release_identity_path),
        ) from exc
    return _validate_runtime_policy_projections(
        release_root,
        policy_document,
        release_identity_schema=release_identity_schema,
    )


def deployment_host_control_environment(
    policy_document: EdgeRuntimePolicyDocument,
) -> Mapping[str, str]:
    """从当前 release 的已校验策略构造独立的宿主命令环境。

    返回的映射仅包含策略 PATH、固定 UTF-8 locale 与本地 Docker context，不继承调用者变量。
    PATH 必须由非空、互不重复的规范绝对目录组成，否则抛出 ``DeploymentControlError``。
    """

    try:
        return host_control_environment(
            policy_document.policy.systemd.control_path,
        )
    except EdgeSecurityError as exc:
        raise control_error(
            "CONTROL_ENVIRONMENT_INVALID",
            "runtime-policy.systemd.control_path",
            "宿主命令环境未形成策略登记的最小闭集",
            "恢复 runtime-policy 登记的受信绝对命令目录",
        ) from exc


def _tls_host_file_names() -> Mapping[str, str]:
    """从中央 TLS 绑定目录派生宿主环境键与规范文件名。

    返回:
        Mapping[str, str]: 每个宿主 TLS 环境键对应的规范文件名。
    """

    return {binding.host_environment_name: binding.canonical_file_name for binding in DEPLOYMENT_TLS_BINDINGS}


def _required_mapping(
    value: Mapping[str, Any],
    key: str,
    *,
    label: str,
) -> Mapping[str, Any]:
    """从机器契约中读取一个必需 object。

    参数:
        value（Mapping[str, Any]）表示已经解析的父级机器对象。
        key（str）表示需要选择的直接成员名。
        label（str）表示诊断使用的稳定字段路径。

    返回:
        Mapping[str, Any]: 通过 object 类型校验的选中成员。

    异常:
        DeploymentControlError: 成员缺失或不是 object 时抛出。
    """

    selected = value.get(key)
    if not isinstance(selected, dict):
        raise control_error(
            "MACHINE_CONTRACT_INCOMPLETE",
            label,
            "机器契约缺少必需 object",
            "恢复当前发布机器真源后重试",
        )
    return selected


def release_input_path(source_root: Path, digest_key: str) -> Path:
    """按输入职责定位机器文件，运行策略和拓扑优先使用已核验的冻结实例材料。

    参数:
        source_root（Path）表示受信源码根或已登记 release 根。
        digest_key（str）表示中央 release 输入规格登记的摘要职责。

    返回:
        Path: 实例策略/拓扑的冻结路径，或按中央规格及受验快照清单解析的输入路径。

    异常:
        DeploymentControlError: 摘要职责未登记、快照身份或实例材料不一致时抛出。
    """

    spec = deployment_release_input_specs_by_digest_key().get(digest_key)
    if spec is None:
        raise control_error(
            "RELEASE_INPUT_ROLE_UNKNOWN",
            digest_key,
            "控制器引用了未登记 release 输入角色",
            "在 DeploymentReleaseInputSpec 登记该机器输入",
        )
    current_path = source_root / spec.relative_path
    layout = DeploymentReleaseLayout(source_root)
    if digest_key in {"runtime_policy_digest", "runtime_topology_digest"}:
        binding = load_release_instance_binding(source_root)
        if binding is not None:
            return (
                layout.instance_runtime_policy
                if digest_key == "runtime_policy_digest"
                else layout.instance_runtime_topology
            )
    snapshot_manifest = layout.snapshot_manifest
    if not path_entry_exists(snapshot_manifest):
        return current_path
    return registered_release_input_path(source_root, spec)


def load_supply_chain_build_inputs(
    source_root: Path,
) -> SupplyChainLock:
    """读取供应链真源并按中央绑定返回类型化构建输入。

    参数:
        source_root（Path）表示包含供应链锁定文件的源码根。

    返回:
        SupplyChainLock: 由中央解析器闭合的镜像、源码工具和 Action 锁定值。

    异常:
        DeploymentControlError: Schema、键闭集、镜像引用或源码工具版本不合规时抛出。
    """

    supply_chain_path = release_input_path(source_root, "supply_chain_digest")
    supply_chain_label = supply_chain_path.relative_to(source_root).as_posix()
    document = load_json_file(supply_chain_path, label=supply_chain_label)
    try:
        return parse_supply_chain_lock_document(document)
    except ValueError as exc:
        raise control_error(
            "SUPPLY_CHAIN_BUILD_CONTRACT_INVALID",
            supply_chain_label,
            "供应链构建输入闭集、格式或 Schema 与部署镜像目录不一致",
            "修复供应链真源或 DeploymentImageSpec 构建绑定",
        ) from exc


def load_topology(source_root: Path) -> RuntimeTopologyContract:
    """通过中央类型化加载器读取当前 release 的运行拓扑。

    参数:
        source_root（Path）表示包含版本化拓扑真源的源码根。

    返回:
        RuntimeTopologyContract: 通过角色、端口、地址和候选池不变量校验的拓扑。

    异常:
        DeploymentControlError: 文件不可读或拓扑契约不闭合时抛出。
    """

    try:
        return load_runtime_topology(release_input_path(source_root, "runtime_topology_digest"))
    except (OSError, ValueError) as exc:
        raise control_error(
            "RUNTIME_TOPOLOGY_INVALID",
            "runtime topology",
            "运行拓扑中央契约无效",
            "修复唯一拓扑真源后重试",
        ) from exc


def load_release_topology(source_root: Path) -> RuntimeTopologyProjection:
    """读取一个活动或待发布 release 的完整运行投影。

    参数:
        source_root（Path）表示包含版本化拓扑真源的 release 根。

    返回:
        RuntimeTopologyProjection: 通过该 Schema 完整字段闭集、角色、端口与地址校验的运行投影。

    异常:
        DeploymentControlError: 文件不可读、Schema 未登记或运行投影不闭合时抛出。
    """

    try:
        return load_runtime_topology_projection(release_input_path(source_root, "runtime_topology_digest"))
    except (OSError, ValueError) as exc:
        raise control_error(
            "RUNTIME_TOPOLOGY_INVALID",
            "runtime topology",
            "release 运行拓扑契约无效",
            "修复该 release 登记 Schema 的唯一拓扑真源后重试",
        ) from exc


def _settings_operator_environment_defaults(
    source_root: Path,
) -> Mapping[str, str]:
    """读取 Settings 元数据生成的操作者环境默认值投影。

    参数:
        source_root（Path）表示包含版本化标准库 JSON 投影的 release 根。

    返回:
        Mapping[str, str]: Settings 明确暴露给 env.template 的环境键及规范默认文本。

    异常:
        DeploymentControlError: JSON Schema、键闭集或任一环境键非法时抛出。
    """

    document = load_json_file(
        release_input_path(
            source_root,
            "runtime_configuration_deployment_digest",
        ),
        label="runtime configuration deployment",
    )
    try:
        defaults, _export_fields = parse_runtime_configuration_deployment(document)
    except ValueError as exc:
        raise control_error(
            "RUNTIME_CONFIGURATION_DEPLOYMENT_INVALID",
            "runtime configuration deployment",
            "Settings 部署环境默认值投影未形成版本化唯一闭集",
            "从 Settings 字段元数据重新生成部署投影",
        ) from exc
    return defaults


def profile_contract(source_root: Path) -> ProfileContract:
    """合并源码根的部署输入、Settings 默认值和文件绑定，形成稀疏 Profile 契约。

    读取 env.template，核对键集合、默认值和派生字段占位；缺项、多项、键归属冲突或默认值
    漂移时抛出 ``DeploymentControlError``。返回契约区分人工输入、派生键及 Secret/TLS 宿主键。
    """

    release_layout = DeploymentReleaseLayout(source_root)
    environment_template_path = release_layout.environment_template
    template_values = parse_env_file(
        environment_template_path,
        label=environment_template_path.relative_to(source_root).as_posix(),
    )
    specs = deployment_input_specs_by_name()
    secret_bindings = deployment_secret_bindings_by_field()
    tls_names = frozenset(binding.host_environment_name for binding in DEPLOYMENT_TLS_BINDINGS)
    resolved_deployment_names = frozenset(spec.name for spec in specs.values() if spec.exposure != "profile_only")
    secret_names = frozenset(binding.host_environment_name for binding in secret_bindings.values())
    non_settings_names = resolved_deployment_names | secret_names | tls_names
    settings_operator_defaults = _settings_operator_environment_defaults(source_root)
    settings_operator_names = frozenset(settings_operator_defaults)
    expected_names = non_settings_names | settings_operator_names
    derived_names = frozenset(spec.name for spec in specs.values() if spec.exposure == "derived")
    missing_projection = expected_names - template_values.keys()
    unknown_projection = template_values.keys() - expected_names
    default_drift = {
        name for name, default in settings_operator_defaults.items() if template_values.get(name) != default
    }
    derived_value_drift = {name for name in derived_names if template_values.get(name)}
    if (
        non_settings_names & settings_operator_names
        or missing_projection
        or unknown_projection
        or default_drift
        or derived_value_drift
    ):
        drift_name = sorted(
            (non_settings_names & settings_operator_names)
            | missing_projection
            | unknown_projection
            | default_drift
            | derived_value_drift
        )[0]
        raise control_error(
            "ENV_TEMPLATE_PROJECTION_DRIFT",
            drift_name,
            "env.template 与 Settings 默认值、部署输入及文件绑定投影不等价",
            "从 Settings 元数据和部署契约重新生成或修复模板",
        )
    profile_names = frozenset(spec.name for spec in specs.values() if spec.exposure in {"profile", "profile_only"})
    return ProfileContract(
        template_values=template_values,
        settings_operator_defaults=settings_operator_defaults,
        profile_names=profile_names,
        derived_names=derived_names,
        secret_host_names=secret_names,
        tls_host_names=tls_names,
    )


def load_profile(
    path: Path,
    contract: ProfileContract,
) -> dict[str, str]:
    """按当前 release 契约读取稀疏 Profile，返回规范化的人工维护字段。

    聚合未知键、派生或文件级键越界、必填值缺失、Schema 和字段值错误，再检查根目录是否
    重叠。校验失败时抛出带 Profile 文件位置的 ``DeploymentControlError``，不修改源文件。
    """

    try:
        return validate_profile_values(parse_env_file(path, label="deployment profile"), contract)
    except DeploymentControlError as exc:
        raise DeploymentControlError(
            *exc.diagnostics,
            human_locations=diagnostic_locations(exc, path),
        ) from exc


def validate_profile_values(source: Mapping[str, str], contract: ProfileContract) -> dict[str, str]:
    """校验已经解析的稀疏配置；文件导入和安装路径投影共用同一字段与路径规则。"""

    values = dict(source)
    diagnostics: list[Diagnostic] = []
    unknown = set(values) - contract.allowed_profile_names
    for key in sorted(unknown):
        code = (
            "PROFILE_DERIVED_KEY_FORBIDDEN"
            if (key in contract.derived_names or key in contract.secret_host_names or key in contract.tls_host_names)
            else "PROFILE_UNKNOWN_KEY"
        )
        diagnostics.append(
            Diagnostic(
                code,
                key,
                "Profile 包含派生、文件级或未登记键",
                "删除该键，让 plan 从唯一契约派生",
            )
        )
    _normalize_deployment_inputs(values, diagnostics)
    schema_spec = deployment_input_specs_by_role()["profile_schema"]
    if values.get(schema_spec.name) != DEPLOYMENT_PROFILE_SCHEMA:
        diagnostics.append(
            Diagnostic(
                "PROFILE_SCHEMA_UNSUPPORTED",
                schema_spec.name,
                "Profile Schema 缺失或不受支持",
                f"设置为 {DEPLOYMENT_PROFILE_SCHEMA}",
            )
        )
    if diagnostics:
        raise DeploymentControlError(*diagnostics)
    _validate_profile_paths(values)
    return values


def package_profile_values(
    source: Mapping[str, str], contract: ProfileContract, *, asset_root: Path | None = None,
) -> dict[str, str]:
    """包计划与材料准备共用明确的资产根默认值；既有显式绑定优先。"""

    from scripts.assets.locked_inputs import default_asset_root

    return validate_profile_values({
        **source, "OFFLINE_ASSET_ROOT": source.get("OFFLINE_ASSET_ROOT") or str(asset_root or default_asset_root()),
    }, contract)


def _normalize_deployment_inputs(
    values: dict[str, str],
    diagnostics: list[Diagnostic],
) -> None:
    """按部署输入规格原地规范化 Profile，并聚合字段诊断。

    成功解析的值写回 ``values``，缺失必填值和非法值追加到 ``diagnostics``；边缘入口字段
    分别有效后，再核对地址、端口与来源网段的组合。中央入口字段投影不一致时抛出 ``RuntimeError``。
    """

    normalized_names: set[str] = set()
    for spec in DEPLOYMENT_INPUT_SPECS:
        if spec.exposure not in {"profile", "profile_only"}:
            continue
        raw_value = values.get(spec.name)
        if raw_value is None:
            if spec.required:
                diagnostics.append(
                    Diagnostic(
                        "PROFILE_REQUIRED_KEY_MISSING",
                        spec.name,
                        "Profile 缺少必填控制输入",
                        "补充该配置键后重新生成 plan",
                    )
                )
            continue
        try:
            values[spec.name] = spec.parse(raw_value)
        except (TypeError, ValueError):
            diagnostics.append(
                Diagnostic(
                    "PROFILE_VALUE_INVALID",
                    spec.name,
                    "Profile 控制输入未通过登记的解析与校验规则",
                    "按该键的配置参考修复后重新生成 plan",
                )
            )
        else:
            normalized_names.add(spec.name)
    projected_exposure_specs = deployment_edge_exposure_specs()
    if set(projected_exposure_specs) != {"bindings", "source_cidr"}:
        raise RuntimeError("部署输入与独立边缘入口的正式暴露字段投影不一致")
    exposure_specs = {ProductionEdgeExposureField(field): spec for field, spec in projected_exposure_specs.items()}
    if all(spec.name in normalized_names for spec in exposure_specs.values()):
        try:
            exposure = ProductionEdgeExposure.parse(
                public_bindings=values[exposure_specs[ProductionEdgeExposureField.BINDINGS].name],
                source_cidr=values[exposure_specs[ProductionEdgeExposureField.SOURCE_CIDR].name],
            )
            values[exposure_specs[ProductionEdgeExposureField.BINDINGS].name] = exposure.canonical_bindings
        except ProductionEdgeExposureError as exc:
            diagnostics.append(
                Diagnostic(
                    "PROFILE_EDGE_EXPOSURE_INVALID",
                    exposure_specs[exc.field if exc.field is ProductionEdgeExposureField.SOURCE_CIDR
                                       else ProductionEdgeExposureField.BINDINGS].name,
                    exc.reason,
                    exc.remediation,
                )
            )


def _validate_profile_paths(values: Mapping[str, str]) -> None:
    """检查已规范化 Profile 的部署根目录及插件配置文件父目录是否互相包含。

    仅比较登记的非空路径，不修改文件；任意两个根相同或嵌套时抛出 ``DeploymentControlError``。
    """

    roots: list[Path] = []
    for spec in DEPLOYMENT_INPUT_SPECS:
        if (
            spec.exposure in {"profile", "profile_only"}
            and spec.value_kind == "absolute_path"
            and values.get(spec.name)
        ):
            roots.append(Path(values[spec.name]))
    plugin_file = deployment_input_specs_by_role()["plugin_configuration_file"].name
    if values.get(plugin_file):
        roots.append(Path(values[plugin_file]).parent)
    for left_index, left in enumerate(roots):
        for right in roots[left_index + 1 :]:
            if left.is_relative_to(right) or right.is_relative_to(left):
                raise control_error(
                    "PROFILE_PATHS_OVERLAP",
                    "deployment roots",
                    "Profile 根目录彼此相同或嵌套",
                    "为发布、实例、Secret、TLS 和插件配置使用互不包含的目录",
                )


def _common_parent(paths: Sequence[Path], *, key: str) -> Path:
    """折叠一组规范文件路径的共同直接父目录。

    参数:
        paths（Sequence[Path]）表示同一绑定类别的全部宿主文件路径。
        key（str）表示折叠失败时使用的稳定配置键。

    返回:
        Path: 每个输入文件共享的直接父目录。

    异常:
        DeploymentControlError: 集合为空或文件不在同一直接父目录时抛出。
    """

    if not paths:
        raise control_error(
            "PROFILE_IMPORT_ROOT_UNAVAILABLE",
            key,
            "完整 env 缺少可折叠的文件路径",
            "恢复规范完整 env 后重试",
        )
    parent = paths[0].parent
    if any(path.parent != parent for path in paths):
        raise control_error(
            "PROFILE_IMPORT_ROOT_UNAVAILABLE",
            key,
            "规范文件没有位于同一根目录",
            "先把同类文件收口到一个无链接根目录",
        )
    return parent


def _profile_import_paths_alias(
    left: Path,
    right: Path,
) -> bool:
    """判断两个 Profile 导入路径是否表示同一文件身份。

    参数:
        left（Path）表示第一个规范绝对路径。
        right（Path）表示第二个规范绝对路径。

    返回:
        bool: 路径文本相同或既有目录项指向同一文件时为真。

    异常:
        DeploymentControlError: 无法可靠判断既有目录项身份时抛出。
    """

    if left == right:
        return True
    try:
        return os.path.samefile(left, right)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise control_error(
            "PROFILE_IMPORT_PATH_IDENTITY_UNAVAILABLE",
            "profile output",
            "无法可靠区分 Profile 输出与受保护输入文件身份",
            "使用可稳定读取且彼此独立的输入和输出普通文件",
        ) from exc


def _profile_import_paths(
    env_file: Path,
    output: Path,
) -> tuple[Path, Path]:
    """规范化 Profile 导入路径，并拒绝输出覆盖完整 env。

    参数:
        env_file（Path）表示必须保持不变的当前完整部署环境文件。
        output（Path）表示接收稀疏 Profile 的独立目标文件。

    返回:
        tuple[Path, Path]: 规范绝对输入路径与输出路径。

    异常:
        DeploymentControlError: 两个路径指向同一目录项，或无法可靠判断既有目录项身份时抛出。
    """

    source = Path(os.path.abspath(env_file))
    target = Path(os.path.abspath(output))
    if _profile_import_paths_alias(source, target):
        raise control_error(
            "PROFILE_IMPORT_OUTPUT_ALIASES_INPUT",
            "profile output",
            "Profile 输出不能覆盖完整部署 env",
            "为稀疏 Profile 选择独立输出文件，保留已有 release 的完整 env",
        )
    return source, target


def _require_profile_output_separate_from_bound_files(
    output: Path,
    bound_files: Mapping[str, Path],
) -> None:
    """禁止 Profile 输出占用登记的 Secret、TLS、知识安装记录及同机保护输入路径。

    参数:
        output（Path）表示接收稀疏 Profile 的规范绝对目标。
        bound_files（Mapping[str, Path]）表示宿主环境键到受保护文件路径的权威绑定投影。

    异常:
        DeploymentControlError: 输出与任一绑定路径文本相同或指向同一文件身份时抛出。
    """

    for environment_name, protected_path in bound_files.items():
        if _profile_import_paths_alias(
            output,
            Path(os.path.abspath(protected_path)),
        ):
            raise control_error(
                "PROFILE_IMPORT_OUTPUT_ALIASES_BOUND_FILE",
                environment_name,
                "Profile 输出不能占用 Secret、TLS、知识安装记录或同机保护清单路径",
                "为稀疏 Profile 选择不属于受保护输入的独立输出文件",
            )


def import_profile(
    *,
    env_file: Path,
    output: Path,
    source_root: Path,
    protected_instances_file: Path,
    knowledge_installation: Path,
    command_name: str = DEPLOYMENT_DEFAULT_COMMAND_NAME,
    network_cidr: str | None = None,
    installation: InstallationLayout | None = None,
) -> dict[str, object]:
    """把完整部署 env 折叠为稀疏 Profile，不读取 Secret 内容。

    按源码根的运行策略、模板和文件绑定校验输入，将 Secret/TLS 文件路径折叠为各自根目录，
    仅保留人工配置与偏离 Settings 默认值的覆盖项。未指定宿主命令名时采用中央默认值，未指定
    正式私有 IPv4 /24 子网时采用拓扑模板默认值。新安装按所选布局填充缺省实例根并派生部署根，
    已明确的实例路径保留原值，由准备入口核对目标一致性。

    同机保护清单和知识安装记录在此仅登记路径；计划阶段核对保护清单并冻结摘要，
    核验知识安装身份和读取能力。输出不能与完整 env 或任一绑定文件指向同一文件。
    路径、键集合、规范文件名或 Profile 校验失败时抛出 ``DeploymentControlError``。

    校验通过后以 0600 权限原子创建输出，拒绝覆盖既有文件；返回 Schema、输出文件名、Settings
    覆盖项数量及未读取 Secret 文件的标记。
    """

    env_file, output = _profile_import_paths(env_file, output)
    load_release_runtime_policy(source_root)
    contract = profile_contract(source_root)
    full = parse_env_file(env_file, label="full deployment env")
    role_specs = deployment_input_specs_by_role()
    if installation is not None:
        name = role_specs["instance_root"].name
        full[name] = full.get(name) or str(installation.runtime)
    missing = set(contract.template_values) - full.keys() - contract.derived_names
    unknown = set(full) - set(contract.template_values)
    diagnostics: list[Diagnostic] = []
    for name in sorted(missing):
        diagnostics.append(
            Diagnostic(
                "PROFILE_IMPORT_KEYS_MISSING",
                name,
                "完整 env 缺少当前 Profile 导入所需键",
                "按当前 env.template 补齐部署输入后重新导入",
            )
        )
    for name in sorted(unknown):
        diagnostics.append(
            Diagnostic(
                "PROFILE_IMPORT_UNKNOWN_KEYS",
                name,
                "完整 env 包含未登记键",
                "确认键归属并从唯一配置真源处理后重试",
            )
        )
    if diagnostics:
        raise DeploymentControlError(*diagnostics)

    secret_paths = {
        binding.host_environment_name: Path(full[binding.host_environment_name])
        for binding in DEPLOYMENT_SECRET_BINDINGS
    }
    secret_root = _common_parent(
        tuple(secret_paths[binding.host_environment_name] for binding in DEPLOYMENT_SECRET_BINDINGS
              if not binding.instance_owned),
        key=role_specs["secret_root"].name,
    )
    file_diagnostics: list[Diagnostic] = []
    for binding in DEPLOYMENT_SECRET_BINDINGS:
        if secret_paths[binding.host_environment_name].name != binding.canonical_file_name:
            file_diagnostics.append(
                Diagnostic(
                    "PROFILE_IMPORT_SECRET_FILENAME_DRIFT",
                    binding.host_environment_name,
                    "宿主 Secret 文件名与唯一绑定契约不一致",
                    "恢复规范文件名后重试；不登记额外别名",
                )
            )
    tls_file_names = _tls_host_file_names()
    tls_paths = {name: Path(full[name]) for name in contract.tls_host_names}
    tls_root = _common_parent(
        tuple(tls_paths.values()),
        key=role_specs["edge_tls_root"].name,
    )
    for environment_name, canonical_file_name in tls_file_names.items():
        if tls_paths[environment_name].name != canonical_file_name:
            file_diagnostics.append(
                Diagnostic(
                    "PROFILE_IMPORT_TLS_FILENAME_DRIFT",
                    environment_name,
                    "TLS 环境键与中央绑定的规范文件名不一致",
                    "按 DeploymentTlsBinding 恢复角色对应文件名后重试",
                )
            )
    if file_diagnostics:
        raise DeploymentControlError(*file_diagnostics)
    _require_profile_output_separate_from_bound_files(
        output,
        {
            # 未启用的 CA 不读文件；仍保护输入中显式提供的路径，禁止用 Profile 输出覆盖它。
            **{binding.host_environment_name: Path(full[binding.host_environment_name])
               for binding in DEPLOYMENT_SECRET_BINDINGS if full.get(binding.host_environment_name)},
            **tls_paths,
            role_specs["protected_instances_file"].name: protected_instances_file,
            role_specs["knowledge_installation"].name: knowledge_installation,
        },
    )

    instance_root = Path(full[role_specs["instance_root"].name])
    values: dict[str, str] = {
        role_specs["profile_schema"].name: DEPLOYMENT_PROFILE_SCHEMA,
        role_specs["protected_instances_file"].name: str(protected_instances_file),
        role_specs["knowledge_installation"].name: str(knowledge_installation),
        role_specs["deployment_root"].name: str(
            installation.deployment.root if installation is not None
            else DeploymentLayout.default_for_instance(instance_root).root
        ),
        role_specs["instance_root"].name: str(instance_root),
        role_specs["secret_root"].name: str(secret_root),
        role_specs["edge_tls_root"].name: str(tls_root),
        role_specs["command_name"].name: command_name,
        role_specs["network_cidr"].name: network_cidr
        if network_cidr is not None
        else str(load_topology(source_root).network_subnet),
    }
    for spec in DEPLOYMENT_INPUT_SPECS:
        if spec.exposure == "profile" and spec.name in full:
            values[spec.name] = full[spec.name]
    for name in sorted(contract.settings_operator_names):
        if full[name] != contract.settings_operator_defaults[name]:
            values[name] = full[name]
    import_diagnostics: list[Diagnostic] = []
    _normalize_deployment_inputs(values, import_diagnostics)
    if import_diagnostics:
        raise DeploymentControlError(*import_diagnostics)
    _validate_profile_paths(values)
    atomic_write(output, render_env(values), mode=0o600, replace_existing=False)
    return {
        "schema": DEPLOYMENT_PROFILE_SCHEMA,
        "output": output.name,
        "operator_overrides": len(set(values) & set(contract.settings_operator_names)),
        "secret_files_read": False,
    }


def _git(
    runner: CommandRunner,
    source_root: Path,
    *arguments: str,
) -> CompletedCommand:
    """在指定源码根内执行一条无 shell Git 查询。

    参数:
        runner（CommandRunner）表示外部命令唯一执行边界。
        source_root（Path）表示待查询的 Git 工作树根。
        arguments（str）表示已经拆分的 Git 子命令和参数。

    返回:
        CompletedCommand: Git 命令的退出码与已经完整验证的 UTF-8 输出。
    """

    return runner.run(
        (
            "git",
            "--no-optional-locks",
            "-C",
            str(source_root),
            *arguments,
        )
    )


@dataclasses.dataclass(frozen=True, slots=True)
class CleanSourceGitIdentity:
    """保存 Git 完整提交与规范提交时间；工作树清洁性由调用方核验。"""

    commit: str
    commit_time: str


def _read_clean_source_git_identity(
    source_root: Path,
    runner: CommandRunner,
) -> CleanSourceGitIdentity:
    """读取一次干净 Git 身份；调用方负责按操作边界复读防漂移。"""

    if not source_root.is_absolute():
        raise control_error(
            "SOURCE_ROOT_INVALID",
            "source-root",
            "源码根必须是绝对路径",
            "传入包含有效 Git 元数据的绝对源码根",
        )
    if is_source_archive(source_root):
        return _read_source_git_identity(source_root, runner)
    toplevel = Path(_git(runner, source_root, "rev-parse", "--show-toplevel").stdout.removesuffix("\n"))
    if not toplevel.is_absolute() or toplevel.resolve() != source_root.resolve():
        raise control_error(
            "SOURCE_ROOT_INVALID",
            "source-root",
            "Git 实际工作树与请求源码根不一致",
            "传入完整检出的工作树根并移除不对应的 Git 工作树配置",
        )
    status = _git(
        runner,
        source_root,
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
    )
    if not status.stdout:
        identity = _read_source_git_identity(source_root, runner)
        if git_hidden_entries_match_commit(
            source_root, identity.commit, read_git=lambda arguments: _git(runner, source_root, *arguments).stdout,
        ):
            return identity
    raise control_error(
        "SOURCE_TREE_DIRTY",
        "source-root",
        "源码快照存在已跟踪或未跟踪漂移",
        "从已提交状态重新制作源码快照",
    )


def _read_source_git_identity(source_root: Path, runner: CommandRunner) -> CleanSourceGitIdentity:
    """只读提交身份，不在源码权限核验前触发工作树过滤器或 fsmonitor。"""

    if is_source_archive(source_root):
        try:
            archived = verify_source_archive(source_root)
            timestamp = DEPLOYMENT_IDENTITY_POLICY.build_time(archived.commit_time)
        except (OSError, ValueError) as exc:
            raise control_error(
                "SOURCE_TREE_DRIFT", "source-root", "源码包清单、文件或时间不一致", "重新校验发行摘要并解压到空目录",
            ) from exc
        return CleanSourceGitIdentity(commit=archived.commit, commit_time=timestamp)
    commit = _git(
        runner,
        source_root,
        "rev-parse",
        "--verify",
        "HEAD",
    ).stdout.strip()
    if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        raise control_error(
            "SOURCE_COMMIT_INVALID",
            "source-root",
            "源码快照无法解析完整提交身份",
            "恢复包含有效 Git 元数据的源码快照",
        )
    raw_commit_time = _git(
        runner,
        source_root,
        "show",
        "-s",
        "--format=%cI",
        commit,
    ).stdout.strip()
    try:
        commit_time = DEPLOYMENT_IDENTITY_POLICY.build_time(raw_commit_time)
    except ValueError as exc:
        raise control_error(
            "SOURCE_BUILD_TIME_INVALID",
            "source-root",
            "源码提交时间不是带时区的规范构建身份",
            "恢复具有有效 Git 提交元数据的源码快照",
        ) from exc
    return CleanSourceGitIdentity(commit=commit, commit_time=commit_time)


def tracked_source_names(source_root: Path, runner: CommandRunner) -> str:
    """部署和离线发行只采用同一份已验证的源码清单。"""
    if is_source_archive(source_root):
        return verify_source_archive(source_root).names()
    return _git(runner, source_root, "ls-files", "-z").stdout


def clean_source_git_identity(
    source_root: Path,
    runner: CommandRunner,
) -> CleanSourceGitIdentity:
    """双读普通 CI 工作树，返回一致的完整提交 SHA 与规范化带时区提交时间。

    通过 runner 只读查询绝对源码根的 Git 状态和提交元数据，不要求 root 所有权。路径非绝对、
    工作树不干净、提交元数据无效或双读结果变化时抛出 ``DeploymentControlError``。
    生产发布快照的所有权、跟踪文件及内容摘要校验由 ``source_snapshot`` 承担。
    """

    initial = _read_clean_source_git_identity(source_root, runner)
    try:
        final = _read_clean_source_git_identity(source_root, runner)
    except DeploymentControlError as exc:
        raise control_error(
            "SOURCE_TREE_DRIFT",
            "source-root",
            "源码状态、提交或提交时间在身份读取期间发生变化",
            "恢复稳定干净的 Git 工作树后重试",
            human_locations=diagnostic_locations(exc),
        ) from exc
    if final != initial:
        raise control_error(
            "SOURCE_TREE_DRIFT",
            "source-root",
            "源码状态、提交或提交时间在身份读取期间发生变化",
            "恢复稳定干净的 Git 工作树后重试",
        )
    return initial


def source_snapshot(
    source_root: Path,
    runner: CommandRunner,
) -> tuple[str, str, str, tuple[str, ...]]:
    """验证 root 独占的干净发布快照，返回完整提交 SHA、提交时间、树摘要和跟踪文件序列。

    绝对源码根及父目录须可由 root 稳定控制，跟踪项须为 root 独占、无链接的普通文件。
    只读 Git 和文件内容计算摘要，再复核提交身份与跟踪文件集合；路径、所有权、保留路径占用、
    工作树或文件稳定性不符合要求时抛出 ``DeploymentControlError``。
    """

    if not source_root.is_absolute():
        raise control_error(
            "SOURCE_ROOT_INVALID",
            "source-root",
            "源码根必须是绝对路径",
            "传入 root 持有的无链接发布快照",
        )
    try:
        metadata = _canonical_directory_metadata(source_root)
    except OSError as exc:
        raise control_error(
            "SOURCE_ROOT_INVALID",
            "source-root",
            "源码根不可读取",
            "恢复 root 持有的发布快照",
        ) from exc
    if not _is_root_exclusive_entry(metadata):
        raise control_error(
            "SOURCE_ROOT_OWNERSHIP_INVALID",
            "source-root",
            "源码根不是 root 独占写入",
            "将发布快照设为 root:root 且禁止组和其他用户写入",
        )
    try:
        _validate_root_protected_directory_chain(
            source_root.parent,
            set(),
        )
    except OSError as exc:
        raise control_error(
            "SOURCE_ROOT_PARENT_INVALID",
            "source-root",
            "源码根的外部父链可被非 root 身份替换",
            "使用 root 独占父链，或在 root-owned sticky 临时目录下建立 root 独占源码目录",
        ) from exc
    validated_git_parents: set[Path] = set()

    def require_git_path(path: Path) -> None:
        """同次校验复用父链，只接受 root 独占的 Git 控制输入。"""

        _validate_root_protected_directory_chain(path.parent, validated_git_parents)
        if not _is_root_exclusive_entry(path.lstat()):
            raise OSError("Git 控制输入不是 root 独占")

    try:
        if is_source_archive(source_root):
            verify_source_archive(source_root, require=require_git_path)
        else:
            verify_git_source_metadata(
                source_root,
                require_trusted_path=require_git_path,
                read_git=lambda arguments: _git(runner, source_root, *arguments).stdout,
            )
    except (OSError, ValueError) as exc:
        raise control_error(
            "SOURCE_GIT_METADATA_UNTRUSTED",
            "source-root",
            "Git 控制材料不受 root 独占保护，或实际工作树与源码根不一致",
            "恢复 Git 元数据、引用配置和对象库的受信归属，并使用对应工作树根",
        ) from exc
    git_identity = _read_source_git_identity(source_root, runner)
    raw_names = tracked_source_names(source_root, runner)
    tracked_files = tuple(name for name in raw_names.split("\x00") if name)
    reserved_paths = {
        path.relative_to(source_root).as_posix() for path in DeploymentReleaseLayout(source_root).generated_files
    }
    reserved_collision = set(tracked_files) & reserved_paths
    if reserved_collision:
        raise control_error(
            "SOURCE_ENTRY_RESERVED",
            sorted(reserved_collision)[0],
            "Git 快照占用了控制器生成文件路径",
            "移除该跟踪文件；release 运行材料只由 DeploymentReleaseLayout 生成",
        )
    file_digests: list[tuple[str, str]] = []
    validated_directories = {source_root}
    for relative_text in tracked_files:
        relative = Path(relative_text)
        if relative.is_absolute() or ".." in relative.parts:
            raise control_error(
                "SOURCE_ENTRY_INVALID",
                "source-root",
                "Git 快照包含越界路径",
                "修复仓库索引后重新制作快照",
            )
        path = source_root / relative
        try:
            validate_source_parent_chain(
                source_root,
                path,
                validated_directories,
            )
            item_metadata = path.lstat()
            if (
                stat.S_ISLNK(item_metadata.st_mode)
                or not stat.S_ISREG(item_metadata.st_mode)
                or item_metadata.st_nlink != 1
                or not _is_root_exclusive_entry(item_metadata)
            ):
                raise OSError
            content = read_entire_stable_file(path)
        except OSError as exc:
            raise control_error(
                "SOURCE_ENTRY_INVALID",
                relative_text,
                "Git 快照包含链接、硬链接、非 root 独占普通文件或不稳定对象",
                "恢复 root 持有且禁止组/其他用户写入的单链接普通文件后重新制作快照",
            ) from exc
        file_digests.append((relative_text, sha256_bytes(content)))
    try:
        final_git_identity = _read_clean_source_git_identity(source_root, runner)
    except DeploymentControlError as exc:
        raise control_error(
            "SOURCE_TREE_DRIFT",
            "source-root",
            "源码状态、提交、提交时间或跟踪文件闭集在摘要期间发生变化",
            "恢复 root 独占的稳定源码树并重新生成 plan",
            human_locations=diagnostic_locations(exc),
        ) from exc
    final_names = tracked_source_names(source_root, runner)
    if final_git_identity != git_identity or final_names != raw_names:
        raise control_error(
            "SOURCE_TREE_DRIFT",
            "source-root",
            "源码状态、提交、提交时间或跟踪文件闭集在摘要期间发生变化",
            "恢复 root 独占的稳定源码树并重新生成 plan",
        )
    return (
        git_identity.commit,
        git_identity.commit_time,
        deployment_file_tree_digest(file_digests),
        tracked_files,
    )


def deployment_input_snapshot(
    source_root: Path, runner: CommandRunner, *, package_input: bool = False,
) -> tuple[str, str, str, tuple[str, ...], DeploymentPackage | None]:
    """显式选择干净 Git 或固定包；两者共用 root 所有权及后续 release 登记边界。"""

    if not package_input:
        commit, timestamp, digest, files = source_snapshot(source_root, runner)
        return commit, timestamp, digest, files, None
    from deploy.control_plane.management_runtime import require_package_execution_ownership
    from scripts.assets.runtime import host_target
    from scripts.common.deployment_package import package_snapshot_files, verify_package

    try:
        package = verify_package(source_root)
        if (f"{package.platform['os']}/{package.platform['architecture']}" != host_target()
                or package.platform["runtime_mode"] != "container"
                or set(package.images) != {spec.role for spec in DEPLOYMENT_IMAGE_SPECS}
                or PACKAGE_PLAN_SCHEMA not in package.management.plan_schemas
                or RUN_SCHEMA not in package.management.run_schemas
                or DEPLOYMENT_INSTANCE_BINDING_SCHEMA not in package.management.instance_binding_schemas):
            raise ValueError("package_execution_capabilities_invalid")
        require_package_execution_ownership(source_root, package)
    except (OSError, ValueError) as exc:
        raise control_error(
            "PACKAGE_INPUT_INVALID", "package-root", "预制包成员、平台、管理能力或文件所有权不符合执行合同",
            "使用已核对产品根索引的完整容器包，并保持包目录受 root 独占管理",
        ) from exc
    return (package.source["commit"], package.source["commit_time"], package.source["tree_digest"],
            package_snapshot_files(package), package)


def build_recipe_digest(
    source_root: Path,
    *,
    build_sources: Mapping[str, str],
) -> str:
    """计算镜像配方文件与构建源的统一摘要。

    参数:
        source_root（Path）表示包含全部登记构建输入的源码根。
        build_sources（Mapping[str, str]）表示由镜像规格派生的可选构建源映射。

    返回:
        str: 绑定路径、文件内容和规范构建源映射的 64 位小写摘要。

    异常:
        DeploymentControlError: 任一登记配方输入缺失或不稳定时抛出。
    """

    digest = hashlib.sha256()
    for relative in DEPLOYMENT_BUILD_RECIPE_SPEC.input_paths(
        DEPLOYMENT_IMAGE_SPECS,
        DEPLOYMENT_RELEASE_INPUT_SPECS,
    ):
        path = source_root / relative
        try:
            raw = read_entire_stable_file(path)
        except OSError as exc:
            raise control_error(
                "BUILD_RECIPE_INPUT_MISSING",
                relative,
                "构建配方输入缺失",
                "恢复发布快照中的锁文件和 Docker 构建材料",
            ) from exc
        digest.update(relative.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(hashlib.sha256(raw).digest())
    digest.update(canonical_json_bytes(dict(build_sources)))
    return digest.hexdigest()


def directory_tree_digest(path: Path) -> str:
    """只读摘要目录树；缺失是稳定状态，链接或非普通项失败关闭。

    参数:
        path（Path）表示活动存储控制目录或其他受控状态根。

    返回:
        str: 绑定相对路径和普通文件内容的 64 位小写摘要；目录缺失时返回固定缺失摘要。

    异常:
        DeploymentControlError: 树中出现符号链接、特殊文件或读取漂移时抛出。
    """

    if not path_entry_exists(path):
        return sha256_bytes(b"absent")
    try:
        _canonical_directory_metadata(path)
    except OSError as exc:
        raise control_error(
            "ACTIVE_STATE_OBJECT_INVALID",
            "active storage",
            "活动控制状态根不是规范无链接目录",
            "停止发布并由存储治理入口修复",
        ) from exc
    digest = hashlib.sha256()
    for item in sorted(path.rglob("*"), key=lambda value: value.as_posix()):
        relative = item.relative_to(path).as_posix()
        metadata = item.lstat()
        if stat.S_ISLNK(metadata.st_mode):
            raise control_error(
                "ACTIVE_STATE_LINK_FORBIDDEN",
                "active storage",
                "活动控制状态包含符号链接",
                "停止发布并由存储治理入口修复",
            )
        digest.update(relative.encode("utf-8"))
        digest.update(b"\x00")
        if stat.S_ISREG(metadata.st_mode):
            digest.update(hashlib.sha256(read_entire_stable_file(item)).digest())
        elif not stat.S_ISDIR(metadata.st_mode):
            raise control_error(
                "ACTIVE_STATE_OBJECT_INVALID",
                "active storage",
                "活动控制状态包含未登记对象类型",
                "停止发布并由存储治理入口修复",
            )
    return digest.hexdigest()


def _occupied_networks(runner: CommandRunner) -> tuple[NetworkOccupation, ...]:
    """汇总 Docker 网络与宿主 IPv4 路由的占用证据。

    参数:
        runner（CommandRunner）表示执行 Docker 和 iproute2 只读查询的命令边界。

    返回:
        tuple[NetworkOccupation, ...]: 按网络地址、前缀和来源稳定排序的去重占用集合。

    异常:
        DeploymentControlError: Docker 或宿主路由查询不能解析为预期 JSON 时抛出。
    """

    occupied: set[NetworkOccupation] = set()
    bridge_networks: list[tuple[ipaddress.IPv4Network, str]] = []
    networks = runner.run(
        ("docker", "network", "ls", "--format", "{{.ID}}"),
    ).stdout.splitlines()
    identifiers = tuple(item.strip() for item in networks if item.strip())
    if identifiers:
        inspected = runner.run(("docker", "network", "inspect", *identifiers)).stdout
        try:
            documents = json.loads(inspected)
        except json.JSONDecodeError as exc:
            raise control_error(
                "DOCKER_NETWORK_QUERY_INVALID",
                "docker networks",
                "Docker 网络查询未返回规范 JSON",
                "核对 Docker Engine 的网络查询输出及其 JSON 结构",
            ) from exc
        if not isinstance(documents, list):
            raise control_error(
                "DOCKER_NETWORK_QUERY_INVALID",
                "docker networks",
                "Docker 网络查询结构非法",
                "核对 Docker Engine 的网络查询输出及其 JSON 结构",
            )
        for document in documents:
            if not isinstance(document, dict):
                raise control_error(
                    "DOCKER_NETWORK_QUERY_INVALID",
                    "docker networks",
                    "Docker 网络成员不是对象",
                    "核对 Docker 网络查询中的对象结构",
                )
            bridge_device = docker_bridge_device(document)
            labels = document.get("Labels")
            if labels is not None and not isinstance(labels, dict):
                raise control_error(
                    "DOCKER_NETWORK_QUERY_INVALID",
                    "docker networks",
                    "Docker 网络标签结构非法",
                    "核对 Docker 网络的标签元数据",
                )
            compose_project_value = labels.get(COMPOSE_PROJECT_LABEL) if isinstance(labels, dict) else None
            if compose_project_value is not None and not isinstance(
                compose_project_value,
                str,
            ):
                raise control_error(
                    "DOCKER_NETWORK_QUERY_INVALID",
                    "docker networks",
                    "Docker Compose 项目标签不是字符串",
                    "核对 Docker 网络的 Compose 项目标签",
                )
            compose_project = compose_project_value
            ipam = document.get("IPAM")
            if not isinstance(ipam, dict):
                raise control_error(
                    "DOCKER_NETWORK_QUERY_INVALID",
                    "docker networks",
                    "Docker 网络缺少 IPAM 对象",
                    "核对 Docker 网络的 IPAM 配置",
                )
            configurations = ipam.get("Config")
            if configurations is None:
                configurations = []
            if not isinstance(configurations, list):
                raise control_error(
                    "DOCKER_NETWORK_QUERY_INVALID",
                    "docker networks",
                    "Docker 网络 IPAM 配置不是数组",
                    "核对 Docker 网络的 IPAM 配置数组",
                )
            for configuration in configurations:
                if not isinstance(configuration, dict):
                    raise control_error(
                        "DOCKER_NETWORK_QUERY_INVALID",
                        "docker networks",
                        "Docker 网络 IPAM 成员不是对象",
                        "核对 Docker 网络的 IPAM 配置成员",
                    )
                subnet = configuration.get("Subnet")
                if subnet is None:
                    continue
                if not isinstance(subnet, str):
                    raise control_error(
                        "DOCKER_NETWORK_QUERY_INVALID",
                        "docker networks",
                        "Docker 网络子网不是字符串",
                        "核对 Docker 网络的子网字段及其数据类型",
                    )
                try:
                    parsed = ipaddress.ip_network(subnet, strict=False)
                except ValueError as exc:
                    raise control_error(
                        "DOCKER_NETWORK_QUERY_INVALID",
                        "docker networks",
                        "Docker 网络子网格式非法",
                        "核对 Docker 网络的子网地址与前缀",
                    ) from exc
                if isinstance(parsed, ipaddress.IPv4Network):
                    if bridge_device is not None:
                        bridge_networks.append((parsed, bridge_device))
                    occupied.add(
                        NetworkOccupation(
                            parsed,
                            "docker",
                            compose_project,
                            labels.get(DEPLOYMENT_INSTANCE_LABEL) if isinstance(labels, dict) else None,
                        )
                    )
    routes = runner.run(_HOST_IPV4_ROUTE_QUERY).stdout
    try:
        route_documents = json.loads(routes)
    except json.JSONDecodeError as exc:
        raise control_error(
            "HOST_ROUTE_QUERY_INVALID",
            "host routes",
            "宿主路由查询未返回规范 JSON",
            "核对 iproute2 的 IPv4 路由查询输出及其 JSON 结构",
        ) from exc
    if not isinstance(route_documents, list):
        raise control_error(
            "HOST_ROUTE_QUERY_INVALID",
            "host routes",
            "宿主路由查询结构非法",
            "核对 iproute2 的 IPv4 路由查询结果结构",
        )
    for document in route_documents:
        if not isinstance(document, dict):
            raise control_error(
                "HOST_ROUTE_QUERY_INVALID",
                "host routes",
                "宿主路由成员不是对象",
                "核对宿主 IPv4 路由查询中的对象结构",
            )
        destination = document.get("dst")
        if not isinstance(destination, str):
            raise control_error(
                "HOST_ROUTE_QUERY_INVALID",
                "host routes",
                "宿主路由缺少字符串目标",
                "核对宿主 IPv4 路由的目标字段",
            )
        if destination == "default":
            continue
        try:
            parsed = ipaddress.ip_network(destination, strict=False)
        except ValueError as exc:
            raise control_error(
                "HOST_ROUTE_QUERY_INVALID",
                "host routes",
                "宿主路由目标格式非法",
                "核对宿主 IPv4 路由的目标地址与前缀",
            ) from exc
        if isinstance(parsed, ipaddress.IPv4Network) and not any(
            is_docker_bridge_route(document, parsed, subnet=subnet, device=device)
            for subnet, device in bridge_networks
        ):
            occupied.add(NetworkOccupation(parsed, "host_route"))
    return tuple(
        sorted(
            occupied,
            key=lambda value: (
                int(value.network.network_address),
                value.network.prefixlen,
                value.source,
                value.compose_project or "",
            ),
        )
    )


def _managed_compose_projects(runner: CommandRunner, instance_id: str) -> frozenset[str]:
    """读取全部 Compose 容器登记的项目名，并拒绝不可解析输出。

    该查询只使用 Docker 标签，不按容器名称猜测归属；停止容器也必须进入首装残留判定。
    """

    command = (
        "docker",
        "container",
        "ls",
        "--all",
        "--filter",
        f"label={DEPLOYMENT_INSTANCE_LABEL}={instance_id}",
        "--format",
        '{{.Label "com.docker.compose.project"}}',
    )
    output = runner.run(command).stdout.splitlines()
    projects: set[str] = set()
    for raw_value in output:
        value = raw_value.strip()
        if not value:
            raise control_error(
                "DOCKER_CONTAINER_QUERY_INVALID",
                "compose projects",
                "带 Compose 项目标签的容器没有返回非空项目身份",
                "修复 Docker 对象标签后重新判定部署基线",
            )
        if _SAFE_REF_PATTERN.fullmatch(value) is None:
            raise control_error(
                "DOCKER_CONTAINER_QUERY_INVALID",
                "compose projects",
                "Compose 项目标签不符合安全引用合同",
                "修复 Docker 对象标签后重新判定部署基线",
            )
        projects.add(value)
    return frozenset(projects)


def install_exposure_from_profile(
    profile: Mapping[str, str],
) -> ProductionEdgeExposure:
    """从已校验 Profile 恢复正式入口暴露合同。"""

    specs = deployment_input_specs_by_role()
    return ProductionEdgeExposure.parse(
        public_bindings=profile[specs["public_bindings"].name],
        source_cidr=profile[specs["edge_source_cidrs"].name],
    )


def require_install_baseline_absent(
    *,
    policy: EdgeRuntimePolicyDocument,
    layout: DeploymentLayout,
    instance_root: Path,
    exposure: ProductionEdgeExposure,
    runner: CommandRunner,
    occupied_networks: Sequence[NetworkOccupation] | None = None,
    allowed_plan_id: str | None = None,
    allowed_candidate_project: str | None = None,
    allowed_storage_binding: tuple[str, str] | None = None,
    formal_subnet: ipaddress.IPv4Network | None = None,
) -> None:
    """证明首装目标严格缺席，保留已取消历史，仅豁免同一未完成 journal 的 candidate 对象。

    ``allowed_*`` 只允许当前 candidate 的登记和 Compose 项目；``allowed_storage_binding`` 必须来自
    同一 journal 已耐久写入的 owner intent，并只允许该身份处于 control-only、preparing、prepared、publishing 或 active。
    正式 unit、宿主文件与生产项目从不收养。调用方在 plan 构造和 promotion 持锁阶段复用本函数，
    避免两套基线语义漂移。
    """

    index = DeploymentIndexSnapshot.read(layout)
    for plan_id in index.deployments:
        if plan_id == allowed_plan_id:
            continue
        plan, registered_layout, run = load_registered_run(layout.plan_file(plan_id), index_snapshot=index)
        if (
            registered_layout.root != layout.root
            or plan.get("deployment_kind") != "install"
            or plan.get("mode") != "candidate"
            or run.get("status") != DeploymentRunStatus.CANCELLED_CANDIDATE_CLEANED.value
        ):
            raise control_error(
                "DEPLOYMENT_BASELINE_AMBIGUOUS",
                "install registration baseline",
                "活动基线缺失且仍有未完成取消的发布事务",
                "从原 journal 恢复，或先对未进入发布的候选执行 candidate-abort；安装记录登记",
            )
    index.require_unchanged()

    storage_control_root = instance_root / STORAGE_GENERATION_CONTROL_PATH
    if os.path.lexists(storage_control_root):
        if allowed_storage_binding is None:
            raise control_error(
                "DEPLOYMENT_BASELINE_AMBIGUOUS",
                "install storage baseline",
                "首装目标存在不属于同一未完成 journal 的正式存储残留",
                "保留全部存储；按拥有它的 journal 恢复或人工核清",
            )
        install_storage_recovery_state(
            instance_root,
            expected_binding=allowed_storage_binding,
        )

    systemd = policy.policy.systemd
    host_entries = [
        *(systemd.unit_directory / unit for unit in edge_unit_names(policy)),
        *systemd.managed_file_targets,
        layout.operator_entry(systemd.operator_executable.name),
    ]
    if any(os.path.lexists(path) for path in host_entries):
        raise control_error(
            "DEPLOYMENT_BASELINE_AMBIGUOUS",
            "install host baseline",
            "首装目标存在受管 unit、运行入口、策略或活动指针",
            "不要自动覆盖；按原 journal 恢复或人工核清精确残留",
        )

    for unit in edge_unit_names(policy):
        load_state = runner.run(
            ("systemctl", "show", "--property=LoadState", unit),
            check=False,
        )
        if load_state.returncode != 0 or systemd_property_value(load_state.stdout, "LoadState") != "not-found":
            raise control_error(
                "DEPLOYMENT_BASELINE_AMBIGUOUS",
                unit,
                "首装目标的受管 systemd unit 已加载或无法证明不存在",
                "不要自动收养；核清 unit 及其生成器来源后重试",
            )

    identity = DeploymentInstanceIdentity(layout.root)
    permitted_projects = (
        frozenset({allowed_candidate_project}) if allowed_candidate_project is not None else frozenset()
    )
    container_projects = _managed_compose_projects(runner, identity.instance_id)
    networks = occupied_networks if occupied_networks is not None else _occupied_networks(runner)
    network_projects = {item.compose_project for item in networks if item.instance_id == identity.instance_id}
    if (container_projects | network_projects) - permitted_projects:
        raise control_error(
            "DEPLOYMENT_BASELINE_AMBIGUOUS",
            "install compose baseline",
            "首装目标存在不属于同一未完成 journal 的受管 Compose 容器、项目或网络",
            "不要按名称批量清理；核对精确对象登记和原 journal",
        )
    if formal_subnet is not None and any(formal_subnet.overlaps(item.network) for item in networks):
        raise control_error(
            "DEPLOYMENT_NETWORK_OCCUPIED",
            "DEPLOY_NETWORK_CIDR",
            "正式子网与既有 Docker 网络或宿主路由重叠",
            "保留既有网络，显式配置空闲的私有 IPv4 /24 子网",
        )
    try:
        assert_public_endpoint_bindable(exposure)
    except DeploymentControlError as exc:
        raise control_error(
            "DEPLOYMENT_BASELINE_AMBIGUOUS",
            "install public endpoint baseline",
            "首装目标端口已占用或无法证明可用",
            "不要接管未知进程；核清端口占用与原 journal 后重试",
            human_locations=diagnostic_locations(exc),
        ) from exc


def install_runtime_baseline_digest() -> str:
    """返回严格缺席首装基线的稳定摘要。"""

    return sha256_bytes(
        canonical_json_bytes(
            {
                "schema": "lyraflockDeploymentInstallRuntimeBaseline/v1",
                "status": "absent",
            }
        )
    )


def _select_candidate_subnet(
    policy: CandidateNetworkPolicy,
    occupied: Sequence[NetworkOccupation],
    *,
    registered_slot: int | None = None,
    registered_project: str | None = None,
) -> tuple[int, ipaddress.IPv4Network]:
    """从中央地址池确定性选择或复核一个候选子网。

    参数:
        policy（CandidateNetworkPolicy）表示地址池、子网前缀和角色偏移的唯一策略。
        occupied（Sequence[NetworkOccupation]）表示当前 Docker 网络与宿主路由占用证据。
        registered_slot（int | None）表示续跑时 plan 已冻结的地址池槽位。
        registered_project（str | None）表示续跑时该槽位唯一允许的 Compose 项目。

    返回:
        tuple[int, ipaddress.IPv4Network]: 可用槽位序号及其确定性 IPv4 子网。

    异常:
        DeploymentControlError: 续跑登记不完整、证据漂移、发生冲突或地址池耗尽时抛出。
    """

    subnets = tuple(policy.pool.subnets(new_prefix=policy.subnet_prefix))
    if (registered_slot is None) != (registered_project is None):
        raise control_error(
            "CANDIDATE_NETWORK_REGISTRATION_INVALID",
            "candidate network",
            "登记候选网段缺少 slot 或 Compose 项目身份",
            "核对 deployment index 与原始 plan",
        )
    if registered_slot is not None:
        if not 0 <= registered_slot < len(subnets):
            raise control_error(
                "CANDIDATE_NETWORK_REGISTRATION_INVALID",
                "candidate network",
                "登记候选 slot 已超出当前拓扑池",
                "恢复原拓扑契约或重新生成候选",
            )
        selected = subnets[registered_slot]
        owned = tuple(
            item for item in occupied if item.source == "docker" and item.compose_project == registered_project
        )
        if len(owned) > 1 or (owned and owned[0].network != selected):
            raise control_error(
                "CANDIDATE_NETWORK_EVIDENCE_DRIFT",
                "candidate network",
                "登记 Compose 项目网络数量或网段发生漂移",
                "不要猜测相似网络；核对该 plan 的 Docker 网络证据",
            )
        conflicts = tuple(
            item
            for item in occupied
            if selected.overlaps(item.network)
            and not (
                item.source == "docker" and item.compose_project == registered_project and item.network == selected
            )
        )
        if conflicts:
            raise control_error(
                "CANDIDATE_NETWORK_EVIDENCE_DRIFT",
                "candidate network",
                "登记候选网段与当前 Docker 网络或宿主路由冲突",
                "保留原候选不动并消除真实冲突后续跑",
            )
        return registered_slot, selected
    for index, subnet in enumerate(subnets):
        if not any(subnet.overlaps(item.network) for item in occupied):
            return index, subnet
    raise control_error(
        "CANDIDATE_NETWORK_POOL_EXHAUSTED",
        "candidate_network.pool",
        "候选地址池没有可用子网",
        "从唯一拓扑策略调整地址池或移除真实冲突后重试",
    )


def resolve_environment(
    *,
    profile: Mapping[str, str],
    source_root: Path,
    contract: ProfileContract,
    policy: EdgeRuntimePolicyDocument,
    commit: str,
    build_time: str,
    recipe_digest: str,
    image_tag: str,
    project_name: str,
    instance_root: Path,
    storage_generation: str,
    topology: RuntimeTopologyProjection | None = None,
    candidate_policy: CandidateNetworkPolicy | None,
    candidate_allocation: CandidateNetworkAllocation | None = None,
) -> dict[str, str]:
    """由 Profile、机器契约和 plan 派生完整闭合运行环境。

    参数:
        profile（Mapping[str, str]）表示已规范化的稀疏操作者配置。
        source_root（Path）表示包含 release 身份投影的源码根。
        contract（ProfileContract）表示 env 模板与输入规格形成的键闭集。
        policy（EdgeRuntimePolicyDocument）表示已校验的边缘生命周期策略及同次读取源文档。
        commit（str）表示待发布源码的完整 Git 提交。
        build_time（str）表示提交身份绑定的构建时间。
        recipe_digest（str）表示规范镜像构建配方摘要。
        image_tag（str）表示提交和配方共同形成的唯一镜像标签。
        project_name（str）表示 plan 冻结的 Compose 项目名。
        instance_root（Path）表示当前候选或生产运行实例根。
        storage_generation（str）表示运行环境绑定的存储代次引用。
        candidate_policy（CandidateNetworkPolicy | None）表示候选边缘绑定策略；正式环境为 ``None``。
        candidate_allocation（CandidateNetworkAllocation | None）表示已选子网的 bridge 来源分配；
            正式环境为 ``None``。

    返回:
        dict[str, str]: 与 env.template 键集合严格相等的完整运行环境。

    异常:
        DeploymentControlError: release 身份、数据库投影、策略或最终键闭集不闭合时抛出。
    """

    values = dict(contract.template_values)
    values.update(contract.settings_operator_defaults)
    role_specs = deployment_input_specs_by_role()
    for name in contract.settings_operator_names:
        if name in profile:
            values[name] = profile[name]
    for spec in DEPLOYMENT_INPUT_SPECS:
        if spec.exposure == "profile" and spec.name in profile:
            values[spec.name] = profile[spec.name]
    values[role_specs["instance_root"].name] = str(instance_root)
    release_identity_path = release_input_path(
        source_root,
        "release_identity_digest",
    )
    release_identity_label = release_identity_path.relative_to(source_root).as_posix()
    release_identity = load_json_file(
        release_identity_path,
        label=release_identity_label,
    )
    module_versions = _required_mapping(
        release_identity,
        "module_versions",
        label="release.module_versions",
    )
    try:
        SchemaIdentity.from_release_module_versions(module_versions)
    except (KeyError, TypeError, ValueError) as exc:
        raise control_error(
            "RELEASE_SCHEMA_IDENTITY_INVALID",
            release_identity_label,
            "发布身份缺少 PostgreSQL Schema",
            "通过 release identity 同步器恢复清单",
        ) from exc
    runtime_topology = load_topology(source_root) if topology is None else topology
    derived_values = {
        "build_commit": commit,
        "build_time": build_time,
        "build_recipe_digest": recipe_digest,
        "image_tag": image_tag,
        "compose_project": project_name,
        "deployment_instance_id": DeploymentInstanceIdentity(
            Path(profile[role_specs["deployment_root"].name])
        ).instance_id,
        "backend_ipv4": str(runtime_topology.backend_ipv4_address),
        "gateway_ipv4": str(runtime_topology.gateway_ipv4_address),
        "network_cidr": str(runtime_topology.network_subnet),
        "application_state": str(instance_root / LOCAL_STATE_PATH),
        "plugin_configuration_root": str(Path(profile[role_specs["plugin_configuration_file"].name]).parent),
        "storage_generation": storage_generation,
    }
    for spec in DEPLOYMENT_INPUT_SPECS:
        if spec.derived_value_kind is not None:
            values[spec.name] = derived_values[spec.derived_value_kind]
    secret_root = Path(profile[role_specs["secret_root"].name])
    for binding in DEPLOYMENT_SECRET_BINDINGS:
        values[binding.host_environment_name] = str(binding.host_path(
            instance_root=instance_root, shared_root=secret_root,
        ))
    tls_root = Path(profile[role_specs["edge_tls_root"].name])
    for environment_name, file_name in _tls_host_file_names().items():
        values[environment_name] = str(tls_root / file_name)
    acl = policy.policy.acl
    if (candidate_policy is None) != (candidate_allocation is None):
        raise control_error(
            "CANDIDATE_NETWORK_ALLOCATION_INVALID",
            "candidate network",
            "候选网络策略与已选 bridge 分配必须同时存在",
            "从冻结候选子网重新解析网络分配",
        )
    if candidate_policy is not None and candidate_allocation is not None:
        # 公开监听保留 Profile 事实；候选回环临时发布只由冻结拓扑和 Compose override 定义。
        values[acl.source_cidr_environment] = str(candidate_allocation.bridge_gateway_source_network)
    actual_names = frozenset(values)
    expected_names = frozenset(contract.template_values)
    if actual_names != expected_names:
        raise control_error(
            "RESOLVED_ENV_CLOSURE_INVALID",
            "resolved env",
            "完整部署环境键闭集与 env.template 投影不一致",
            "修复部署输入契约和模板投影后重试",
        )
    return values


def build_plan(
    *,
    profile_path: Path,
    source_root: Path,
    mode: str,
    runner: CommandRunner,
    package_input: bool = False,
) -> DeploymentPlanContext:
    """只读构造 candidate 或 production 的脱敏计划和私有执行上下文。

    从 root 独占的干净源码或标准包及稀疏 Profile 普通文件加载输入，查询 Docker 和宿主路由，
    源码输入另核 Git 身份，冻结实例、知识安装、活动状态、网络及保护清单。返回的上下文包含规范
    plan 和未持久化的敏感执行值；不创建发布、实例或数据库对象。
    模式、输入、活动状态、网络或契约校验失败时抛出 ``DeploymentControlError``。
    """

    if mode not in DEPLOYMENT_PLAN_MODES:
        raise control_error(
            "PLAN_MODE_INVALID",
            "mode",
            "plan mode 不受支持",
            "使用 candidate 或 production",
        )
    commit, build_time, tree_digest, tracked_files, package = deployment_input_snapshot(
        source_root,
        runner,
        package_input=package_input,
    )
    validate_control_python_runtime(source_root)
    policy = load_release_runtime_policy(source_root)
    contract = profile_contract(source_root)
    profile = load_profile(profile_path, contract)
    if package is not None:
        profile = package_profile_values(profile, contract)
    instance_binding, policy, topology = project_instance(
        profile,
        policy,
        load_json_file(release_input_path(source_root, "runtime_topology_digest"), label="runtime topology"),
    )
    instance_binding_digest = sha256_bytes(canonical_json_bytes(instance_binding) + b"\n")
    role_specs = deployment_input_specs_by_role()
    from deploy.instance_entry import require_entry_available

    require_entry_available(
        DeploymentInstanceIdentity(Path(profile[role_specs["deployment_root"].name])),
        profile[role_specs["command_name"].name],
    )
    installation_file = profile[role_specs["knowledge_installation"].name]
    knowledge_binding = capture_knowledge_query_binding(Path(installation_file), runner)
    knowledge_binding_digest = sha256_bytes(canonical_json_bytes(knowledge_binding) + b"\n")
    protected_instances_digest = require_profile_protected_instances(profile, knowledge_binding=knowledge_binding)
    try:
        edge_public_identity = load_edge_public_identity(
            Path(profile[role_specs["edge_tls_root"].name]),
            require_host_contract=False,
        )
    except (KeyError, EdgePublicIdentityError) as exc:
        raise control_error(
            "EDGE_PUBLIC_IDENTITY_INVALID",
            "TLS public identity",
            "外部调用 IPv4 身份文档缺失或内容不符合闭合合同",
            "在登记 TLS 根创建版本化公共身份文档后重试",
        ) from exc
    supply_chain = load_supply_chain_build_inputs(source_root)
    build_sources = {
        name: profile.get(name, "")
        for name in DEPLOYMENT_BUILD_RECIPE_SPEC.build_source_environment_names(
            DEPLOYMENT_IMAGE_SPECS,
            DEPLOYMENT_INPUT_SPECS,
        )
    }
    recipe_digest = package.recipe_digest if package is not None else build_recipe_digest(
        source_root,
        build_sources=build_sources,
    )
    image_tag = DEPLOYMENT_IDENTITY_POLICY.image_tag(
        commit,
        recipe_digest,
        instance_id=str(instance_binding["instance_id"]),
    )
    profile_digest = sha256_bytes(render_env(profile))
    deployment_layout = DeploymentLayout(Path(profile[role_specs["deployment_root"].name]))
    complete_install_plan_history = install_plan_history_snapshot(deployment_layout)
    instance_root = Path(profile[role_specs["instance_root"].name])
    active_binding = active_storage_binding(instance_root)
    pointer_path = registered_pointer_path(policy)
    active_release = active_release_path(policy)
    if active_release is not None or active_binding is not None:
        raise control_error(
            "DEPLOYMENT_BASELINE_AMBIGUOUS",
            "active deployment",
            "当前入口仅支持全新安装，目标已有活动发布或正式存储",
            "保持已有实例不变，选择独立的空目录和存储后重新规划",
        )
    deployment_kind = "install"
    active_runtime_baseline_digest = install_runtime_baseline_digest()
    storage_control_root = instance_root / STORAGE_GENERATION_CONTROL_PATH
    release_input_digests = {
        spec.digest_key: sha256_bytes(read_entire_stable_file(source_root / spec.relative_path))
        for spec in DEPLOYMENT_RELEASE_INPUT_SPECS
    }
    release_identity_path = release_input_path(
        source_root,
        "release_identity_digest",
    )
    target_schemas = _schema_identity(release_identity_path)
    active_release_digest = file_state_digest(pointer_path)
    active_storage_digest = directory_tree_digest(storage_control_root)
    install_plan_history = _install_plan_history_for_plan_build(
        layout=deployment_layout,
        history=complete_install_plan_history,
        mode=mode,
        source={
            "commit": commit,
            "tree_digest": tree_digest,
        },
        recipe_digest=recipe_digest,
        stable_inputs={
            **({"package_description_digest": package.description_digest} if package is not None else {}),
            "protected_instances_digest": protected_instances_digest,
            "instance_binding_digest": instance_binding_digest,
            "knowledge_query_binding_digest": knowledge_binding_digest,
            "profile_digest": profile_digest,
            "edge_public_identity_digest": edge_public_identity.digest,
            **release_input_digests,
            "active_release_digest": active_release_digest,
            "active_storage_digest": active_storage_digest,
            "active_runtime_baseline_digest": active_runtime_baseline_digest,
        },
    )
    seed = sha256_bytes(
        canonical_json_bytes(
            {
                **({"package": package.description_digest} if package is not None else {}),
                "commit": commit,
                "tree": tree_digest,
                "profile": profile_digest,
                "protected_instances": protected_instances_digest,
                "instance_binding": instance_binding_digest,
                "edge_public_identity": edge_public_identity.digest,
                "recipe": recipe_digest,
                "release_inputs": release_input_digests,
                "knowledge_query_binding": knowledge_binding_digest,
                "active_release": active_release_digest,
                "active_storage": active_storage_digest,
                "active_runtime_baseline": active_runtime_baseline_digest,
                "install_plan_history": install_plan_history.digest,
                "deployment_kind": deployment_kind,
            }
        )
    )
    candidate_ref = DEPLOYMENT_IDENTITY_POLICY.candidate_ref(seed)
    generation_ref = DEPLOYMENT_IDENTITY_POLICY.storage_generation_ref(seed)
    instance_ref = DEPLOYMENT_IDENTITY_POLICY.storage_instance_ref(seed)
    production_seed = sha256_bytes((seed + ":production-postgres").encode("ascii"))
    production_generation_ref = DEPLOYMENT_IDENTITY_POLICY.storage_generation_ref(production_seed)
    production_instance_ref = DEPLOYMENT_IDENTITY_POLICY.storage_instance_ref(production_seed)
    project_name = DEPLOYMENT_PROJECT_NAME_POLICY.candidate(seed)
    release_id = DEPLOYMENT_IDENTITY_POLICY.release_id(
        commit,
        tree_digest,
        seed,
    )
    release_layout = deployment_layout.release_layout(release_id)
    candidate_layout = deployment_layout.candidate_layout(candidate_ref)
    occupied = _occupied_networks(runner)
    retained_plan_ids = {entry.plan_id for entry in install_plan_history.entries}
    resumed_entries = tuple(
        entry for entry in complete_install_plan_history.entries if entry.plan_id not in retained_plan_ids
    )
    resumed_plan_id = resumed_entries[0].plan_id if len(resumed_entries) == 1 else None
    resumed_project: str | None = None
    if resumed_plan_id is not None:
        resumed_plan, resumed_layout = load_registered_plan(deployment_layout.plan_file(resumed_plan_id))
        resumed_candidate = resumed_plan.get("candidate")
        if (
            resumed_layout.root != deployment_layout.root
            or not isinstance(resumed_candidate, Mapping)
            or resumed_candidate.get("project_name") != project_name
        ):
            raise control_error(
                "DEPLOYMENT_BASELINE_AMBIGUOUS",
                "install recovery",
                "可续跑登记与本次冻结 candidate 项目身份不一致",
                "不要接管现有对象；从原 plan 路径恢复或核清登记",
            )
        resumed_project = project_name
    require_install_baseline_absent(
        policy=policy,
        layout=deployment_layout,
        instance_root=instance_root,
        exposure=install_exposure_from_profile(profile),
        runner=runner,
        occupied_networks=occupied,
        allowed_plan_id=resumed_plan_id,
        allowed_candidate_project=resumed_project,
        formal_subnet=topology.network_subnet,
    )
    registered_network = registered_candidate_network(
        deployment_layout,
        candidate_ref,
        expected_project=project_name,
    )
    candidate_slot, candidate_subnet = _select_candidate_subnet(
        topology.candidate_network,
        occupied,
        registered_slot=(registered_network.slot if registered_network is not None else None),
        registered_project=(registered_network.compose_project if registered_network is not None else None),
    )
    candidate_topology = topology.for_candidate(candidate_subnet)
    candidate_allocation = topology.candidate_network.resolve(candidate_subnet)
    candidate_environment = resolve_environment(
        profile=profile,
        source_root=source_root,
        contract=contract,
        policy=policy,
        commit=commit,
        build_time=build_time,
        recipe_digest=recipe_digest,
        image_tag=image_tag,
        project_name=project_name,
        instance_root=candidate_layout.instance_root,
        storage_generation=generation_ref,
        topology=candidate_topology,
        candidate_policy=topology.candidate_network,
        candidate_allocation=candidate_allocation,
    )

    # 首装计划必须在确认前冻结将要创建的正式应用 PG 数据库身份与完整环境，但这里只计算路径和摘要，
    # 不建立目录、状态文件或数据库。正式存储初始化严格留在 promotion 首个 mutation 阶段。
    production_environment = resolve_environment(
        profile=profile,
        source_root=source_root,
        contract=contract,
        policy=policy,
        commit=commit,
        build_time=build_time,
        recipe_digest=recipe_digest,
        image_tag=image_tag,
        project_name=DEPLOYMENT_PROJECT_NAME_POLICY.production(release_id),
        instance_root=instance_root,
        storage_generation=production_generation_ref,
        topology=topology,
        candidate_policy=None,
        candidate_allocation=None,
    )

    from scripts.common.deployment_package import package_snapshot_digest

    plan_without_id: dict[str, Any] = {
        "schema": PACKAGE_PLAN_SCHEMA if package is not None else PLAN_SCHEMA,
        **({"package": {
            "description_sha256": package.description_digest,
            "payload_digest": package.payload_digest,
            "snapshot_digest": package_snapshot_digest(package),
        }} if package is not None else {}),
        "instance": {key: instance_binding[key] for key in ("instance_id", "command_name", "network_cidr")},
        "mode": mode,
        "deployment_kind": deployment_kind,
        "source": {
            "commit": commit,
            "tree_digest": tree_digest,
        },
        "inputs": {
            **({"package_description_digest": package.description_digest} if package is not None else {}),
            "protected_instances_digest": protected_instances_digest,
            "instance_binding_digest": instance_binding_digest,
            "knowledge_query_binding_digest": knowledge_binding_digest,
            "knowledge_query_compose_digest": sha256_bytes(knowledge_compose_bytes(knowledge_binding, release_layout)),
            "profile_digest": profile_digest,
            "edge_public_identity_digest": edge_public_identity.digest,
            "candidate_resolved_env_digest": sha256_bytes(render_env(candidate_environment)),
            "production_resolved_env_digest": sha256_bytes(render_env(production_environment)),
            **release_input_digests,
            "active_release_digest": active_release_digest,
            "active_storage_digest": active_storage_digest,
            "active_runtime_baseline_digest": active_runtime_baseline_digest,
            "install_plan_history_digest": install_plan_history.digest,
        },
        "release": {
            "release_id": release_id,
            "candidate_ref": candidate_ref,
        },
        "build": {
            "build_time": build_time,
            "recipe_digest": recipe_digest,
            "image_tag": image_tag,
            "images": {spec.role: f"{spec.repository}:{image_tag}" for spec in DEPLOYMENT_IMAGE_SPECS},
            **({"prebuilt": {role: dict(value) for role, value in package.images.items()}}
               if package is not None else {"builder": {
                "name": f"lyraflock-{sha256_bytes(str(deployment_layout.root).encode())[:16]}",
                "driver": "docker-container",
                "buildx_version": supply_chain.deployment_tools["buildx_version"],
                "buildkit_image": supply_chain.deployment_tools["buildkit_image"],
                "load": True,
                "cache": {
                    "max_used_space": BUILDER_MAX_USED_SPACE,
                    "reserved_space": BUILDER_RESERVED_SPACE,
                },
            }}),
        },
        "candidate": {
            "project_name": project_name,
            "network_slot": candidate_slot,
            "generation_ref": generation_ref,
            "instance_ref": instance_ref,
        },
        "production_storage": {"generation_ref": production_generation_ref, "instance_ref": production_instance_ref},
        "schemas": target_schemas,
        "observation": {
            "duration_seconds": OBSERVATION_SECONDS,
            "checkpoints_seconds": list(OBSERVATION_CHECKPOINT_SECONDS),
        },
    }
    plan_id = sha256_bytes(canonical_json_bytes(plan_without_id))[:PLAN_ID_HEX_LENGTH]
    plan = dict(plan_without_id)
    plan["plan_id"] = plan_id
    if package is not None:
        from agent_contracts.deployment.knowledge_query import knowledge_query_generated_files
        from deploy.control_plane.local_io import atomic_write_temporary_path
        from scripts.common.deployment_package import validate_package_path_budget

        staging = release_layout.root.with_name(f".{release_layout.root.name}.partial")
        staged_release = DeploymentReleaseLayout(staging)
        generated = (
            *release_layout.generated_files, *release_layout.instance_generated_files,
            *knowledge_query_generated_files(release_layout), *staged_release.generated_files,
            *staged_release.instance_generated_files, deployment_layout.plan_file(plan_id),
            deployment_layout.run_file(plan_id), deployment_layout.deployment_index_file,
            deployment_layout.candidate_evidence_file(plan_id), candidate_layout.compose_override,
            candidate_layout.rendered_compose,
        )
        validate_package_path_budget(
            roots=(release_layout.root, staging), relative_paths=tracked_files,
            generated_paths=(*generated, deployment_layout.deployment_lock_file,
                             *(atomic_write_temporary_path(path) for path in generated)),
        )
    return DeploymentPlanContext(
        plan=plan,
        profile=profile,
        profile_path=profile_path,
        source_root=source_root,
        tracked_files=tracked_files,
        deployment_layout=deployment_layout,
        release_layout=release_layout,
        candidate_layout=candidate_layout,
        candidate_topology=candidate_topology,
        candidate_environment=candidate_environment,
        production_environment=production_environment,
        edge_public_identity_ipv4s=edge_public_identity.public_ipv4s,
        runtime_policy=policy,
        topology=topology,
        knowledge_query_binding=knowledge_binding,
        instance_binding=instance_binding,
    )


def _schema_identity(path: Path) -> Mapping[str, int]:
    """读取发布清单声明的认证与会话 PostgreSQL 结构版本。

    参数:
        path（Path）表示 ``release/current.json`` 机器文件。

    返回:
        Mapping[str, int]: 以认证、会话职责索引的发布版本。

    异常:
        DeploymentControlError: 发布清单缺少认证或会话结构版本，或其类型非法时抛出。
    """

    release_label = RELEASE_IDENTITY_PATH.as_posix()
    release = load_json_file(path, label=release_label)
    modules = _required_mapping(
        release,
        "module_versions",
        label="release.module_versions",
    )
    try:
        return SchemaIdentity.from_release_module_versions(modules).as_role_mapping()
    except ValueError as exc:
        raise control_error(
            "RELEASE_SCHEMA_IDENTITY_INVALID",
            release_label,
            "发布清单中的认证或会话 PostgreSQL 结构版本不完整",
            "运行 release identity 同步器恢复清单",
        ) from exc


def host_file_contract_preflight(
    environment: Mapping[str, str],
    *,
    secret_bindings: Sequence[DeploymentSecretBinding] | None = None,
    tls_bindings: Sequence[DeploymentTlsBinding] | None = None,
) -> dict[str, int]:
    """只读取元数据，聚合验证一套 resolved env 的 Secret/TLS 文件边界。

    参数:
        environment（Mapping[str, str]）表示由中央绑定派生的完整宿主文件路径映射。
        secret_bindings（Sequence[DeploymentSecretBinding] | None）表示本发布声明的 Secret
            文件闭集；为空时使用当前中央绑定全集。
        tls_bindings（Sequence[DeploymentTlsBinding] | None）表示本发布声明的 TLS 文件闭集；
            为空时使用当前中央绑定全集。

    返回:
        dict[str, int]: 通过身份、大小、owner 和 mode 检查的 Secret 与 TLS 文件数量。

    异常:
        DeploymentControlError: 任一宿主私密文件或完整父链不符合绑定契约时聚合抛出。
    """

    diagnostics: list[Diagnostic] = []
    checked_secret_files = 0
    checked_tls_files = 0
    validated_host_directories: set[Path] = set()
    effective_secret_bindings = (
        DEPLOYMENT_SECRET_BINDINGS if secret_bindings is None else tuple(secret_bindings)
    )
    effective_tls_bindings = DEPLOYMENT_TLS_BINDINGS if tls_bindings is None else tuple(tls_bindings)
    for secret_binding in effective_secret_bindings:
        raw_path = environment.get(secret_binding.host_environment_name)
        if not isinstance(raw_path, str) or not raw_path:
            diagnostics.append(
                Diagnostic(
                    "HOST_SECRET_FILE_UNAVAILABLE",
                    secret_binding.host_environment_name,
                    "resolved env 缺少宿主 Secret 文件路径",
                    "从 DeploymentSecretBinding 重新生成完整环境",
                )
            )
            continue
        path = Path(raw_path)
        try:
            _validate_root_exclusive_directory_chain(
                path.parent,
                validated_host_directories,
            )
            metadata = path.lstat()
            parent_metadata = path.parent.lstat()
            path_is_canonical = path.resolve(strict=True) == path
        except OSError:
            diagnostics.append(
                Diagnostic(
                    "HOST_SECRET_FILE_UNAVAILABLE",
                    secret_binding.host_environment_name,
                    "宿主 Secret 文件或完整父链不可读取或可被替换",
                    "按 DeploymentSecretBinding 创建规范文件并恢复权限",
                )
            )
            continue
        invalid = (
            not path_is_canonical
            or stat.S_ISLNK(metadata.st_mode)
            or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or metadata.st_size > secret_binding.max_bytes
            or (not secret_binding.allow_empty and metadata.st_size == 0)
            or stat.S_ISLNK(parent_metadata.st_mode)
            or not stat.S_ISDIR(parent_metadata.st_mode)
        )
        if os.name == "posix":
            invalid = invalid or (
                metadata.st_uid != secret_binding.owner_uid
                or metadata.st_gid != secret_binding.owner_gid
                or stat.S_IMODE(metadata.st_mode) != secret_binding.mode
                or parent_metadata.st_uid != secret_binding.parent_owner_uid
                or parent_metadata.st_gid != secret_binding.parent_owner_gid
                or stat.S_IMODE(parent_metadata.st_mode) != secret_binding.parent_mode
            )
        if invalid:
            diagnostics.append(
                Diagnostic(
                    "HOST_SECRET_FILE_CONTRACT_INVALID",
                    secret_binding.host_environment_name,
                    "宿主 Secret 文件身份、大小、所有者或权限不符合中央绑定",
                    "按 DeploymentSecretBinding 修复文件与完整父链",
                )
            )
            continue
        checked_secret_files += 1
    for tls_binding in effective_tls_bindings:
        raw_path = environment.get(tls_binding.host_environment_name)
        if not isinstance(raw_path, str) or not raw_path:
            diagnostics.append(
                Diagnostic(
                    "HOST_TLS_FILE_UNAVAILABLE",
                    tls_binding.host_environment_name,
                    "resolved env 缺少宿主 TLS 文件路径",
                    "从 DeploymentTlsBinding 重新生成完整环境",
                )
            )
            continue
        path = Path(raw_path)
        try:
            _validate_root_exclusive_directory_chain(
                path.parent,
                validated_host_directories,
            )
            metadata = path.lstat()
            path_is_canonical = path.resolve(strict=True) == path
        except OSError:
            diagnostics.append(
                Diagnostic(
                    "HOST_TLS_FILE_UNAVAILABLE",
                    tls_binding.host_environment_name,
                    "宿主 TLS 文件或完整父链不可读取或可被替换",
                    "按 DeploymentTlsBinding 创建规范文件并恢复权限",
                )
            )
            continue
        invalid = (
            not path_is_canonical
            or stat.S_ISLNK(metadata.st_mode)
            or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or metadata.st_size == 0
            or metadata.st_size > tls_binding.max_bytes
        )
        if os.name == "posix":
            invalid = invalid or (
                metadata.st_uid != tls_binding.host_owner_uid
                or metadata.st_gid != tls_binding.host_owner_gid
                or stat.S_IMODE(metadata.st_mode) != tls_binding.host_mode
            )
        if invalid:
            diagnostics.append(
                Diagnostic(
                    "HOST_TLS_FILE_CONTRACT_INVALID",
                    tls_binding.host_environment_name,
                    "宿主 TLS 文件身份、大小、所有者或权限不符合中央绑定",
                    "按 DeploymentTlsBinding 修复规范文件",
                )
            )
            continue
        checked_tls_files += 1
    if diagnostics:
        raise DeploymentControlError(*diagnostics)
    return {
        "secret_files": checked_secret_files,
        "tls_files": checked_tls_files,
    }


def require_plan_edge_public_identity(
    *,
    profile: Mapping[str, str],
    plan: Mapping[str, Any],
    require_host_contract: bool,
) -> EdgePublicIdentityMaterial:
    """读取独立公共身份并要求其规范摘要仍匹配当前 plan。

    参数:
        profile（Mapping[str, str]）表示 plan 冻结的稀疏部署 Profile。
        plan（Mapping[str, Any]）表示必须登记公共身份摘要的当前 plan。
        require_host_contract（bool）表示是否强制生产宿主文件元数据。

    返回:
        EdgePublicIdentityMaterial: 摘要与 plan 一致的公共身份材料。
    """

    roles = deployment_input_specs_by_role()
    inputs = plan.get("inputs")
    try:
        if not isinstance(inputs, Mapping):
            raise TypeError
        tls_root_value = profile[roles["edge_tls_root"].name]
        expected_digest = inputs.get("edge_public_identity_digest")
        if not isinstance(expected_digest, str) or SHA256_HEX_PATTERN.fullmatch(expected_digest) is None:
            raise ValueError
        material = load_edge_public_identity(
            Path(tls_root_value),
            require_host_contract=require_host_contract,
        )
    except (KeyError, TypeError, ValueError, EdgePublicIdentityError) as exc:
        raise control_error(
            "EDGE_PUBLIC_IDENTITY_INVALID",
            "TLS public identity",
            "外部调用 IPv4 身份文件、权限或 plan 摘要不可验证",
            "保持现网并从登记 TLS 根恢复规范公共身份文档",
        ) from exc
    if material.digest != expected_digest:
        raise control_error(
            "EDGE_PUBLIC_IDENTITY_DRIFT",
            "TLS public identity",
            "外部调用 IPv4 身份在 plan 生成后发生变化",
            "核对原计划冻结的 TLS 公共身份、IPv4 集合与对应证书材料",
        )
    return material


def require_profile_protected_instances(
    profile: Mapping[str, str], *, knowledge_binding: Mapping[str, Any] | None = None,
    plan: Mapping[str, Any] | None = None,
) -> str:
    """核对部署资源与同机保护清单，返回参与计划身份的清单原文 SHA-256。

    根据已校验 Profile 和可选知识实例绑定，检查目录、宿主命令、端口及网段冲突。首次规划可
    不传 plan；执行和恢复时须传入原计划，并要求清单摘要与之相符。清单不可证明、摘要缺失或
    变化、资源冲突时抛出 ``DeploymentControlError``，不改写保护清单。
    """

    roles = deployment_input_specs_by_role()
    root_roles: tuple[DeploymentInputRole, ...] = (
        "deployment_root", "instance_root", "secret_root", "edge_tls_root",
    )
    roots = [Path(profile[roles[role].name]).as_posix() for role in root_roles]
    roots.append(Path(profile[roles["plugin_configuration_file"].name]).parent.as_posix())
    ports = [port for _address, port in install_exposure_from_profile(profile).bindings]
    networks = [profile[roles["network_cidr"].name]]
    if knowledge_binding is not None:
        identity = knowledge_binding["deployment_identity"]
        roots.append(str(identity["approved_test_root"]))
        resources = KnowledgeInstanceResourcesV1.from_object(identity["instance_resources"])
        network = resources.network_plan
        networks.extend((network.data_subnet, network.embedding_subnet, network.application_subnet))
        if network.postgres_admin_port is not None:
            ports.append(network.postgres_admin_port)
    expected = None
    if plan is not None:
        inputs = plan.get("inputs")
        expected = inputs.get("protected_instances_digest") if isinstance(inputs, Mapping) else None
        if not isinstance(expected, str) or re.fullmatch(r"[a-f0-9]{64}", expected) is None:
            raise control_error("PROTECTED_INSTANCES_DIGEST_MISSING", "plan inputs",
                              "原计划缺少同机保护清单摘要", "重新生成包含明确保护清单的计划")
    try:
        return check_protected_instances(
            Path(profile[roles["protected_instances_file"].name]), roots=roots,
            command_names=(profile[roles["command_name"].name],), ports=ports, networks=networks,
            expected_digest=expected,
        )
    except (OSError, ValueError, EdgeSecurityError) as exc:
        raise control_error("PROTECTED_INSTANCE_CONFLICT", "DEPLOY_PROTECTED_INSTANCES_FILE",
                          "同机保护清单不可证明、已变化或本次资源与受保护实例冲突",
                          "保留原实例，修复目标资源；保护清单有意变化后须重新生成计划") from exc


def host_capability_preflight(
    context: DeploymentPlanContext,
    runner: CommandRunner,
) -> dict[str, Any]:
    """镜像构建前核验宿主能力和操作者提供的文件，返回身份与版本摘要及文件检查计数。

    复核保护清单和命令入口，核验 root 管理的精确 Python 版本，采集 Docker/Compose 可用版本证据；
    检查 TLS 公共身份、插件配置及 Secret/TLS 文件元数据。候选 PG 角色文件由后续存储阶段生成，
    不属于本次前置文件检查范围。
    宿主不受支持、身份漂移、容器运行时不可用或文件契约失败时抛出 ``DeploymentControlError``。
    """

    if sys.platform != "linux":
        raise control_error(
            "DEPLOYMENT_HOST_UNSUPPORTED",
            "deployment host",
            "候选执行只支持 Linux 宿主",
            "在目标 Linux 宿主运行同一候选操作",
        )
    from deploy.instance_entry import require_entry_available

    require_profile_protected_instances(context.profile, knowledge_binding=context.knowledge_query_binding,
                                        plan=context.plan)
    require_entry_available(
        DeploymentInstanceIdentity(context.deployment_layout.root),
        context.profile[deployment_input_specs_by_role()["command_name"].name],
    )
    try:
        if plan_package_input(context.plan) is None:
            python_executable = edge_install.require_host_python_executable(context.source_root)
        else:
            from deploy.instance_entry import registered_management_python

            python_executable = PurePosixPath(
                registered_management_python(context.release_root, package_preflight=True)
            )
            program = (
                "import sys; from pathlib import Path; root=Path(sys.argv[1]); "
                "sys.path[:0]=[str(root/'src'),str(root)]; "
                "from scripts.operations.edge_security.install import require_host_python_executable; "
                "print(require_host_python_executable(root))"
            )
            observed = runner.run((RegisteredPythonExecutable(str(python_executable)), "-IBS", "-c",
                                   program, str(context.release_root)))
            if observed.stdout.strip() != str(python_executable):
                raise ValueError("包内解释器没有返回最终 release 绑定")
    except (EdgeSecurityError, OSError, ValueError) as exc:
        raise control_error(
            "HOST_PYTHON_RUNTIME_INVALID",
            "deployment host Python",
            "当前解释器未同时满足目标 release 的精确版本和 root 稳定控制边界",
            "用发布身份投影选择 root 管理的精确解释器后重试",
            human_locations=diagnostic_locations(
                exc,
                context.source_root / RELEASE_IDENTITY_PATH,
                Path(sys.executable),
            ),
        ) from exc
    docker_version = runner.run(("docker", "version", "--format", "{{.Server.Version}}")).stdout.strip()
    compose_version = runner.run(("docker", "compose", "version", "--short")).stdout.strip()
    if not docker_version or not compose_version:
        raise control_error(
            "HOST_CONTAINER_RUNTIME_INVALID",
            "Docker Compose",
            "Docker Engine 或 Compose 版本证据为空",
            "恢复可用的 Docker Engine 与 Compose 插件",
        )
    edge_public_identity = require_plan_edge_public_identity(
        profile=context.profile,
        plan=context.plan,
        require_host_contract=True,
    )
    if edge_public_identity.public_ipv4s != context.edge_public_identity_ipv4s:
        raise control_error(
            "EDGE_PUBLIC_IDENTITY_DRIFT",
            "TLS public identity",
            "候选内存上下文与宿主公共身份不一致",
            "停止 candidate 并从当前 Profile 重新生成 plan",
        )
    try:
        plugin_file_count = require_plugin_configuration_files(
            Path(context.candidate_environment["PLUGIN_CONFIGURATION_HOST_FILE"])
        )
    except (OSError, ValueError) as exc:
        raise control_error(
            "HOST_PLUGIN_CONFIGURATION_INVALID", "PLUGIN_CONFIGURATION_HOST_FILE",
            "插件配置目录或凭证文件的宿主身份不符合只读挂载合同",
            "恢复 root 管理目录及 backend 专属可读文件，再重新执行预检",
        ) from exc
    return {
        "python_executable_digest": sha256_bytes(
            python_executable.as_posix().encode("utf-8"),
        ),
        "docker_version_digest": sha256_bytes(docker_version.encode("utf-8")),
        "compose_version_digest": sha256_bytes(compose_version.encode("utf-8")),
        "edge_public_identity_digest": edge_public_identity.digest,
        "plugin_configuration_files": plugin_file_count,
        # 宿主前置材料由操作者提供；候选 PG 角色文件由后续 storage_prepared 产生，不能反向要求其先存在。
        **host_file_contract_preflight(
            context.candidate_environment,
            secret_bindings=tuple(
                binding for binding in DEPLOYMENT_SECRET_BINDINGS
                if not binding.instance_owned
            ),
        ),
    }


def assert_public_endpoint_bindable(
    exposure: ProductionEdgeExposure,
) -> None:
    """短暂绑定后立即释放目标端点，证明停机后可由新 gateway 接管。

    参数:
        exposure（ProductionEdgeExposure）表示已通过正式地址、端口和来源边界校验的监听合同。

    异常:
        DeploymentControlError: 当前宿主不能精确绑定登记地址和端口时抛出。
    """

    try:
        for address, port in exposure.bindings:
            assert_tcp_endpoint_bindable(address, port)
    except LocalEndpointBindError as exc:
        raise control_error(
            "PUBLIC_ENDPOINT_UNAVAILABLE",
            "production edge exposure",
            "正式 gateway 目标端点不能被精确绑定",
            "不停止 backend；释放登记端点占用后重试",
        ) from exc


def _install_plan_history_for_plan_build(
    *,
    layout: DeploymentLayout,
    history: _InstallPlanHistorySnapshot,
    mode: str,
    source: Mapping[str, str],
    recipe_digest: str,
    stable_inputs: Mapping[str, str],
) -> _InstallPlanHistorySnapshot:
    """在严格历史闭包中识别唯一可续跑计划，并从其 seed 历史排除自身。

    候选首次登记后，索引会新增当前 plan。若下一次构造把该条目再次纳入 seed，崩溃续跑便会
    生成另一个 plan，绕过原 journal。这里只接受一种复用情形：当前源码、Profile、活动运行态
    与登记计划一致，且该计划冻结的历史摘要精确等于“当前历史排除自身”后的摘要。历史中新增
    任何其他计划都会破坏等式，因此 A→B→A 仍获得新重资产身份。

    参数:
        layout（DeploymentLayout）表示计划和索引所属的唯一控制目录。
        history（_InstallPlanHistorySnapshot）表示本次稳定读取的完整登记历史。
        mode（str）表示当前计划模式；只有 candidate 可恢复既有事务。
        source（Mapping[str, str]）表示当前提交与源码树摘要。
        recipe_digest（str）表示当前镜像构建配方摘要。
        stable_inputs（Mapping[str, str]）表示不依赖候选 seed 的 Profile、发布输入和活动态摘要。

    返回:
        _InstallPlanHistorySnapshot: 首次计划使用完整历史；唯一合法续跑使用排除自身后的原历史。

    异常:
        DeploymentControlError: 多个登记计划同时声称可从同一冻结历史续跑时抛出。
    """

    if mode != "candidate" or not history.entries:
        return history
    resumable: list[tuple[_InstallPlanHistoryEntry, tuple[_InstallPlanHistoryEntry, ...]]] = []
    for entry in history.entries:
        status = DeploymentRunStatus(entry.status)
        if not (status.allows_candidate_revalidation or status.allows_promotion):
            continue
        if entry.run_schema != RUN_SCHEMA:
            continue
        plan, registered_layout = load_registered_plan(layout.plan_file(entry.plan_id))
        plan_source = plan.get("source")
        plan_build = plan.get("build")
        plan_inputs = plan.get("inputs")
        if (
            registered_layout.root != layout.root
            or plan.get("schema") not in SUPPORTED_PLAN_SCHEMAS
            or plan.get("mode") != "candidate"
            or plan_source != dict(source)
            or not isinstance(plan_build, Mapping)
            or plan_build.get("recipe_digest") != recipe_digest
            or not isinstance(plan_inputs, Mapping)
            or any(plan_inputs.get(key) != value for key, value in stable_inputs.items())
        ):
            continue
        without_self = tuple(item for item in history.entries if item.plan_id != entry.plan_id)
        original_history_digest = plan_history_digest(without_self)
        if plan_inputs.get("install_plan_history_digest") != original_history_digest:
            continue
        resumable.append((entry, without_self))
    if len(resumable) > 1:
        raise control_error(
            "CANDIDATE_RESUME_IDENTITY_AMBIGUOUS",
            "install plan history",
            "多个登记计划同时匹配当前输入和冻结历史",
            "保持当前服务状态并核对精确 plan/run 与部署索引",
        )
    if not resumable:
        return history
    _entry, entries = resumable[0]
    return _InstallPlanHistorySnapshot(
        layout_root=history.layout_root,
        entries=entries,
        digest=plan_history_digest(entries),
    )


def edge_unit_names(policy: EdgeRuntimePolicyDocument) -> tuple[str, ...]:
    """从类型化运行策略投影完整边缘 unit 闭集。

    参数:
        policy（EdgeRuntimePolicyDocument）表示已校验的边缘生命周期策略。

    返回:
        tuple[str, ...]: 按生命周期依赖顺序排列的 unit 名称。
    """

    return policy.policy.systemd.unit_names
