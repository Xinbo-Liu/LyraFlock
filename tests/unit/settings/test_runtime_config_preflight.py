"""当前单实例 Compose、登记 Secret 与 Settings 统一预检测试。"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Never, TypeGuard

import pytest

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_SECRET_BINDINGS,
    DEPLOYMENT_TLS_BINDINGS,
    DeploymentDerivedValueKind,
    deployment_input_specs_by_derived_value_kind,
    deployment_input_specs_by_role,
    runtime_config_environment_name,
)
from agent_contracts.deployment.container import (
    DEPLOYMENT_CONTAINER_FILESYSTEM,
    deployment_image_specs_by_role,
)
from agent_contracts.deployment.instance import DEPLOYMENT_INSTANCE_LABEL
from agent_contracts.deployment.release import (
    DEPLOYMENT_IDENTITY_POLICY,
    DEPLOYMENT_PROJECT_NAME_POLICY,
)
from agent_contracts.deployment.runtime_layout import (
    LOCAL_CONTROL_PATH,
    LOCAL_STATE_PATH,
    OPERATION_LOCK_FILE_NAME,
    OPERATION_LOCK_RUNTIME_TARGET,
    RUNTIME_DIRECTORY_SPECS,
    ComposeRuntimeSourceKind,
    RuntimeDirectoryRole,
    compose_runtime_directory_specs,
)
from agent_contracts.runtime_topology import load_frozen_runtime_topology
from app.settings.config import (
    ConfigComposeManagedValueKind,
    ConfigDeploymentTarget,
    runtime_compose_managed_environment_value_kinds,
    runtime_deployment_environment_names,
)
from scripts.operations.runtime.compose_contract import (
    _MANAGED_BACKEND_DEPLOYMENT_VALUES,
    EDGE_RUNTIME_POLICY,
    ComposeBuildMetadata,
    ComposeDeploymentContractError,
    ComposeGatewayExposureMode,
    _compose_managed_setting_values,
    deployment_environment_names,
    direct_secret_environment_names,
    host_secret_file_requirements,
    resolve_compose_host_files,
    validated_compose_runtime_environment,
)
from scripts.operations.runtime.config_preflight import (
    DeploymentPreflightError,
    validate_deployment_environment,
)
from scripts.operations.runtime.deployment_environment_contract import (
    DeploymentEnvironmentContractError,
    parse_deployment_environment,
)
from scripts.operations.runtime.deployment_environment_contract import (
    validate_deployment_environment as validate_env_contract,
)
from tests.json_test_support import is_json_object as _is_object
from tests.json_test_support import json_object as _object
from tests.json_test_support import json_object_list as _object_list

_FROZEN_RUNTIME_TOPOLOGY = load_frozen_runtime_topology()

_ROOT = Path(__file__).resolve().parents[3]
_TEST_BUILD_COMMIT = "a" * 40
_TEST_BUILD_RECIPE_DIGEST = "b" * 64
_BUILD = ComposeBuildMetadata(
    build_commit=_TEST_BUILD_COMMIT,
    build_time="2026-01-01T00:00:00Z",
    build_recipe_digest=_TEST_BUILD_RECIPE_DIGEST,
    image_tag=DEPLOYMENT_IDENTITY_POLICY.image_tag(
        _TEST_BUILD_COMMIT,
        _TEST_BUILD_RECIPE_DIGEST,
    ),
)
_BACKEND_SERVICE_NAME = _FROZEN_RUNTIME_TOPOLOGY.backend.compose_service_name
_GATEWAY_SERVICE_NAME = _FROZEN_RUNTIME_TOPOLOGY.gateway.compose_service_name
_BACKEND_PORT = _FROZEN_RUNTIME_TOPOLOGY.backend.internal_http_port
_GATEWAY_PORT = _FROZEN_RUNTIME_TOPOLOGY.gateway.internal_http_port
_NETWORK_NAME = _FROZEN_RUNTIME_TOPOLOGY.compose_network_name
_BACKEND_IPV4_ADDRESS = str(_FROZEN_RUNTIME_TOPOLOGY.backend_ipv4_address)
_GATEWAY_IPV4_ADDRESS = str(_FROZEN_RUNTIME_TOPOLOGY.gateway_ipv4_address)
_NETWORK_SUBNET = str(_FROZEN_RUNTIME_TOPOLOGY.network_subnet)
_INPUTS_BY_ROLE = deployment_input_specs_by_role()
_INPUTS_BY_DERIVED_VALUE_KIND = deployment_input_specs_by_derived_value_kind()
_INSTANCE_ROOT_ENVIRONMENT = _INPUTS_BY_ROLE["instance_root"].name
_PUBLIC_BINDINGS_ENVIRONMENT = _INPUTS_BY_ROLE["public_bindings"].name
_CLIENT_SOURCE_ENVIRONMENT = _INPUTS_BY_ROLE["edge_source_cidrs"].name
_APPLICATION_STATE_ENVIRONMENT = _INPUTS_BY_DERIVED_VALUE_KIND["application_state"].name
_STORAGE_GENERATION_ENVIRONMENT = _INPUTS_BY_DERIVED_VALUE_KIND["storage_generation"].name
_COMPOSE_PROJECT_ENVIRONMENT = _INPUTS_BY_DERIVED_VALUE_KIND["compose_project"].name
_ACCOUNT_POSTGRES_BINDING = next(
    item for item in DEPLOYMENT_SECRET_BINDINGS if item.settings_field_name == "wb_identity_postgres_secret_file"
)
_ACCOUNT_DATABASE_RUNTIME_ENVIRONMENT = _ACCOUNT_POSTGRES_BINDING.runtime_environment_name
_MANAGED_ENVIRONMENT_BY_KIND = {kind: name for name, kind in runtime_compose_managed_environment_value_kinds().items()}
_BACKEND_PORT_RUNTIME_ENVIRONMENT = _MANAGED_ENVIRONMENT_BY_KIND[ConfigComposeManagedValueKind.BACKEND_PORT]
_BUILD_COMMIT_RUNTIME_ENVIRONMENT = _MANAGED_ENVIRONMENT_BY_KIND[ConfigComposeManagedValueKind.BUILD_COMMIT]
_BUILD_TIME_RUNTIME_ENVIRONMENT = _MANAGED_ENVIRONMENT_BY_KIND[ConfigComposeManagedValueKind.BUILD_TIME]
_BUILD_COMMIT_ENVIRONMENT = _INPUTS_BY_DERIVED_VALUE_KIND["build_commit"].name
_BUILD_TIME_ENVIRONMENT = _INPUTS_BY_DERIVED_VALUE_KIND["build_time"].name
_REPRESENTATIVE_SECRET_BINDING = next(iter(DEPLOYMENT_SECRET_BINDINGS))
_REPRESENTATIVE_DIRECT_SECRET_ENVIRONMENT = "LYRAFLOCK_AI_MODEL_GATEWAY_CREDENTIAL"
_STORAGE_DIRECTORY_SPEC = next(
    spec for spec in compose_runtime_directory_specs() if spec.role is RuntimeDirectoryRole.DEPLOYMENT_STORAGE
)
_REPRESENTATIVE_WRITABLE_DIRECTORY_SPEC = next(iter(compose_runtime_directory_specs()))
_, _STORAGE_COMPOSE_TARGET = _STORAGE_DIRECTORY_SPEC.require_compose_binding()
_, _REPRESENTATIVE_WRITABLE_COMPOSE_TARGET = _REPRESENTATIVE_WRITABLE_DIRECTORY_SPEC.require_compose_binding()


def _is_object_map(value: object) -> TypeGuard[dict[str, dict[str, object]]]:
    """判断测试 JSON 节点是否为字符串键 object 的 object。

    参数:
        value（object）表示等待判定是否为 object 映射的未知配置节点。

    返回:
        TypeGuard[dict[str, dict[str, object]]]: 判断测试 JSON 节点是否为字符串键 object 的 object。
    """

    return _is_object(value) and all(_is_object(item) for item in value.values())


def _object_map(value: object) -> dict[str, dict[str, object]]:
    """返回原位可变的嵌套 object，结构不符时使 fixture 立即失败。

    参数:
        value（object）表示必须收窄成 object 映射的未知配置节点。

    返回:
        dict[str, dict[str, object]]: 返回原位可变的嵌套 object，结构不符时使 fixture 立即失败。
    """

    assert _is_object_map(value)
    return value


def _is_string_map(value: object) -> TypeGuard[dict[str, str]]:
    """判断测试 JSON 节点是否为字符串键值 object。

    参数:
        value（object）表示等待判定是否为字符串值映射的未知配置节点。

    返回:
        TypeGuard[dict[str, str]]: 判断测试 JSON 节点是否为字符串键值 object。
    """

    return _is_object(value) and all(isinstance(item, str) for item in value.values())


def _string_map(value: object) -> dict[str, str]:
    """返回原位可变的字符串键值 object，结构不符时使 fixture 立即失败。

    参数:
        value（object）表示必须收窄成字符串值映射的未知配置节点。

    返回:
        dict[str, str]: 返回原位可变的字符串键值 object，结构不符时使 fixture 立即失败。
    """

    assert _is_string_map(value)
    return value


def _volume_by_target(
    service: Mapping[str, object],
    target: str,
) -> dict[str, object]:
    """按显式容器 target 取得唯一测试挂载。

    参数:
        service（Mapping[str, object]）表示包含渲染 volumes 的测试服务。
        target（str）表示中央目录或运行锁合同声明的容器目标。

    返回:
        dict[str, object]: target 精确匹配且唯一的原位可变挂载对象。
    """

    matches = [volume for volume in _object_list(service["volumes"]) if volume.get("target") == target]
    assert len(matches) == 1
    return matches[0]


def _secret_mount_by_source(
    service: Mapping[str, object],
    source: str,
) -> dict[str, object]:
    """按登记 Compose source 取得唯一测试 Secret 挂载。

    参数:
        service（Mapping[str, object]）表示包含渲染 secrets 的测试服务。
        source（str）表示 DeploymentSecretBinding 登记的 Compose source。

    返回:
        dict[str, object]: source 精确匹配且唯一的原位可变 Secret 挂载对象。
    """

    matches = [mount for mount in _object_list(service["secrets"]) if mount.get("source") == source]
    assert len(matches) == 1
    return matches[0]


def _single_object(value: object) -> dict[str, object]:
    """取得唯一 object，拒绝通过列表位置推断语义。

    参数:
        value（object）表示必须收窄为单一 JSON object 的未知列表节点。

    返回:
        dict[str, object]: 经基数检查确认唯一的原位可变 object。
    """

    items = _object_list(value)
    assert len(items) == 1
    return items[0]


def _write_deployment_fixture(
    tmp_path: Path,
) -> tuple[Path, dict[str, str], dict[str, Path]]:
    """从正式 env.template 创建一份路径隔离且 Secret 内容合成的部署 env。

    参数:
        tmp_path（Path）表示 pytest 独占临时目录。

    返回:
        tuple[Path, dict[str, str], dict[str, Path]]: env 文件、严格解析值和登记宿主文件路径。

    副作用:
        创建实例目录、活动应用状态目录和中央绑定投影出的测试 Secret；不访问网络或真实 Docker。
    """

    values = parse_deployment_environment((_ROOT / "deploy" / "env.template").resolve())
    instance_root = (tmp_path / "instance").resolve()
    storage_instance = instance_root / LOCAL_STATE_PATH
    for directory in (
        *(instance_root / spec.relative_path for spec in RUNTIME_DIRECTORY_SPECS),
        storage_instance,
    ):
        directory.mkdir(parents=True, exist_ok=True)
    (instance_root / LOCAL_CONTROL_PATH / OPERATION_LOCK_FILE_NAME).write_bytes(b"")
    values[_INSTANCE_ROOT_ENVIRONMENT] = str(instance_root)
    values[_APPLICATION_STATE_ENVIRONMENT] = str(storage_instance)
    values["PLUGIN_CONFIGURATION_HOST_ROOT"] = str((tmp_path / "plugins").resolve())
    values["PLUGIN_CONFIGURATION_HOST_FILE"] = str((tmp_path / "plugins" / "plugins.json").resolve())
    values[_STORAGE_GENERATION_ENVIRONMENT] = "generation-test"
    values[_COMPOSE_PROJECT_ENVIRONMENT] = DEPLOYMENT_PROJECT_NAME_POLICY.candidate("c" * 64)
    values[_PUBLIC_BINDINGS_ENVIRONMENT] = '[{"bind_ipv4":"192.0.2.10","port":19081}]'
    values[_CLIENT_SOURCE_ENVIRONMENT] = "198.51.100.20/32"
    derived_build_values: tuple[tuple[DeploymentDerivedValueKind, str], ...] = (
        ("build_commit", _BUILD.build_commit),
        ("build_time", _BUILD.build_time),
        ("build_recipe_digest", _BUILD.build_recipe_digest),
        ("image_tag", _BUILD.image_tag),
    )
    for value_kind, value in derived_build_values:
        values[_INPUTS_BY_DERIVED_VALUE_KIND[value_kind].name] = value

    secret_directory = (tmp_path / "secrets").resolve()
    secret_directory.mkdir()
    for binding in DEPLOYMENT_SECRET_BINDINGS:
        if binding.content_kind == "postgres_profile":
            domain = binding.postgres_profile_role
            assert domain is not None
            content = json.dumps(
                {
                    "format": "lyraflock-application-postgres-v1",
                    "instance_id": "instance_test",
                    "database_id": "database_test",
                    "storage_generation": "generation-test",
                    "domain": domain,
                    "purpose": "runtime",
                    "host": "localhost",
                    "hostaddr": "127.0.0.1",
                    "port": 25432,
                    "dbname": "application_test",
                    "user": domain + "_runtime",
                    "password": "test-only-postgres-password",
                    "sslmode": "disable",
                }
            ).encode()
        elif binding.content_kind == "backup_key":
            content = b"b" * 32
        else:
            content = b""
        path = secret_directory / binding.canonical_file_name
        path.write_bytes(content)
        values[binding.host_environment_name] = str(path)
    tls_directory = (tmp_path / "edge-tls").resolve()
    tls_directory.mkdir()
    for tls_binding in DEPLOYMENT_TLS_BINDINGS:
        path = tls_directory / tls_binding.canonical_file_name
        path.write_text(f"test-{tls_binding.role}\n", encoding="utf-8")
        values[tls_binding.host_environment_name] = str(path)
    env_file = (tmp_path / "deploy.env").resolve()
    env_file.write_text(
        "".join(f"{key}='{value}'\n" for key, value in sorted(values.items())),
        encoding="utf-8",
        newline="\n",
    )
    parsed = parse_deployment_environment(env_file)
    host_files = dict(resolve_compose_host_files(env_file, parsed))
    return env_file, parsed, host_files


def _backend_environment(values: Mapping[str, str]) -> dict[str, str]:
    """从部署 env 构造正式 Compose 渲染后的 backend 环境。

    参数:
        values（Mapping[str, str]）表示严格部署值。

    返回:
        dict[str, str]: Settings 操作员键、Compose 固定键、构建键和登记 ``_FILE`` 入口。
    """

    environment = {
        key: values[key] for key in runtime_deployment_environment_names(ConfigDeploymentTarget.ENV_TEMPLATE)
    }
    environment.update(
        _compose_managed_setting_values(
            _FROZEN_RUNTIME_TOPOLOGY,
            _BUILD,
            values,
        )
    )
    environment.update(
        {
            runtime_name: values[deployment_name]
            for runtime_name, deployment_name in _MANAGED_BACKEND_DEPLOYMENT_VALUES.items()
        }
    )
    environment.update(
        {
            binding.runtime_environment_name: str(DEPLOYMENT_CONTAINER_FILESYSTEM.secret_target(binding.target_name))
            for binding in DEPLOYMENT_SECRET_BINDINGS
        }
    )
    return environment


def _service_runtime_projection(
    *,
    role: str,
    healthcheck_interval_seconds: int | None = None,
) -> dict[str, object]:
    """从镜像运行规格投影一个长期服务的全部共同 Compose 字段。

    参数:
        role（str）表示部署镜像目录登记的服务角色。
        healthcheck_interval_seconds（int | None）表示候选策略登记的快速探针间隔。

    返回:
        dict[str, object]: 入口、权限、tmpfs、资源、日志、探针和生命周期字段。
    """

    runtime = deployment_image_specs_by_role()[role].compose_runtime
    assert runtime is not None
    return runtime.compose_runtime_projection(
        healthcheck_interval_seconds=healthcheck_interval_seconds,
    )


def _compose_config(
    values: Mapping[str, str],
    host_files: Mapping[str, Path],
    *,
    backend_healthcheck_interval_seconds: int | None = None,
) -> dict[str, object]:
    """构造与 ``docker compose config --format json`` 等价的严格测试 object。

    参数:
        values（Mapping[str, str]）表示部署 env。
        host_files（Mapping[str, Path]）表示中央绑定登记的宿主 Secret 文件。
        backend_healthcheck_interval_seconds（int | None）表示候选策略登记的快速探针间隔。

    返回:
        dict[str, object]: 由拓扑、Secret 绑定和运行目录契约投影的 Compose object。
    """

    instance_root = Path(values[_INSTANCE_ROOT_ENVIRONMENT])
    writable_volumes: list[dict[str, object]] = []
    for spec in compose_runtime_directory_specs():
        source_kind, target = spec.require_compose_binding()
        if source_kind is ComposeRuntimeSourceKind.INSTANCE_ROOT:
            source = str(instance_root / spec.relative_path)
        elif source_kind is ComposeRuntimeSourceKind.APPLICATION_STATE:
            source = values[_APPLICATION_STATE_ENVIRONMENT]
        else:
            raise AssertionError("Compose 写目录缺少显式 source 类型")
        writable_volumes.append(
            {
                "type": "bind",
                "source": source,
                "target": target.as_posix(),
                "bind": {"create_host_path": False},
            }
        )
    backend_runtime = deployment_image_specs_by_role()[_FROZEN_RUNTIME_TOPOLOGY.backend.role.value].compose_runtime
    assert backend_runtime is not None
    image_specs = deployment_image_specs_by_role()
    backend: dict[str, object] = {
        **_service_runtime_projection(
            role=_FROZEN_RUNTIME_TOPOLOGY.backend.role.value,
            healthcheck_interval_seconds=backend_healthcheck_interval_seconds,
        ),
        "image": (f"{image_specs[_FROZEN_RUNTIME_TOPOLOGY.backend.role.value].repository}:" f"{_BUILD.image_tag}"),
        "environment": _backend_environment(values),
        "expose": [str(_BACKEND_PORT)],
        "secrets": [
            {
                "source": binding.compose_source_name,
                "target": binding.target_name,
            }
            for binding in DEPLOYMENT_SECRET_BINDINGS
        ],
        "volumes": [
            *writable_volumes,
            {
                "type": "bind",
                "source": str(instance_root / LOCAL_CONTROL_PATH / OPERATION_LOCK_FILE_NAME),
                "target": OPERATION_LOCK_RUNTIME_TARGET.as_posix(),
                "read_only": True,
                "bind": {"create_host_path": False},
            },
            {
                "type": "bind",
                "source": values["PLUGIN_CONFIGURATION_HOST_ROOT"],
                "target": "/run/plugin-config",
                "read_only": True,
                "bind": {"create_host_path": False},
            },
        ],
        "networks": {_NETWORK_NAME: {"ipv4_address": _BACKEND_IPV4_ADDRESS}},
    }
    assert frozenset(backend) == backend_runtime.compose_field_names
    gateway_runtime = deployment_image_specs_by_role()[_FROZEN_RUNTIME_TOPOLOGY.gateway.role.value].compose_runtime
    assert gateway_runtime is not None
    gateway: dict[str, object] = {
        **_service_runtime_projection(
            role=_FROZEN_RUNTIME_TOPOLOGY.gateway.role.value,
        ),
        "image": (f"{image_specs[_FROZEN_RUNTIME_TOPOLOGY.gateway.role.value].repository}:" f"{_BUILD.image_tag}"),
        "environment": {
            EDGE_RUNTIME_POLICY.acl.source_cidr_environment: values[_CLIENT_SOURCE_ENVIRONMENT],
            **gateway_runtime.static_environment_mapping,
        },
        "depends_on": {_BACKEND_SERVICE_NAME: {"condition": "service_healthy"}},
        "ports": [
            {
                "host_ip": binding["bind_ipv4"],
                "mode": "ingress",
                "protocol": "tcp",
                "published": str(binding["port"]),
                "target": _GATEWAY_PORT,
            } for binding in json.loads(values[_PUBLIC_BINDINGS_ENVIRONMENT])
        ],
        "volumes": [
            {
                "type": "bind",
                "source": values[binding.host_environment_name],
                "target": binding.container_path,
                "read_only": True,
                "bind": {"create_host_path": False},
            }
            for binding in DEPLOYMENT_TLS_BINDINGS
        ],
        "networks": {_NETWORK_NAME: {"ipv4_address": _GATEWAY_IPV4_ADDRESS}},
    }
    assert frozenset(gateway) == gateway_runtime.compose_field_names
    return {
        "name": values[_COMPOSE_PROJECT_ENVIRONMENT],
        "services": {_BACKEND_SERVICE_NAME: backend, _GATEWAY_SERVICE_NAME: gateway},
        "networks": {
            _NETWORK_NAME: {
                "driver": "bridge",
                "ipam": {"config": [{"subnet": _NETWORK_SUBNET}]},
            }
        },
        "secrets": {
            binding.compose_source_name: {"file": str(host_files[binding.host_environment_name])}
            for binding in DEPLOYMENT_SECRET_BINDINGS
        },
    }


def _write_compose(tmp_path: Path, compose: Mapping[str, object]) -> Path:
    """把测试 Compose object 写为有界 UTF-8 JSON。

    参数:
        tmp_path（Path）表示 pytest 临时目录。
        compose（Mapping[str, object]）表示待写入渲染结构。

    返回:
        Path: 生成的绝对 JSON 路径。
    """

    path = (tmp_path / "compose.json").resolve()
    path.write_text(json.dumps(compose), encoding="utf-8")
    return path


def test_formal_env_template_exactly_matches_derived_deployment_keys() -> None:
    """正式 env.template 必须无缺失、无多余地覆盖 Settings 与部署合同派生键。"""

    values = parse_deployment_environment((_ROOT / "deploy" / "env.template").resolve())
    assert frozenset(values) == deployment_environment_names()
    assert not (direct_secret_environment_names() & values.keys())
    assert len(host_secret_file_requirements()) == len(DEPLOYMENT_SECRET_BINDINGS)
    validate_env_contract(values)


def test_complete_preflight_env_parser_rejects_linked_file_identity(
    tmp_path: Path,
) -> None:
    """完整部署预检必须复用边缘运行时的单链接稳定文件读取边界。

    参数:
        tmp_path（Path）表示 pytest 独占部署输入目录。
    """

    source = tmp_path / "deploy.env"
    source.write_text(
        f"{_BUILD_COMMIT_ENVIRONMENT}='local'\n",
        encoding="utf-8",
    )
    hardlink = tmp_path / "deploy-hardlink.env"
    hardlink.hardlink_to(source)

    with pytest.raises(DeploymentEnvironmentContractError, match="单链接普通文件"):
        parse_deployment_environment(source)


def test_complete_preflight_accepts_single_instance_postgres_roles(tmp_path: Path) -> None:
    """正式部署必须绑定同一数据库实例的四个独立运行角色。"""
    env_file, values, host_files = _write_deployment_fixture(tmp_path)
    compose_path = _write_compose(tmp_path, _compose_config(values, host_files))
    settings = validate_deployment_environment(
        env_file,
        compose_path,
        application_root=_ROOT,
        instance_root=Path(values[_INSTANCE_ROOT_ENVIRONMENT]),
        build_metadata=_BUILD,
        storage_generation_ref="generation-test",
    )
    assert settings.storage_generation == "generation-test"
    assert settings.conversation_postgres_secret_file == "/run/secrets/app_core_postgres"
    assert settings.wb_identity_postgres_secret_file == "/run/secrets/wb_identity_postgres"
    assert settings.wb_upload_postgres_secret_file == "/run/secrets/wb_upload_postgres"
    assert settings.wb_ocr_postgres_secret_file == "/run/secrets/wb_ocr_postgres"


def test_preflight_locates_additional_model_option_error(tmp_path: Path) -> None:
    """第二个模型的编译错误定位到附加清单和条目，诊断只给出固定原因。"""
    env, values, files = _write_deployment_fixture(tmp_path)
    provider = "vllm_chat_http_v1"
    options = {"endpoint_url": "http://model.invalid/v1/chat/completions", "allowed_hosts": "model.invalid",
               "allowed_ip_cidrs": "192.0.2.0/24", "model_id": "primary", "context_length": "65536"}
    extra_key = runtime_config_environment_name("model_gateway_additional_models")
    values[runtime_config_environment_name("model_gateway_provider_ref")] = provider
    values[runtime_config_environment_name("model_gateway_provider_options")] = ";".join(
        f"{key}={value}" for key, value in options.items())
    values[extra_key] = json.dumps([{"provider_ref": provider, "provider_options": {
        **options, "model_id": "secondary", "context_length": "invalid-test-value"}}])
    env.write_text("".join(f"{key}='{value}'\n" for key, value in sorted(values.items())), encoding="utf-8")
    with pytest.raises(DeploymentPreflightError) as captured:
        validate_deployment_environment(env, _write_compose(tmp_path, _compose_config(values, files)),
            application_root=_ROOT, instance_root=Path(values[_INSTANCE_ROOT_ENVIRONMENT]),
            build_metadata=_BUILD, storage_generation_ref="generation-test")
    message = str(captured.value)
    assert extra_key in message and "第 1 项" in message and "option_invalid" in message
    assert "invalid-test-value" not in message


@pytest.mark.parametrize("target", ["backend", "gateway", "network", "environment"])
def test_compose_instance_ownership_matches_frozen_metadata(tmp_path: Path, target: str) -> None:
    """真实预检接受完整实例投影，拒绝任一服务、网络或环境的缺失、外来和额外标签。"""

    env_file, values, host_files = _write_deployment_fixture(tmp_path)
    instance_id = "0123456789abcdef"
    metadata = replace(
        _BUILD,
        instance_id=instance_id,
        image_tag=DEPLOYMENT_IDENTITY_POLICY.image_tag(
            _BUILD.build_commit,
            _BUILD.build_recipe_digest,
            instance_id=instance_id,
        ),
    )
    instance_key = _INPUTS_BY_DERIVED_VALUE_KIND["deployment_instance_id"].name
    values[instance_key] = instance_id
    values[_INPUTS_BY_DERIVED_VALUE_KIND["image_tag"].name] = metadata.image_tag
    compose = _compose_config(values, host_files)
    services = _object_map(compose["services"])
    network = _object_map(compose["networks"])[_NETWORK_NAME]
    for name, service in services.items():
        service["image"] = f"{deployment_image_specs_by_role()[name].repository}:{metadata.image_tag}"
        service["labels"] = {DEPLOYMENT_INSTANCE_LABEL: instance_id}
    network["labels"] = {DEPLOYMENT_INSTANCE_LABEL: instance_id}

    def validate() -> dict[str, str]:
        """通过公开 Compose 预检入口验证同一组冻结输入。"""

        return validated_compose_runtime_environment(
            compose_config_file=_write_compose(tmp_path, compose),
            env_file=env_file,
            deployment_values=values,
            host_files=host_files,
            build_metadata=metadata,
            instance_root=Path(values[_INSTANCE_ROOT_ENVIRONMENT]),
        )

    assert validate() == _backend_environment(values)
    if target == "environment":
        values[instance_key] = "fedcba9876543210"
        with pytest.raises(ComposeDeploymentContractError, match="冻结实例身份"):
            validate()
        return
    subject = network if target == "network" else services[target]
    for labels in (
        None,
        {},
        {DEPLOYMENT_INSTANCE_LABEL: "fedcba9876543210"},
        {DEPLOYMENT_INSTANCE_LABEL: instance_id, "extra": "unexpected"},
    ):
        if labels is None:
            subject.pop("labels")
        else:
            subject["labels"] = labels
        with pytest.raises(ComposeDeploymentContractError, match="标签漂移|字段全集漂移"):
            validate()


@pytest.mark.parametrize("preserve_settings", [True, False])
def test_complete_preflight_rejects_external_runtime_network(
    preserve_settings: bool,
    tmp_path: Path,
) -> None:
    """运行网络归本实例独占，伪造相同网桥和网段也不能接管外部网络。"""

    env_file, values, host_files = _write_deployment_fixture(tmp_path)
    network_name = "frozen-production-network"
    compose = _compose_config(values, host_files)
    network = _object_map(compose["networks"])[_NETWORK_NAME]
    if not preserve_settings:
        network.clear()
        network["ipam"] = {}
    network.update(name=network_name, external=True)
    with pytest.raises(DeploymentPreflightError, match="运行网络"):
        validate_deployment_environment(
            env_file,
            _write_compose(tmp_path, compose),
            application_root=_ROOT,
            instance_root=Path(values[_INSTANCE_ROOT_ENVIRONMENT]),
            build_metadata=_BUILD,
            storage_generation_ref="generation-test",
        )


def test_unstructured_settings_failure_never_exposes_original_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Settings 边界的未知异常不得把输入值带入 operations 预检诊断。

    参数:
        tmp_path（Path）表示完整部署 fixture 的隔离根。
        monkeypatch（pytest.MonkeyPatch）表示替换 Settings 唯一加载边界的测试工具。
    """

    env_file, values, host_files = _write_deployment_fixture(tmp_path)
    compose_path = _write_compose(
        tmp_path,
        _compose_config(values, host_files),
    )
    private_detail = "synthetic-test-credential-settings-invalid"

    def fail_settings_load(
        *_args: object,
        **_kwargs: object,
    ) -> Never:
        """模拟包含未信任原始值的非结构化 Settings 故障。

        参数:
            _args（object）表示 Settings 加载器的位置参数。
            _kwargs（object）表示 Settings 加载器的关键字参数。

        返回:
            Never: 本故障注入固定抛错，不返回配置。

        异常:
            ValueError: 每次调用均携带不应公开的合成原始值。
        """

        raise ValueError(private_detail)

    monkeypatch.setattr(
        "scripts.operations.runtime.config_preflight.load_runtime_settings",
        fail_settings_load,
    )

    with pytest.raises(DeploymentPreflightError) as captured:
        validate_deployment_environment(
            env_file,
            compose_path,
            application_root=_ROOT,
            instance_root=Path(values[_INSTANCE_ROOT_ENVIRONMENT]),
            build_metadata=_BUILD,
            storage_generation_ref="generation-test",
        )

    assert str(captured.value) == "运行配置校验未返回结构化错误。"
    assert private_detail not in str(captured.value)


