"""读取 deploy env、Compose JSON、实例根和发布参数，复用唯一 Settings 与上游注册表执行只读、
失败关闭的 Linux 单实例启动准入预检。

本入口解析部署 ``.env``，消费 ``runtime.compose_contract`` 已校验的真实 backend 环境，再复用应用唯一
``Settings``、模型 provider 注册表和安全 URL/CIDR 校验。Python 部署控制面负责
Docker/命令可用性、Compose JSON 渲染与宿主文件权限；配置语义只由对应中央合同解析。
发布源码根和稳定实例根均由运维入口显式传入；``.env`` 的目录只解析相对 Secret 文件，不能反向决定
镜像 build context 或 Settings 的 application root。外置 ``.env`` 应使用绝对 Secret 路径，使 Compose
``file:`` 与宿主预检绑定同一文件。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Mapping, Sequence
from functools import partial
from ipaddress import IPv4Network, ip_network
from pathlib import Path
from types import MappingProxyType

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_SECRET_BINDINGS,
    DeploymentSecretBinding,
    DeploymentSecretContentKind,
    deployment_input_specs_by_derived_value_kind,
    deployment_input_specs_by_role,
)
from agent_contracts.deployment.instance import DEPLOYMENT_INSTANCE_BINDING_SCHEMA, DeploymentInstanceIdentity
from agent_contracts.deployment.runtime_layout import compose_application_root_path
from agent_contracts.foundation.exceptions import BoundaryFailureCapture
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.runtime.credentials import SensitiveCredential
from agent_contracts.runtime_topology import (
    RuntimeTopologyProjection,
    load_frozen_runtime_topology,
    parse_runtime_topology_document,
    runtime_topology_for_candidate,
)
from app.composition.paths import validate_runtime_application_path_boundaries
from app.infrastructure.model_registration import (
    MODEL_PROVIDER_USE_CASES,
    ModelProviderUseCase,
    compile_model_bindings,
    credential_file_setting_binding,
    model_provider_setting_bindings,
    registered_model_bindings,
)
from app.infrastructure.postgres.credentials import parse_postgres_profile
from app.infrastructure.storage.errors import StorageBackupConfigurationError
from app.infrastructure.storage.keys import decode_backup_key_material
from app.settings.config import (
    RuntimeConfigurationError,
    Settings,
    load_runtime_settings,
)
from model_gateway.providers.registry import (
    ModelProviderConfigurationError,
)
from scripts.operations.edge_security.runtime import EdgeSecurityError, read_stable_bounded_file
from scripts.operations.runtime.compose_contract import (
    EDGE_RUNTIME_POLICY,
    ComposeBuildMetadata,
    ComposeDeploymentContractError,
    ComposeGatewayExposureMode,
    resolve_compose_host_files,
    settings_deployment_source_names,
    validated_compose_runtime_environment,
)
from scripts.operations.runtime.deployment_environment_contract import (
    DeploymentEnvironmentContractError,
    parse_deployment_environment,
)
from scripts.operations.runtime.deployment_environment_contract import (
    validate_deployment_environment as validate_deployment_environment_contract,
)

_FROZEN_RUNTIME_TOPOLOGY = load_frozen_runtime_topology()


def _bound_instance_inputs(
    binding_file: Path,
    binding_digest: str,
) -> tuple[RuntimeTopologyProjection, str]:
    """按必填的冻结绑定及计划摘要读取拓扑和实例身份。"""
    from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1

    try:
        raw = read_trusted_root_regular_v1(binding_file, mode=0o600, maximum_bytes=262144)
        if hashlib.sha256(raw).hexdigest() != binding_digest:
            raise ValueError("instance binding digest changed")
        binding = loads_strict_json(raw.decode("utf-8"))
        if not isinstance(binding, dict) or binding.get("schema") != DEPLOYMENT_INSTANCE_BINDING_SCHEMA:
            raise ValueError("instance binding schema invalid")
        topology = parse_runtime_topology_document(json.dumps(binding["runtime_topology"])).projection
        identity = DeploymentInstanceIdentity(Path(binding["deployment_root"]))
        if str(topology.network_subnet) != binding.get("network_cidr") or identity.instance_id != binding.get(
            "instance_id"
        ):
            raise ValueError("instance identity or topology changed")
        return topology, identity.instance_id
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise DeploymentPreflightError("实例拓扑未匹配冻结绑定及计划摘要") from error


def _secret_bindings_by_content_kind(
    content_kind: DeploymentSecretContentKind,
) -> tuple[DeploymentSecretBinding, ...]:
    """按中央内容语义选择 Secret 绑定，不按字段名或文件名推断。

    参数:
        content_kind（DeploymentSecretContentKind）表示需要选择的凭据内容职责。

    返回:
        tuple[DeploymentSecretBinding, ...]: 保持中央登记顺序的同职责绑定。
    """

    return tuple(binding for binding in DEPLOYMENT_SECRET_BINDINGS if binding.content_kind == content_kind)


def _derive_model_provider_settings_fields() -> Mapping[ModelProviderUseCase, Mapping[str, str]]:
    """从组合根投影元数据派生已登记模型用途的错误字段映射。

    返回:
        Mapping[ModelProviderUseCase, Mapping[str, str]]: 模型用途到中立 DTO 字段及其 Settings 来源的映射。

    治理:
        Settings→DTO 关系由 :func:`model_provider_setting_bindings` 校验并返回；部署预检不复制字段清单。
    """

    route_fields: dict[ModelProviderUseCase, Mapping[str, str]] = {}
    for use_case, spec in MODEL_PROVIDER_USE_CASES.items():
        bindings = model_provider_setting_bindings(spec.projection_namespace)
        field_map = {binding.provider_field: binding.settings_field for binding in bindings}
        route_fields[use_case] = MappingProxyType(field_map)
    return MappingProxyType(route_fields)


class DeploymentPreflightError(ValueError):
    """表示部署环境文件或运行配置语义未通过失败关闭校验。"""


def _model_provider_preflight_failure(
    error: BaseException,
    *,
    use_case: ModelProviderUseCase,
    fallback_message: str,
) -> DeploymentPreflightError:
    """把 provider 预检越界失败归一为固定部署错误。

    参数:
        error（BaseException）表示 provider 配置边界抛出的未信任异常。
        use_case（ModelProviderUseCase）表示用于结构化诊断的强类型模型用途。
        fallback_message（str）表示未知异常类型对应的固定脱敏消息。

    返回:
        DeploymentPreflightError: 不携带原始异常文本或环境敏感值的部署失败对象。
    """

    if type(error) is RuntimeConfigurationError:
        return DeploymentPreflightError(_format_runtime_configuration_error(error))
    if type(error) is ModelProviderConfigurationError:
        return DeploymentPreflightError(
            _format_model_provider_configuration_error(
                error,
                use_case=use_case,
            )
        )
    return DeploymentPreflightError(fallback_message)


def validate_deployment_environment(
    env_file: Path,
    compose_config_file: Path,
    *,
    application_root: Path,
    instance_root: Path,
    build_metadata: ComposeBuildMetadata,
    storage_generation_ref: str | None = None,
    runtime_topology: RuntimeTopologyProjection = _FROZEN_RUNTIME_TOPOLOGY,
    backend_healthcheck_interval_seconds: int | None = None,
    gateway_exposure_mode: ComposeGatewayExposureMode = ComposeGatewayExposureMode.PRODUCTION,
    knowledge_query_binding_file: Path | None = None,
    knowledge_query_binding_digest: str | None = None,
) -> Settings:
    """解析部署环境和真实 Compose 渲染结果并复用正式运行配置校验。

    参数:
        env_file（Path）表示目标机 ``deploy/.env`` 或测试等价文件。
        compose_config_file（Path）表示 ``docker compose config --format json`` 的有界输出文件。
        application_root（Path）表示当前 Compose 构建和 Settings 相对路径解析使用的发布源码根。
        instance_root（Path）表示当前部署显式冻结的稳定实例根；运行卷只能绑定该目录。
        build_metadata（ComposeBuildMetadata）表示渲染 Compose JSON 使用的同一构建元数据快照。
        storage_generation_ref（str | None）表示部署控制面在渲染前冻结的应用数据库逻辑代次。
        runtime_topology（RuntimeTopologyProjection）表示 Compose 校验应实现的正式或候选拓扑。
        backend_healthcheck_interval_seconds（int | None）表示候选策略登记的快速探针间隔；
            为空时使用 backend 稳定运行规格。
        gateway_exposure_mode（ComposeGatewayExposureMode）表示正式固定发布或候选 loopback 临时发布的
            显式 Compose 校验职责。
        knowledge_query_binding_file（Path | None）表示本 release 已冻结的查询绑定材料；预检只核对其
            结构与 Compose 投影，不重新读取知识库安装记录。
        knowledge_query_binding_digest（str | None）表示原计划登记的绑定摘要；提供绑定文件时必须匹配。

    返回:
        Settings: 后端真实环境通过全部语义校验后的不可变配置。

    异常:
        DeploymentPreflightError: env 语法、直接 Secret、Compose 拓扑、宿主文件引用、入口用户、Settings、
            URL/CIDR、provider 登记或凭证需求不合法时抛出。

    副作用:
        只读取 env、Compose JSON 与中央登记的宿主 Secret 文件；不创建目录、不修改权限、不访问网络，也不输出
        文件内容。
    """

    if not application_root.is_absolute():
        raise DeploymentPreflightError("发布应用根必须是绝对路径")
    normalized_application_root = application_root.absolute()
    knowledge_binding = None
    if knowledge_query_binding_file is not None:
        import hashlib

        from agent_contracts.deployment.knowledge_query import validate_knowledge_query_binding
        from agent_contracts.foundation.strict_json import loads_strict_json
        from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1

        try:
            raw = read_trusted_root_regular_v1(knowledge_query_binding_file, mode=0o600, maximum_bytes=262144)
            if hashlib.sha256(raw).hexdigest() != knowledge_query_binding_digest:
                raise ValueError("knowledge binding digest changed")
            knowledge_binding = validate_knowledge_query_binding(loads_strict_json(raw.decode("utf-8")))
        except (OSError, ValueError, TypeError) as error:
            raise DeploymentPreflightError("知识查询冻结绑定未匹配计划摘要") from error
    values = parse_deployment_env(env_file)
    _validate_deployment_environment_contract(values)
    input_roles = deployment_input_specs_by_role()
    derived_inputs = deployment_input_specs_by_derived_value_kind()
    _require_value(values, EDGE_RUNTIME_POLICY.acl.source_cidr_environment)
    _require_value(values, input_roles["instance_root"].name)
    _require_value(values, derived_inputs["application_state"].name)
    try:
        host_files = resolve_compose_host_files(env_file, values)
    except ComposeDeploymentContractError as exc:
        raise DeploymentPreflightError(str(exc)) from exc
    postgres_profiles = {}
    for profile_binding in _secret_bindings_by_content_kind("postgres_profile"):
        material = _read_bounded_bytes(
            host_files[profile_binding.host_environment_name],
            profile_binding.host_environment_name,
            allow_empty=False,
            maximum_bytes=profile_binding.max_bytes,
        )
        try:
            profile = parse_postgres_profile(material)
        except ValueError:
            raise DeploymentPreflightError("PostgreSQL 私密配置结构或实例绑定非法") from None
        expected_domain = profile_binding.postgres_profile_role
        if profile.domain != expected_domain or profile.purpose != "runtime":
            raise DeploymentPreflightError("PostgreSQL 运行 Secret 的域或用途角色错配")
        postgres_profiles[profile.domain] = profile
    if set(postgres_profiles) != {"app_core", "wb_identity", "wb_upload", "wb_ocr"}:
        raise DeploymentPreflightError("生产 PostgreSQL 运行职责 Secret 闭集不完整")
    identities = {
        (item.instance_id, item.database_id, item.storage_generation, item.host, item.hostaddr, item.port, item.dbname)
        for item in postgres_profiles.values()
    }
    if len(identities) != 1 or len({item.user for item in postgres_profiles.values()}) != len(postgres_profiles):
        raise DeploymentPreflightError("PostgreSQL Secret 未绑定同一实例或复用了职责角色")
    expected_generation = _require_value(values, derived_inputs["storage_generation"].name)
    if any(item.storage_generation != expected_generation for item in postgres_profiles.values()):
        raise DeploymentPreflightError("PostgreSQL Secret 与已冻结代次不一致")

    backup_bindings = _secret_bindings_by_content_kind("backup_key")
    if len(backup_bindings) != 1:
        raise DeploymentPreflightError("存储备份密钥必须由唯一 DeploymentSecretBinding 声明")
    backup_binding = backup_bindings[0]
    backup_key_material = _read_bounded_bytes(
        host_files[backup_binding.host_environment_name],
        backup_binding.host_environment_name,
        allow_empty=False,
        maximum_bytes=backup_binding.max_bytes,
    )
    try:
        decode_backup_key_material(backup_key_material)
    except StorageBackupConfigurationError as exc:
        raise DeploymentPreflightError(f"{backup_binding.host_environment_name} 内容结构非法") from exc
    provider_credentials = {
        binding.settings_field_name: _read_optional_credential(
            host_files[binding.host_environment_name],
            binding.host_environment_name,
            maximum_bytes=binding.max_bytes,
        )
        for binding in _secret_bindings_by_content_kind("provider_credential")
    }
    model_credentials: dict[
        ModelProviderUseCase,
        SensitiveCredential | None,
    ] = {}
    consumed_provider_fields: set[str] = set()
    for use_case, spec in MODEL_PROVIDER_USE_CASES.items():
        credential_binding = credential_file_setting_binding(spec.projection_namespace)
        settings_field = credential_binding.settings_field
        if settings_field not in provider_credentials:
            raise DeploymentPreflightError(f"{spec.label} 凭证未与 DeploymentSecretBinding 闭合")
        model_credentials[use_case] = provider_credentials[settings_field]
        consumed_provider_fields.add(settings_field)
    if consumed_provider_fields != set(provider_credentials):
        raise DeploymentPreflightError("provider 凭证绑定存在未消费或重复语义")
    try:
        runtime_environment = validated_compose_runtime_environment(
            compose_config_file=compose_config_file,
            env_file=env_file,
            deployment_values=values,
            host_files=host_files,
            build_metadata=build_metadata,
            instance_root=instance_root,
            storage_generation_ref=storage_generation_ref,
            runtime_topology=runtime_topology,
            backend_healthcheck_interval_seconds=backend_healthcheck_interval_seconds,
            gateway_exposure_mode=gateway_exposure_mode,
            knowledge_query_binding=knowledge_binding,
            application_root=application_root,
        )
    except ComposeDeploymentContractError as exc:
        raise DeploymentPreflightError(str(exc)) from exc
    try:
        settings = load_runtime_settings(
            runtime_environment,
            application_root=normalized_application_root,
        )
        validate_runtime_application_path_boundaries(
            settings,
            application_root=compose_application_root_path(),
        )
    except RuntimeConfigurationError as exc:
        raise DeploymentPreflightError(_format_runtime_configuration_error(exc)) from exc
    except (RuntimeError, TypeError, ValueError) as exc:
        raise DeploymentPreflightError("运行配置校验未返回结构化错误。") from exc
    for use_case, spec in MODEL_PROVIDER_USE_CASES.items():
        model_preflight_failure = BoundaryFailureCapture(
            partial(
                _model_provider_preflight_failure,
                use_case=use_case,
                fallback_message=f"{spec.label} 配置校验未返回结构化错误。",
            )
        )
        with model_preflight_failure:
            # 挂载关系在 Compose 预检中已核对。额外模型在容器启动时读取各自的凭据文件。
            models = registered_model_bindings(settings, credential=model_credentials[use_case], container_paths=True)
            compile_model_bindings(models, read_credentials=False)
        model_preflight_failure.raise_control_flow()
        model_preflight_error = model_preflight_failure.failure
        if model_preflight_error is not None:
            raise model_preflight_error
    return settings


def _validate_deployment_environment_contract(values: Mapping[str, str]) -> None:
    """复用中立部署环境合同并归一为完整预检异常。

    参数:
        values（Mapping[str, str]）表示严格语法解析后的部署环境键值。

    异常:
        DeploymentPreflightError: 中立合同发现直接 Secret、Compose 管理键、runtime-only 键、拼写错误、
            未登记键或不安全包仓库 URL 时抛出。

    边界:
        允许键集合与包仓库输入规则只由 ``deployment_environment_contract`` 维护；本编排层不复制键名、
        URL 规则或前缀规则。
    """

    try:
        validate_deployment_environment_contract(values)
    except DeploymentEnvironmentContractError as exc:
        raise DeploymentPreflightError(str(exc)) from exc


def parse_deployment_env(env_file: Path) -> dict[str, str]:
    """复用中立部署环境解析器并归一为完整预检异常。

    参数:
        env_file（Path）表示目标 ``deploy/.env`` 或测试等价文件。

    返回:
        dict[str, str]: 无重复且不执行变量展开的部署环境键值。

    异常:
        DeploymentPreflightError: 中立解析器发现文件、编码、大小、行语法、键名或重复键错误时抛出。

    边界:
        语法只由 ``deployment_environment_contract`` 维护；解析失败统一映射为本 CLI 的公开异常类型。
    """

    try:
        return parse_deployment_environment(env_file)
    except DeploymentEnvironmentContractError as exc:
        raise DeploymentPreflightError(str(exc)) from exc


def build_parser() -> argparse.ArgumentParser:
    """构造真实 Compose JSON 完整预检参数解析器。

    返回:
        argparse.ArgumentParser: 包含 env、Compose JSON 与同次构建元数据的必填参数。
    """

    derived_inputs = deployment_input_specs_by_derived_value_kind()
    parser = argparse.ArgumentParser(description="校验 Linux 单机预发 Compose 运行配置")
    parser.add_argument("--env-file", type=Path, required=True, help="目标机 deploy/.env 路径")
    parser.add_argument(
        "--application-root",
        type=Path,
        required=True,
        help="Compose build context 与 Settings 相对路径使用的发布源码根",
    )
    parser.add_argument(
        "--compose-config-json",
        type=Path,
        required=True,
        help="docker compose config --format json 的临时输出路径",
    )
    parser.add_argument(
        "--instance-root",
        type=Path,
        required=True,
        help="跨 release 稳定实例根绝对路径",
    )
    parser.add_argument(
        "--compose-build-commit",
        required=True,
        help=f"渲染 Compose JSON 时实际注入的 {derived_inputs['build_commit'].name} 快照",
    )
    parser.add_argument(
        "--compose-build-time",
        required=True,
        help=f"渲染 Compose JSON 时实际注入的 {derived_inputs['build_time'].name} 快照",
    )
    parser.add_argument(
        "--compose-build-recipe-digest",
        required=True,
        help="渲染 Compose JSON 时实际注入的构建配方摘要",
    )
    parser.add_argument(
        "--compose-image-tag",
        required=True,
        help="渲染 Compose JSON 时实际注入的唯一镜像 tag",
    )
    parser.add_argument(
        "--storage-generation-ref",
        required=True,
        help="Compose 渲染前冻结的应用数据库逻辑代次",
    )
    parser.add_argument(
        "--candidate-subnet",
        default="",
        help="仅隔离 candidate 使用的已冻结 IPv4 子网；正式部署必须为空",
    )
    parser.add_argument("--knowledge-query-binding", type=Path, help="本 release 冻结的查询绑定")
    parser.add_argument("--knowledge-query-binding-sha256", help="原计划的查询绑定摘要")
    parser.add_argument("--instance-binding", type=Path, required=True, help="本 release 冻结的实例绑定")
    parser.add_argument("--instance-binding-sha256", required=True, help="原计划的实例绑定摘要")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """执行脱敏完整配置预检。

    参数:
        argv（Sequence[str] | None）表示测试可注入参数；为空时读取进程参数。

    返回:
        int: 全部语义校验通过返回 ``0``；配置失败返回 ``2``。

    输出:
        只输出通过摘要或脱敏失败原因，不输出路径、Secret 内容、endpoint、模型名或 CIDR 值。宿主
        Secret 权限合同由更窄的 ``deployment_environment_contract`` CLI 输出。
    """

    args = build_parser().parse_args(argv)
    try:
        selected_topology, instance_id = _bound_instance_inputs(args.instance_binding, args.instance_binding_sha256)
        backend_healthcheck_interval_seconds: int | None = None
        gateway_exposure_mode = ComposeGatewayExposureMode.PRODUCTION
        if args.candidate_subnet:
            try:
                parsed_subnet = ip_network(args.candidate_subnet, strict=True)
                if not isinstance(parsed_subnet, IPv4Network):
                    raise ValueError("candidate 子网必须使用 IPv4")
                selected_topology = runtime_topology_for_candidate(parsed_subnet)
            except ValueError as exc:
                raise DeploymentPreflightError("candidate 子网必须是登记地址池内的规范 IPv4 网络") from exc
            backend_healthcheck_interval_seconds = (
                _FROZEN_RUNTIME_TOPOLOGY.candidate_network.healthcheck_interval_seconds
            )
            gateway_exposure_mode = ComposeGatewayExposureMode.CANDIDATE_LOOPBACK_EPHEMERAL
        validate_deployment_environment(
            args.env_file,
            args.compose_config_json,
            application_root=args.application_root,
            instance_root=args.instance_root,
            build_metadata=ComposeBuildMetadata(
                build_commit=args.compose_build_commit,
                build_time=args.compose_build_time,
                build_recipe_digest=args.compose_build_recipe_digest,
                image_tag=args.compose_image_tag,
                instance_id=instance_id,
            ),
            storage_generation_ref=args.storage_generation_ref,
            runtime_topology=selected_topology,
            backend_healthcheck_interval_seconds=backend_healthcheck_interval_seconds,
            gateway_exposure_mode=gateway_exposure_mode,
            knowledge_query_binding_file=args.knowledge_query_binding,
            knowledge_query_binding_digest=args.knowledge_query_binding_sha256,
        )
    except (DeploymentPreflightError, ComposeDeploymentContractError) as exc:
        print(f"运行配置预检失败: {exc}", file=sys.stderr)
        return 2
    print("运行配置预检通过")
    return 0


def _require_value(values: Mapping[str, str], key: str) -> str:
    """读取必填非空部署值。

    参数:
        values（Mapping[str, str]）表示已严格解析的 env 映射。
        key（str）表示待读取的非敏感配置键名。

    返回:
        str: 非空配置值。

    异常:
        DeploymentPreflightError: 键缺失或值为空时抛出。
    """

    value = values.get(key, "")
    if not value:
        raise DeploymentPreflightError(f"配置项 {key} 不能为空")
    return value


def _read_optional_credential(
    path: Path,
    key: str,
    *,
    maximum_bytes: int,
) -> SensitiveCredential | None:
    """读取可为空的 provider 凭证占位文件并构造中立敏感值。

    参数:
        path（Path）表示已由部署控制面完成权限与无链接检查的宿主文件。
        key（str）表示对应宿主路径键名。
        maximum_bytes（int）表示对应中央 Secret 绑定声明的读取上限。

    返回:
        SensitiveCredential | None: 空文件返回 ``None``；非空文件返回有界敏感值。

    异常:
        DeploymentPreflightError: 文件不可读、超出大小上限、不是 UTF-8，或非空内容不满足
            ``SensitiveCredential`` 的凭证结构合同时抛出。
    """

    raw = _read_bounded_text(
        path,
        key,
        allow_empty=True,
        maximum_bytes=maximum_bytes,
    )
    try:
        return SensitiveCredential(raw) if raw else None
    except ValueError as exc:
        raise DeploymentPreflightError(f"{key} 内容结构非法") from exc


def _read_bounded_text(
    path: Path,
    key: str,
    *,
    allow_empty: bool,
    maximum_bytes: int,
) -> str:
    """读取一个有界 UTF-8 Secret 文本且不回显内容。

    参数:
        path（Path）表示宿主 Secret 文件。
        key（str）表示路径配置键名。
        allow_empty（bool）表示是否允许空占位文件。
        maximum_bytes（int）表示对应中央 Secret 绑定声明的读取上限。

    返回:
        str: 只移除末尾 CR/LF 的文本。

    异常:
        DeploymentPreflightError: 文件不可读、超出大小上限、不是 UTF-8，或在
            ``allow_empty`` 为 ``False`` 时去除末尾换行后为空时抛出。
    """

    raw = _read_bounded_bytes(
        path,
        key,
        allow_empty=allow_empty,
        maximum_bytes=maximum_bytes,
    )
    try:
        value = raw.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError as exc:
        raise DeploymentPreflightError(f"{key} 文件必须使用 UTF-8 编码") from exc
    if not value and not allow_empty:
        raise DeploymentPreflightError(f"{key} 文件内容不能为空")
    return value


def _read_bounded_bytes(
    path: Path,
    key: str,
    *,
    allow_empty: bool,
    maximum_bytes: int,
) -> bytes:
    """通过单链接稳定文件入口，按中央绑定上限读取宿主 Secret 文件。

    参数:
        path（Path）表示宿主 Secret 文件。
        key（str）表示路径配置键名。
        allow_empty（bool）表示是否允许空文件。
        maximum_bytes（int）表示对应中央 Secret 绑定声明的读取上限。

    返回:
        bytes: 原始有界内容。

    异常:
        DeploymentPreflightError: 文件身份、读取、大小或非空约束不成立时抛出。
    """

    try:
        raw = read_stable_bounded_file(
            path,
            maximum_bytes=maximum_bytes,
            label=key,
        )
    except EdgeSecurityError as exc:
        raise DeploymentPreflightError(str(exc)) from exc
    if not raw and not allow_empty:
        raise DeploymentPreflightError(f"{key} 文件内容不能为空")
    return raw


def _format_runtime_configuration_error(error: RuntimeConfigurationError) -> str:
    """把结构化 Settings 问题定位到部署操作员实际控制的来源键。

    参数:
        error（RuntimeConfigurationError）表示不含输入值的字段级或模型级问题集合。

    返回:
        str: 字段问题使用配置命名真源和 Compose 来源投影定位；模型级问题保持组合关系定位。
    """

    formatted: list[str] = []
    for issue in error.issues:
        location = "运行配置组合关系" if issue.field_ref is None else _settings_deployment_source_name(issue.field_ref)
        formatted.append(f"{location}: {issue.message}")
    return "运行配置校验失败: " + "; ".join(formatted)


def _format_model_provider_configuration_error(
    error: ModelProviderConfigurationError,
    *,
    use_case: ModelProviderUseCase,
) -> str:
    """按结构化字段直接生成指定模型配置的部署预检消息。

    参数:
        error（ModelProviderConfigurationError）表示注册边界归一后的中立字段、原因码和固定消息。
        use_case（ModelProviderUseCase）表示已由调用阶段确定的强类型模型用途。

    返回:
        str: 模型字段定位到对应的实际部署来源，未知字段返回固定的结构错误。

    安全不变量:
        本函数不读取 ``str(error)``、异常链或配置值，也不执行 token、正则或命名前缀猜测。
    """

    field_map = _derive_model_provider_settings_fields().get(use_case)
    if field_map is None or error.field_ref not in field_map:
        return "模型 provider 配置错误结构非法。"
    settings_field = field_map[error.field_ref]
    location = _settings_deployment_source_name(settings_field)
    return f"{location}: {error.safe_message}（{error.reason_code.value}）"


def _settings_deployment_source_name(settings_field: str) -> str:
    """读取一个 Settings 字段在当前 Compose 部署中的实际操作来源键。

    参数:
        settings_field（str）表示结构化 Settings 或 provider 错误携带的字段引用。

    返回:
        str: 普通字段的规范环境键、alias 的部署输入键，或 Secret 的宿主 ``*_HOST_FILE`` 路径键。

    异常:
        RuntimeError: 上游错误引用未进入 Settings→部署来源的完整派生映射时抛出。

    安全不变量:
        本函数不解析异常文本和字段命名，只读取 Compose 合同导出的不可变字段级投影。
    """

    source_name = settings_deployment_source_names().get(settings_field)
    if source_name is None:
        raise RuntimeError(f"部署预检错误引用未知 Settings 字段: {settings_field}")
    return source_name


if __name__ == "__main__":
    raise SystemExit(main())