def test_candidate_preflight_uses_only_registered_fast_healthcheck_interval(
    tmp_path: Path,
) -> None:
    """候选快速探针必须由候选策略投影，稳定预检不得静默接受该漂移。"""

    env_file, values, host_files = _write_deployment_fixture(tmp_path)
    interval_seconds = _FROZEN_RUNTIME_TOPOLOGY.candidate_network.healthcheck_interval_seconds
    compose_path = _write_compose(
        tmp_path,
        _compose_config(
            values,
            host_files,
            backend_healthcheck_interval_seconds=interval_seconds,
        ),
    )
    with pytest.raises(DeploymentPreflightError, match="healthcheck"):
        validate_deployment_environment(
            env_file,
            compose_path,
            application_root=_ROOT,
            instance_root=Path(values[_INSTANCE_ROOT_ENVIRONMENT]),
            build_metadata=_BUILD,
            storage_generation_ref="generation-test",
        )

    settings = validate_deployment_environment(
        env_file,
        compose_path,
        application_root=_ROOT,
        instance_root=Path(values[_INSTANCE_ROOT_ENVIRONMENT]),
        build_metadata=_BUILD,
        storage_generation_ref="generation-test",
        backend_healthcheck_interval_seconds=interval_seconds,
    )
    assert settings.storage_generation == "generation-test"


def test_candidate_preflight_accepts_only_loopback_ephemeral_gateway_exposure(
    tmp_path: Path,
) -> None:
    """候选预检必须显式接受 override 的 loopback ``published=0``，正式模式仍拒绝。"""

    env_file, values, _host_files = _write_deployment_fixture(tmp_path)
    subnet = next(
        _FROZEN_RUNTIME_TOPOLOGY.candidate_network.pool.subnets(
            new_prefix=_FROZEN_RUNTIME_TOPOLOGY.candidate_network.subnet_prefix,
        )
    )
    topology = _FROZEN_RUNTIME_TOPOLOGY.for_candidate(subnet)
    allocation = _FROZEN_RUNTIME_TOPOLOGY.candidate_network.resolve(subnet)
    values[_CLIENT_SOURCE_ENVIRONMENT] = str(allocation.bridge_gateway_source_network)
    env_file.write_text(
        "".join(f"{key}='{value}'\n" for key, value in sorted(values.items())),
        encoding="utf-8",
        newline="\n",
    )
    host_files = dict(resolve_compose_host_files(env_file, values))
    compose = _compose_config(
        values,
        host_files,
        backend_healthcheck_interval_seconds=_FROZEN_RUNTIME_TOPOLOGY.candidate_network.healthcheck_interval_seconds,
    )
    services = _object_map(compose["services"])
    backend = services[_BACKEND_SERVICE_NAME]
    gateway = services[_GATEWAY_SERVICE_NAME]
    _object_map(backend["networks"])[_NETWORK_NAME]["ipv4_address"] = str(topology.backend_ipv4_address)
    _object_map(gateway["networks"])[_NETWORK_NAME]["ipv4_address"] = str(topology.gateway_ipv4_address)
    _single_object(gateway["ports"]).update(
        {
            "host_ip": str(_FROZEN_RUNTIME_TOPOLOGY.candidate_network.edge_bind_address),
            "published": "0",
        }
    )
    network = _object_map(compose["networks"])[_NETWORK_NAME]
    ipam = _object(network["ipam"])
    _single_object(ipam["config"])["subnet"] = str(subnet)
    compose_path = _write_compose(tmp_path, compose)

    with pytest.raises(DeploymentPreflightError, match="发布绑定"):
        validate_deployment_environment(
            env_file,
            compose_path,
            application_root=_ROOT,
            instance_root=Path(values[_INSTANCE_ROOT_ENVIRONMENT]),
            build_metadata=_BUILD,
            storage_generation_ref="generation-test",
            runtime_topology=topology,
            backend_healthcheck_interval_seconds=_FROZEN_RUNTIME_TOPOLOGY.candidate_network.healthcheck_interval_seconds,
        )

    settings = validate_deployment_environment(
        env_file,
        compose_path,
        application_root=_ROOT,
        instance_root=Path(values[_INSTANCE_ROOT_ENVIRONMENT]),
        build_metadata=_BUILD,
        storage_generation_ref="generation-test",
        runtime_topology=topology,
        backend_healthcheck_interval_seconds=_FROZEN_RUNTIME_TOPOLOGY.candidate_network.healthcheck_interval_seconds,
        gateway_exposure_mode=ComposeGatewayExposureMode.CANDIDATE_LOOPBACK_EPHEMERAL,
    )
    assert settings.storage_generation == "generation-test"


def test_preflight_accepts_only_derived_compose_runtime_secret_names(tmp_path: Path) -> None:
    """Compose 渲染器补充的 Secret 名称必须逐项等于项目名和逻辑名的唯一派生值。

    参数:
        tmp_path（Path）表示隔离部署 env、Secret 和渲染 Compose 的临时目录。
    """

    env_file, values, host_files = _write_deployment_fixture(tmp_path)
    compose = _compose_config(values, host_files)
    secrets = _object_map(compose["secrets"])
    for source_name, definition in secrets.items():
        definition["name"] = f"{values[_COMPOSE_PROJECT_ENVIRONMENT]}_{source_name}"
    compose_path = _write_compose(tmp_path, compose)

    settings = validate_deployment_environment(
        env_file,
        compose_path,
        application_root=_ROOT,
        instance_root=Path(values[_INSTANCE_ROOT_ENVIRONMENT]),
        build_metadata=_BUILD,
        storage_generation_ref="generation-test",
    )

    assert settings.storage_generation == "generation-test"


@pytest.mark.parametrize(
    "normalized_defaults",
    (
        {},
        {"required": True},
        {"restart": False},
        {"required": True, "restart": False},
    ),
)
def test_preflight_accepts_only_safe_compose_dependency_default_projections(
    tmp_path: Path,
    normalized_defaults: dict[str, bool],
) -> None:
    """Compose 可显式投影安全缺省值，但不得因此复制一套版本专用依赖结构。

    参数:
        tmp_path（Path）表示隔离部署 env、Secret 和渲染 Compose 的临时目录。
        normalized_defaults（dict[str, bool]）表示当前 Compose 实现可能省略或显式输出的规范缺省值。
    """

    env_file, values, host_files = _write_deployment_fixture(tmp_path)
    compose = _compose_config(values, host_files)
    services = _object_map(compose["services"])
    gateway = services[_GATEWAY_SERVICE_NAME]
    dependencies = _object_map(gateway["depends_on"])
    dependencies[_BACKEND_SERVICE_NAME].update(normalized_defaults)
    compose_path = _write_compose(tmp_path, compose)

    settings = validate_deployment_environment(
        env_file,
        compose_path,
        application_root=_ROOT,
        instance_root=Path(values[_INSTANCE_ROOT_ENVIRONMENT]),
        build_metadata=_BUILD,
        storage_generation_ref="generation-test",
    )

    assert settings.storage_generation == "generation-test"


@pytest.mark.parametrize(
    "edge_source_cidrs",
    (
        "127.0.0.1/32,192.0.2.10/32",
        "192.0.2.7/24",
    ),
)
def test_preflight_requires_one_canonical_client_source_cidr_serialization(
    tmp_path: Path,
    edge_source_cidrs: str,
) -> None:
    """Settings 可解析但 Caddy token 化不同的 CIDR 文本必须在发布前失败关闭。

    参数:
        tmp_path（Path）表示隔离部署环境与 Secret 根。
        edge_source_cidrs（str）表示逗号分隔或含主机位的非规范输入。
    """

    env_file, values, host_files = _write_deployment_fixture(tmp_path)
    values[_CLIENT_SOURCE_ENVIRONMENT] = edge_source_cidrs
    env_file.write_text(
        "".join(f"{key}='{value}'\n" for key, value in sorted(values.items())),
        encoding="utf-8",
        newline="\n",
    )
    compose_path = _write_compose(tmp_path, _compose_config(values, host_files))

    with pytest.raises(DeploymentPreflightError, match="APP_PUBLIC_BINDINGS 或工作台客户端来源非法"):
        validate_deployment_environment(
            env_file,
            compose_path,
            application_root=_ROOT,
            instance_root=Path(values[_INSTANCE_ROOT_ENVIRONMENT]),
            build_metadata=_BUILD,
            storage_generation_ref="generation-test",
        )


@pytest.mark.parametrize(
    "drift",
    (
        "backend_port",
        "gateway_volume",
        "health_credential",
        "unapproved_source_hint",
        "secret_on_gateway",
        "storage_mount",
        "network_ip",
        "privileged",
        "project_name",
        "top_level_field",
        "service_set",
        "backend_environment_set",
        "operator_environment",
        "managed_environment",
        "build_commit_environment",
        "build_time_environment",
        "secret_environment",
        "secret_definition_file",
        "secret_definition_name",
        "secret_definition_extra_field",
        "secret_mount_count",
        "secret_mount_structure",
        "secret_mount_type",
        "secret_mount_set",
        "backend_image",
        "gateway_image",
        "backend_build",
        "gateway_build",
        "build_commit_source",
        "build_time_source",
        "backend_expose",
        "backend_command",
        "backend_volume_count",
        "backend_volume_shape",
        "backend_volume_bind",
        "backend_volume_type",
        "backend_lock_source",
        "backend_lock_writable",
        "plugin_configuration_writable",
        "plugin_configuration_single_file",
        "plugin_configuration_source",
        "health_shape",
        "health_interval",
        "health_timeout",
        "health_retries",
        "health_start_period",
        "dependency",
        "dependency_required_false",
        "dependency_required_type",
        "dependency_restart_true",
        "dependency_restart_type",
        "dependency_extra_field",
        "dependency_extra_service",
        "port_shape",
        "port_extra_field",
        "port_drift",
        "port_bind_address",
        "gateway_environment",
        "hardening_user",
        "hardening_capability",
        "hardening_init",
        "hardening_restart",
        "hardening_logging",
        "hardening_entrypoint",
        "hardening_extra_hosts",
        "hardening_tmpfs",
        "hardening_cpu",
        "hardening_memory",
        "hardening_stop_grace",
        "service_extra_field",
        "network_driver",
        "network_subnet",
        "backend_network_ip",
    ),
)
def test_compose_security_and_storage_drift_fail_closed(tmp_path: Path, drift: str) -> None:
    """Compose 任一闭集、构建、挂载、Secret、网络或最小权限漂移必须在 Settings 前被拒绝。

    参数:
        tmp_path（Path）表示隔离部署 env、Secret 和渲染 Compose 的临时目录。
        drift（str）表示本轮只注入的一类 Compose 契约漂移。
    """

    env_file, values, host_files = _write_deployment_fixture(tmp_path)
    compose = copy.deepcopy(_compose_config(values, host_files))
    services = _object(compose["services"])
    backend = _object(services[_BACKEND_SERVICE_NAME])
    gateway = _object(services[_GATEWAY_SERVICE_NAME])
    if drift == "backend_port":
        backend["ports"] = [{"published": str(_BACKEND_PORT), "target": _BACKEND_PORT}]
    elif drift == "gateway_volume":
        _volume_by_target(
            gateway,
            DEPLOYMENT_TLS_BINDINGS[0].container_path,
        )["target"] = "/srv/unapproved"
    elif drift == "health_credential":
        health = _object(backend["healthcheck"])
        health["test"] = [
            "CMD-SHELL",
            f"curl -H 'Authorization: Bearer fixed' localhost:{_BACKEND_PORT}",
        ]
    elif drift == "unapproved_source_hint":
        environment = _string_map(backend["environment"])
        environment["FORWARDED_ALLOW_IPS"] = "*"
    elif drift == "secret_on_gateway":
        gateway["secrets"] = [
            {
                "source": _REPRESENTATIVE_SECRET_BINDING.compose_source_name,
                "target": _REPRESENTATIVE_SECRET_BINDING.target_name,
            }
        ]
    elif drift == "storage_mount":
        _volume_by_target(
            backend,
            _STORAGE_COMPOSE_TARGET.as_posix(),
        )["source"] = str(tmp_path / "wrong-generation")
    elif drift == "network_ip":
        networks = _object(gateway["networks"])
        networks[_NETWORK_NAME] = {"ipv4_address": "192.0.2.11"}
    elif drift == "privileged":
        backend["privileged"] = True
    elif drift == "project_name":
        compose["name"] = "wrong-project"
    elif drift == "top_level_field":
        compose["unexpected"] = True
    elif drift == "service_set":
        services["ui"] = {}
    elif drift == "backend_environment_set":
        environment = _string_map(backend["environment"])
        environment.pop(_ACCOUNT_DATABASE_RUNTIME_ENVIRONMENT)
    elif drift == "operator_environment":
        environment = _string_map(backend["environment"])
        environment[_ACCOUNT_DATABASE_RUNTIME_ENVIRONMENT] = "/run/secrets/wrong-postgres-profile"
    elif drift == "managed_environment":
        environment = _string_map(backend["environment"])
        environment[_BACKEND_PORT_RUNTIME_ENVIRONMENT] = "9000"
    elif drift == "build_commit_environment":
        environment = _string_map(backend["environment"])
        environment[_BUILD_COMMIT_RUNTIME_ENVIRONMENT] = "other"
    elif drift == "build_time_environment":
        environment = _string_map(backend["environment"])
        environment[_BUILD_TIME_RUNTIME_ENVIRONMENT] = "other"
    elif drift == "secret_environment":
        environment = _string_map(backend["environment"])
        environment[_REPRESENTATIVE_SECRET_BINDING.runtime_environment_name] = "/tmp/secret"
    elif drift == "secret_definition_file":
        secrets = _object_map(compose["secrets"])
        secrets[_REPRESENTATIVE_SECRET_BINDING.compose_source_name]["file"] = str(tmp_path / "wrong-secret")
    elif drift == "secret_definition_name":
        secrets = _object_map(compose["secrets"])
        secrets[_REPRESENTATIVE_SECRET_BINDING.compose_source_name]["name"] = (
            f"other-project_" f"{_REPRESENTATIVE_SECRET_BINDING.compose_source_name}"
        )
    elif drift == "secret_definition_extra_field":
        secrets = _object_map(compose["secrets"])
        secrets[_REPRESENTATIVE_SECRET_BINDING.compose_source_name]["name"] = (
            f"{values[_COMPOSE_PROJECT_ENVIRONMENT]}_" f"{_REPRESENTATIVE_SECRET_BINDING.compose_source_name}"
        )
        secrets[_REPRESENTATIVE_SECRET_BINDING.compose_source_name]["unexpected"] = True
    elif drift == "secret_mount_count":
        mounts = _object_list(backend["secrets"])
        mounts.pop()
    elif drift == "secret_mount_structure":
        _secret_mount_by_source(
            backend,
            _REPRESENTATIVE_SECRET_BINDING.compose_source_name,
        )["unexpected"] = True
    elif drift == "secret_mount_type":
        _secret_mount_by_source(
            backend,
            _REPRESENTATIVE_SECRET_BINDING.compose_source_name,
        )["source"] = 1
    elif drift == "secret_mount_set":
        _secret_mount_by_source(
            backend,
            _REPRESENTATIVE_SECRET_BINDING.compose_source_name,
        )["target"] = "wrong-target"
    elif drift == "backend_image":
        backend["image"] = "wrong:local"
    elif drift == "gateway_image":
        gateway["image"] = "wrong:local"
    elif drift == "backend_build":
        backend["build"] = {}
    elif drift == "gateway_build":
        gateway["build"] = {}
    elif drift == "build_commit_source":
        values[_BUILD_COMMIT_ENVIRONMENT] = "other"
        env_file.write_text(
            "".join(f"{key}='{value}'\n" for key, value in sorted(values.items())),
            encoding="utf-8",
            newline="\n",
        )
    elif drift == "build_time_source":
        values[_BUILD_TIME_ENVIRONMENT] = "2026-01-02T00:00:00Z"
        env_file.write_text(
            "".join(f"{key}='{value}'\n" for key, value in sorted(values.items())),
            encoding="utf-8",
            newline="\n",
        )
    elif drift == "backend_expose":
        backend["expose"] = ["9000"]
    elif drift == "backend_command":
        backend["command"] = ["python", "start.py"]
    elif drift == "backend_volume_count":
        volumes = _object_list(backend["volumes"])
        volumes.pop()
    elif drift == "backend_volume_shape":
        _volume_by_target(
            backend,
            _REPRESENTATIVE_WRITABLE_COMPOSE_TARGET.as_posix(),
        )["read_only"] = True
    elif drift == "backend_volume_bind":
        _volume_by_target(
            backend,
            _REPRESENTATIVE_WRITABLE_COMPOSE_TARGET.as_posix(),
        )["bind"] = {"create_host_path": True}
    elif drift == "backend_volume_type":
        _volume_by_target(
            backend,
            _REPRESENTATIVE_WRITABLE_COMPOSE_TARGET.as_posix(),
        )["source"] = 1
    elif drift == "backend_lock_source":
        _volume_by_target(
            backend,
            OPERATION_LOCK_RUNTIME_TARGET.as_posix(),
        )["source"] = str(tmp_path / "wrong.lock")
    elif drift == "backend_lock_writable":
        _volume_by_target(
            backend,
            OPERATION_LOCK_RUNTIME_TARGET.as_posix(),
        )["read_only"] = False
    elif drift == "plugin_configuration_writable":
        _volume_by_target(backend, "/run/plugin-config")["read_only"] = False
    elif drift == "plugin_configuration_single_file":
        _volume_by_target(backend, "/run/plugin-config")["target"] = "/run/plugin-config/plugins.json"
    elif drift == "plugin_configuration_source":
        _volume_by_target(backend, "/run/plugin-config")["source"] = str(tmp_path / "other-instance")
    elif drift == "health_shape":
        backend["healthcheck"] = "not-an-object"
    elif drift == "health_interval":
        _object(backend["healthcheck"])["interval"] = "29s"
    elif drift == "health_timeout":
        _object(backend["healthcheck"])["timeout"] = "9s"
    elif drift == "health_retries":
        _object(backend["healthcheck"])["retries"] = 4
    elif drift == "health_start_period":
        _object(backend["healthcheck"])["start_period"] = "19s"
    elif drift == "dependency":
        gateway["depends_on"] = {_BACKEND_SERVICE_NAME: {"condition": "service_started"}}
    elif drift == "dependency_required_false":
        gateway["depends_on"] = {
            _BACKEND_SERVICE_NAME: {
                "condition": "service_healthy",
                "required": False,
            }
        }
    elif drift == "dependency_required_type":
        gateway["depends_on"] = {
            _BACKEND_SERVICE_NAME: {
                "condition": "service_healthy",
                "required": 1,
            }
        }
    elif drift == "dependency_restart_true":
        gateway["depends_on"] = {
            _BACKEND_SERVICE_NAME: {
                "condition": "service_healthy",
                "restart": True,
            }
        }
    elif drift == "dependency_restart_type":
        gateway["depends_on"] = {
            _BACKEND_SERVICE_NAME: {
                "condition": "service_healthy",
                "restart": 0,
            }
        }
    elif drift == "dependency_extra_field":
        gateway["depends_on"] = {
            _BACKEND_SERVICE_NAME: {
                "condition": "service_healthy",
                "unexpected": False,
            }
        }
    elif drift == "dependency_extra_service":
        gateway["depends_on"] = {
            _BACKEND_SERVICE_NAME: {"condition": "service_healthy"},
            "other": {"condition": "service_healthy"},
        }
    elif drift == "port_shape":
        gateway["ports"] = []
    elif drift == "port_extra_field":
        _single_object(gateway["ports"])["name"] = "unexpected"
    elif drift == "port_drift":
        _single_object(gateway["ports"])["published"] = "19082"
    elif drift == "port_bind_address":
        _single_object(gateway["ports"])["host_ip"] = "0.0.0.0"
    elif drift == "gateway_environment":
        gateway["environment"] = {EDGE_RUNTIME_POLICY.acl.source_cidr_environment: "203.0.113.0/24"}
    elif drift == "hardening_user":
        backend["user"] = "0:0"
    elif drift == "hardening_capability":
        gateway["cap_drop"] = []
    elif drift == "hardening_init":
        backend["pids_limit"] = 257
    elif drift == "hardening_restart":
        gateway["restart"] = "always"
    elif drift == "hardening_logging":
        backend["logging"] = {"driver": "json-file"}
    elif drift == "hardening_entrypoint":
        backend["entrypoint"] = ["sh"]
    elif drift == "hardening_extra_hosts":
        backend["extra_hosts"] = []
    elif drift == "hardening_tmpfs":
        gateway["tmpfs"] = []
    elif drift == "hardening_cpu":
        backend["cpus"] = 4
    elif drift == "hardening_memory":
        gateway["mem_limit"] = "1"
    elif drift == "hardening_stop_grace":
        gateway["stop_grace_period"] = "1s"
    elif drift == "service_extra_field":
        backend["sysctls"] = {}
    elif drift == "network_driver":
        compose_networks = _object_map(compose["networks"])
        compose_networks[_NETWORK_NAME]["driver"] = "host"
    elif drift == "network_subnet":
        compose_networks = _object_map(compose["networks"])
        ipam = _object(compose_networks[_NETWORK_NAME]["ipam"])
        ipam["config"] = [{"subnet": "192.0.2.0/24"}]
    elif drift == "backend_network_ip":
        networks = _object(backend["networks"])
        networks[_NETWORK_NAME] = {"ipv4_address": "192.0.2.21"}
    else:
        raise AssertionError(drift)

    compose_path = _write_compose(tmp_path, compose)
    with pytest.raises(DeploymentPreflightError):
        validate_deployment_environment(
            env_file,
            compose_path,
            application_root=_ROOT,
            instance_root=Path(values[_INSTANCE_ROOT_ENVIRONMENT]),
            build_metadata=_BUILD,
            storage_generation_ref="generation-test",
        )


def test_invalid_backup_key_fails_before_runtime(tmp_path: Path) -> None:
    """备份密钥长度不符时拒绝部署，未尝试连接任何服务。"""
    env_file, values, host_files = _write_deployment_fixture(tmp_path)
    compose_path = _write_compose(tmp_path, _compose_config(values, host_files))
    Path(values["STORAGE_BACKUP_KEY_HOST_FILE"]).write_bytes(b"short")
    with pytest.raises(DeploymentPreflightError, match="STORAGE_BACKUP_KEY_HOST_FILE"):
        validate_deployment_environment(
            env_file,
            compose_path,
            application_root=_ROOT,
            instance_root=Path(values[_INSTANCE_ROOT_ENVIRONMENT]),
            build_metadata=_BUILD,
            storage_generation_ref="generation-test",
        )


@pytest.mark.parametrize("role", ["wb_identity", "wb_upload", "wb_ocr"])
def test_wrong_postgres_domain_fails_before_runtime(tmp_path: Path, role: str) -> None:
    """拒绝将应用库角色错配给身份、上传或 OCR 进程。"""
    env_file, values, host_files = _write_deployment_fixture(tmp_path)
    files = {item.postgres_profile_role: Path(values[item.host_environment_name])
             for item in DEPLOYMENT_SECRET_BINDINGS if item.content_kind == "postgres_profile"}
    files[role].write_bytes(files["app_core"].read_bytes())
    compose_path = _write_compose(tmp_path, _compose_config(values, host_files))
    with pytest.raises(DeploymentPreflightError, match="域或用途角色错配"):
        validate_deployment_environment(
            env_file, compose_path, application_root=_ROOT, instance_root=Path(values[_INSTANCE_ROOT_ENVIRONMENT]),
            build_metadata=_BUILD, storage_generation_ref="generation-test",
        )


@pytest.mark.parametrize("mutation", ("unknown", "missing", "direct_secret"))
def test_deployment_env_key_closure_rejects_unknown_missing_and_direct_secret(
    tmp_path: Path,
    mutation: str,
) -> None:
    """部署 env 必须精确闭合，不能以未知键、默认回退或直接 Secret 形成旁路。"""

    _, values, _ = _write_deployment_fixture(tmp_path)
    mutated = dict(values)
    if mutation == "unknown":
        mutated["UNREGISTERED_DEPLOYMENT_KEY"] = "value"
    elif mutation == "missing":
        mutated.pop(_STORAGE_GENERATION_ENVIRONMENT)
    elif mutation == "direct_secret":
        mutated[_REPRESENTATIVE_DIRECT_SECRET_ENVIRONMENT] = "not-allowed"
    else:
        raise AssertionError(mutation)
    with pytest.raises(DeploymentEnvironmentContractError):
        validate_env_contract(mutated)


def test_compose_contract_rejects_storage_generation_mismatch_without_reading_secrets(
    tmp_path: Path,
) -> None:
    """外层冻结代次与 backend 环境不一致时，Compose 合同必须立即拒绝。"""

    env_file, values, host_files = _write_deployment_fixture(tmp_path)
    compose_path = _write_compose(tmp_path, _compose_config(values, host_files))
    with pytest.raises(ComposeDeploymentContractError, match="存储代次"):
        validated_compose_runtime_environment(
            compose_config_file=compose_path,
            env_file=env_file,
            deployment_values=values,
            host_files=host_files,
            build_metadata=_BUILD,
            instance_root=Path(values[_INSTANCE_ROOT_ENVIRONMENT]),
            storage_generation_ref="different-generation",
        )


def test_compose_contract_rejects_state_mount_outside_fixed_application_root(
    tmp_path: Path,
) -> None:
    """活动物理实例不得指向控制根、备份根或任意同名目录。

    参数:
        tmp_path（Path）表示 pytest 独占临时目录。
    """

    env_file, values, host_files = _write_deployment_fixture(tmp_path)
    compose_path = _write_compose(tmp_path, _compose_config(values, host_files))
    mutated = dict(values)
    mutated[_APPLICATION_STATE_ENVIRONMENT] = str(
        Path(values[_INSTANCE_ROOT_ENVIRONMENT]) / LOCAL_CONTROL_PATH / "generation-test" / "instance-a"
    )
    with pytest.raises(ComposeDeploymentContractError, match="backup.key 根"):
        validated_compose_runtime_environment(
            compose_config_file=compose_path,
            env_file=env_file,
            deployment_values=mutated,
            host_files=host_files,
            build_metadata=_BUILD,
            instance_root=Path(values[_INSTANCE_ROOT_ENVIRONMENT]),
            storage_generation_ref="generation-test",
        )
