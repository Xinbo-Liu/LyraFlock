"""Compose、Dockerfile、Caddy、Secret 挂载、运行身份与 CI 容器发布闭包测试。"""

import ast
import configparser
import json
import re
from collections.abc import Hashable
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
import yaml

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_SECRET_BINDINGS,
    DEPLOYMENT_TLS_BINDINGS,
    deployment_input_specs_by_derived_value_kind,
    deployment_input_specs_by_role,
)
from agent_contracts.deployment.container import (
    DEPLOYMENT_BACKEND_DEPENDENCY_CONTEXT,
    DEPLOYMENT_CONTAINER_FILESYSTEM,
    DEPLOYMENT_SOURCE_DEPENDENCY_CONTEXT,
    deployment_image_specs_by_role,
    is_canonical_container_stage_alias,
)
from agent_contracts.deployment.repository_path import (
    is_canonical_deployment_repository_path,
)
from agent_contracts.deployment.runtime_layout import (
    LOCAL_CONTROL_PATH,
    OPERATION_LOCK_FILE_NAME,
    OPERATION_LOCK_RUNTIME_TARGET,
    PLUGIN_CONFIGURATION_RUNTIME_ROOT,
    RUNTIME_GID,
    RUNTIME_ROOT_SPECS,
    RUNTIME_UID,
    RuntimeDirectoryRole,
    compose_runtime_directory_specs,
)
from agent_contracts.runtime_topology import load_frozen_runtime_topology
from app.settings.config import (
    ConfigDeploymentTarget,
    runtime_deployment_environment_names,
)
from scripts.common.python_layout import repository_layout_packages
from scripts.common.repository_layout import required_docker_context_ignore_entries
from scripts.operations.edge_security.runtime import load_edge_runtime_policy
from scripts.operations.runtime.backend_runtime_source import stage_backend_runtime_sources
from scripts.operations.runtime.compose_contract import deployment_environment_names
from scripts.release.supply_chain import (
    dockerfile_stage_declarations,
    parse_dockerfile_copy_instruction,
    parse_dockerfile_instructions,
)

_FROZEN_RUNTIME_TOPOLOGY = load_frozen_runtime_topology()

ROOT = Path(__file__).resolve().parents[2]
_RUNTIME_UID_GID = f"{RUNTIME_UID}:{RUNTIME_GID}"


def _read(relative_path: str) -> str:
    """读取仓库内文本文件。

    参数:
        relative_path（str）表示相对仓库根目录的路径。

    返回:
        str: 文件文本内容。
    """

    return (ROOT / relative_path).read_text(encoding="utf-8")


def _env_template_values() -> dict[str, str]:
    """读取 env 模板的规范键值投影。

    返回:
        dict[str, str]: 以环境键索引的模板文本值。
    """

    values: dict[str, str] = {}
    for line in _read("deploy/env.template").splitlines():
        if not line or line.startswith("#"):
            continue
        name, separator, value = line.partition("=")
        assert separator and name not in values
        values[name] = value
    return values


class _UniqueKeyLoader(yaml.SafeLoader):
    """读取配置的实际 YAML 值，拒绝重复映射键与隐式合并。"""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Hashable, object]:
        """在构建映射前验证每个键唯一，合并键由安全构造器拒绝。"""
        keys: set[Hashable] = set()
        for key_node, _value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            assert isinstance(key, Hashable) and key not in keys, "YAML 映射键必须可哈希且不得重复"
            keys.add(key)
        return super().construct_mapping(node, deep=deep)


@pytest.fixture(scope="module")
def compose() -> dict[str, Any]:
    """同一文件的 Compose 检查共用一次解析结果，仅作读取。"""
    document: object = yaml.load(_read("deploy/docker-compose.yml"), Loader=_UniqueKeyLoader)
    assert isinstance(document, dict)
    return document


def test_compose_has_exact_backend_gateway_service_closure(compose: dict[str, Any]) -> None:
    """Compose 服务闭集必须与运行拓扑登记完全一致。"""

    compose_project = deployment_input_specs_by_derived_value_kind()["compose_project"]
    assert compose["name"].startswith(f"${{{compose_project.name}:?")
    assert compose["name"].endswith("}")
    assert set(compose["services"]) == {
        endpoint.compose_service_name for endpoint, _address in _FROZEN_RUNTIME_TOPOLOGY.service_bindings.values()
    }
    backend = compose["services"][_FROZEN_RUNTIME_TOPOLOGY.backend.compose_service_name]
    backend_runtime = deployment_image_specs_by_role()[_FROZEN_RUNTIME_TOPOLOGY.backend.role.value].compose_runtime
    assert backend_runtime is not None and backend_runtime.command is not None
    assert backend["command"] == list(backend_runtime.command)


def test_compose_publishes_only_gateway_and_keeps_backend_internal(compose: dict[str, Any]) -> None:
    """宿主只能发布网关端口，后端端口只在隔离网络 expose。"""

    backend = compose["services"][_FROZEN_RUNTIME_TOPOLOGY.backend.compose_service_name]
    gateway = compose["services"][_FROZEN_RUNTIME_TOPOLOGY.gateway.compose_service_name]

    assert "ports" not in backend
    assert backend["expose"] == [str(_FROZEN_RUNTIME_TOPOLOGY.backend.internal_http_port)]
    assert gateway["ports"] == []
    assert "expose" not in gateway
    roles = deployment_input_specs_by_role()
    public_bind = roles["public_bindings"].name
    service_environment = json.dumps([backend["environment"], gateway["environment"]])
    assert public_bind not in service_environment
    assert "PUBLIC_IDENTITY" not in service_environment
    gateway_runtime = deployment_image_specs_by_role()[_FROZEN_RUNTIME_TOPOLOGY.gateway.role.value].compose_runtime
    assert gateway_runtime is not None
    assert gateway["restart"] == gateway_runtime.restart_policy


def test_gateway_mounts_only_independent_tls_certificate_and_private_key(compose: dict[str, Any]) -> None:
    """gateway 只读挂载独立 TLS 资产，不获得 backend Secret 或可写宿主目录。"""

    mounts = compose["services"][_FROZEN_RUNTIME_TOPOLOGY.gateway.compose_service_name]["volumes"]
    expected = {binding.container_path: binding.host_environment_name for binding in DEPLOYMENT_TLS_BINDINGS}
    assert len(mounts) == len(expected)
    assert {mount["target"] for mount in mounts} == expected.keys()
    for mount in mounts:
        assert mount.get("type") == "bind"
        target = mount.get("target")
        assert isinstance(target, str) and target in expected
        source = mount.get("source", "")
        match = re.fullmatch(r"\$\{([A-Z][A-Z0-9_]*):\?[^}]+}", source)
        assert match is not None and match.group(1) == expected[target]
        assert mount.get("read_only") is True
        assert mount["bind"] == {"create_host_path": False}


def test_compose_secret_sources_and_backend_mounts_are_exact(compose: dict[str, Any]) -> None:
    """默认 HTTP 的活动 Secret 精确挂载到 backend，条件 CA 留给阶段覆盖文件。"""

    bindings = DEPLOYMENT_SECRET_BINDINGS

    assert set(compose["secrets"]) == {binding.compose_source_name for binding in bindings}
    mounts = compose["services"][_FROZEN_RUNTIME_TOPOLOGY.backend.compose_service_name]["secrets"]
    assert len(mounts) == len(bindings)
    assert {(item["source"], item["target"]) for item in mounts} == {
        (binding.compose_source_name, binding.target_name) for binding in bindings
    }
    assert "secrets" not in compose["services"][_FROZEN_RUNTIME_TOPOLOGY.gateway.compose_service_name]


def test_compose_uses_directional_secrets_and_postgres_roles(compose: dict[str, Any]) -> None:
    """认证方向、token 保护和数据库职责 Secret必须使用独立配置，禁止固定业务 token 回流。"""

    environment = compose["services"][_FROZEN_RUNTIME_TOPOLOGY.backend.compose_service_name]["environment"]

    required_bindings = {
        binding.runtime_environment_name: str(DEPLOYMENT_CONTAINER_FILESYSTEM.secret_target(binding.target_name))
        for binding in DEPLOYMENT_SECRET_BINDINGS
    }
    for name, value in required_bindings.items():
        assert environment[name] == value
    assert "LYRAFLOCK_AI_CONVERSATION_POSTGRES_SECRET_FILE" in environment
    for role in ("IDENTITY", "UPLOAD", "OCR"):
        assert f"LYRAFLOCK_AI_WB_{role}_POSTGRES_SECRET_FILE" in environment
    assert "LYRAFLOCK_AI_AUTH_POSTGRES_SECRET_FILE" not in environment
    assert "LYRAFLOCK_AI_STORAGE_GENERATION" in environment
    assert "LYRAFLOCK_AI_WEB_API_TOKEN" not in environment
    assert "BACKEND_API_TOKEN" not in environment


def test_compose_environment_names_match_settings_and_gateway_contract(compose: dict[str, Any]) -> None:
    """backend 消费 Settings，gateway 只接收来源边界和登记内部目录。"""

    backend_names = compose["services"][_FROZEN_RUNTIME_TOPOLOGY.backend.compose_service_name]["environment"]
    gateway_names = compose["services"][_FROZEN_RUNTIME_TOPOLOGY.gateway.compose_service_name]["environment"]

    assert frozenset(backend_names) == runtime_deployment_environment_names(ConfigDeploymentTarget.COMPOSE)
    edge_policy = load_edge_runtime_policy(ROOT / "deploy/runtime-policy.json")
    gateway_runtime = deployment_image_specs_by_role()["gateway"].compose_runtime
    assert gateway_runtime is not None
    assert set(gateway_names) == {
        edge_policy.acl.source_cidr_environment,
        *gateway_runtime.static_environment_mapping,
    }


def test_compose_binds_registered_state_and_plugin_configuration_without_implicit_host_paths(
    compose: dict[str, Any],
) -> None:
    """backend 只挂载登记状态、控制锁和只读插件配置，宿主卷不得由 Compose 隐式创建。"""

    storage_input = deployment_input_specs_by_derived_value_kind()["application_state"]
    storage_binding = next(
        spec for spec in compose_runtime_directory_specs() if spec.role is RuntimeDirectoryRole.DEPLOYMENT_STORAGE
    )
    assert storage_binding.compose_target is not None
    mounts = compose["services"][_FROZEN_RUNTIME_TOPOLOGY.backend.compose_service_name]["volumes"]
    expected_targets = {
        spec.compose_target.as_posix() for spec in compose_runtime_directory_specs() if spec.compose_target is not None
    } | {OPERATION_LOCK_RUNTIME_TARGET.as_posix(), PLUGIN_CONFIGURATION_RUNTIME_ROOT.as_posix()}
    assert len(mounts) == len(expected_targets)
    assert {mount.get("target") for mount in mounts} == expected_targets
    storage_mount = next(mount for mount in mounts if mount["target"] == storage_binding.compose_target.as_posix())
    assert storage_mount["source"] == f"${{{storage_input.name}:?application state directory required}}"
    plugin_mount = next(mount for mount in mounts if mount["target"] == PLUGIN_CONFIGURATION_RUNTIME_ROOT.as_posix())
    plugin_input = deployment_input_specs_by_derived_value_kind()["plugin_configuration_root"]
    assert plugin_mount["source"] == f"${{{plugin_input.name}:?plugin configuration root required}}"
    assert plugin_mount["read_only"] is True
    assert all(mount["type"] == "bind" and mount["bind"] == {"create_host_path": False} for mount in mounts)
    lock_mount = next(mount for mount in mounts if mount["target"] == OPERATION_LOCK_RUNTIME_TARGET.as_posix())
    assert lock_mount["source"].endswith(f"/{LOCAL_CONTROL_PATH}/{OPERATION_LOCK_FILE_NAME}")


def test_compose_services_enforce_non_root_read_only_runtime(compose: dict[str, Any]) -> None:
    """登记服务使用非 root、只读根、去能力及有界本地日志。"""

    for endpoint, _address in _FROZEN_RUNTIME_TOPOLOGY.service_bindings.values():
        service = compose["services"][endpoint.compose_service_name]
        runtime = deployment_image_specs_by_role()[endpoint.role.value].compose_runtime
        assert runtime is not None
        assert service["user"] == _RUNTIME_UID_GID
        assert service["read_only"] is True
        assert service["security_opt"] == ["no-new-privileges:true"]
        assert service["cap_drop"] == ["ALL"]
        assert service["logging"] == runtime.logging.compose_projection()
        assert "build" not in service
        assert ":-local" not in service["image"]
    mounts = compose["services"][_FROZEN_RUNTIME_TOPOLOGY.backend.compose_service_name]["volumes"]
    assert {mount["target"] for mount in mounts if mount.get("read_only") is True} == {
        OPERATION_LOCK_RUNTIME_TARGET.as_posix(), PLUGIN_CONFIGURATION_RUNTIME_ROOT.as_posix(),
    }
    gateway = compose["services"][_FROZEN_RUNTIME_TOPOLOGY.gateway.compose_service_name]
    gateway_runtime = deployment_image_specs_by_role()[_FROZEN_RUNTIME_TOPOLOGY.gateway.role.value].compose_runtime
    assert gateway_runtime is not None
    assert gateway_runtime.entrypoint is not None and gateway_runtime.command is not None
    assert gateway["entrypoint"] == list(gateway_runtime.entrypoint)
    assert gateway["command"] == list(gateway_runtime.command)


def test_compose_healthcheck_uses_registered_backend_probe(compose: dict[str, Any]) -> None:
    """容器 healthcheck 使用后端镜像登记的探活命令。"""

    backend_runtime = deployment_image_specs_by_role()[_FROZEN_RUNTIME_TOPOLOGY.backend.role.value].compose_runtime
    assert backend_runtime is not None and backend_runtime.healthcheck is not None

    backend = compose["services"][_FROZEN_RUNTIME_TOPOLOGY.backend.compose_service_name]
    assert backend["healthcheck"]["test"] == list(backend_runtime.healthcheck.command)


def test_caddy_routes_only_the_workbench_without_delegating_proxy_identity() -> None:
    """网关按实际连接校验来源，仅转发工作台，并剥离伪造的来源头。"""

    caddy = _read("deploy/Caddyfile")
    edge_policy = load_edge_runtime_policy(ROOT / "deploy/runtime-policy.json")
    tls_by_role = {binding.role: binding for binding in DEPLOYMENT_TLS_BINDINGS}
    certificate = tls_by_role["certificate"].container_path
    private_key = tls_by_role["private_key"].container_path
    allowed_source = edge_policy.acl.source_cidr_environment
    gateway_port = _FROZEN_RUNTIME_TOPOLOGY.gateway.internal_http_port

    assert caddy.count(f"\n:{gateway_port} {{") == 1
    assert f"servers :{gateway_port} {{" in caddy
    assert "protocols h1 h2" in caddy
    assert f"tls {certificate} {private_key} {{" in caddy
    assert (f"protocols {edge_policy.tls.minimum_version} " f"{edge_policy.tls.maximum_version}") in caddy
    assert f"@allowed_source remote_ip {{${allowed_source}}}" in caddy
    assert "trusted_proxies" not in caddy
    assert "path / /assets/* /business-workbench-api /business-workbench-api/*" in caddy
    assert "/internal/v1" not in caddy and " /api/v1" not in caddy
    assert caddy.count("header_up -X-Forwarded-*") == caddy.count("reverse_proxy ") == 2
    assert re.search(r"^\s*header_up\s+X-Forwarded-For\b", caddy, flags=re.MULTILINE) is None
    assert "header_up -X-Real-IP" in caddy
    assert re.search(r"^\s*header_up\s+Authorization\b", caddy, flags=re.MULTILINE) is None
    assert "basic_auth" not in caddy
    assert "file_server" not in caddy
    assert "encode " not in caddy
    assert 'respond "Not Found" 404' in caddy
    assert 'respond "Forbidden" 403' in caddy


def test_gateway_entrypoint_only_validates_allowed_source_boundary() -> None:
    """gateway 启动入口不得读取 Secret，并拒绝空来源、通配和任意全网前缀。"""

    entrypoint = _read("deploy/gateway-entrypoint.sh")
    allowed_source = load_edge_runtime_policy(ROOT / "deploy/runtime-policy.json").acl.source_cidr_environment

    assert allowed_source in entrypoint
    assert ('if [ -z "${' + allowed_source + ':-}" ]') in entrypoint
    assert '"*"|*"/0"|*"/00"|*"/000"' in entrypoint
    assert "tr -d '0123456789abcdefABCDEF:./ '" in entrypoint
    assert "unset HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY http_proxy https_proxy all_proxy no_proxy" in entrypoint
    assert "BACKEND_API_TOKEN" not in entrypoint
    assert "BASIC" not in entrypoint
    assert str(DEPLOYMENT_CONTAINER_FILESYSTEM.secret_mount_root) not in entrypoint
    assert 'exec "$@"' in entrypoint


def test_env_template_has_exact_key_closure_and_no_secret_values() -> None:
    """env 模板必须覆盖部署合同，只保存 Secret 文件路径并保持真实端点为空或占位。"""

    env_template = _read("deploy/env.template")
    values = _env_template_values()
    names = set(values)

    assert names == deployment_environment_names()
    derived_names = {spec.name for spec in deployment_input_specs_by_derived_value_kind().values()}
    assert all(values[name] == "" for name in derived_names)
    for secret_binding in DEPLOYMENT_SECRET_BINDINGS:
        value = values[secret_binding.host_environment_name]
        assert Path(value).name == secret_binding.canonical_file_name
    for tls_binding in DEPLOYMENT_TLS_BINDINGS:
        assert Path(values[tls_binding.host_environment_name]).name == (tls_binding.canonical_file_name)
    assert "LYRAFLOCK_AI_WEB_API_TOKEN=" not in env_template
    assert "FRONTEND_BASIC" not in env_template
    assert "aiat_" not in env_template
    assert "IDENTITY_ACCESS" not in env_template


@pytest.mark.parametrize(("role", "contract_path"), [
    pytest.param(spec.role, spec.runtime_module_contract, id=spec.role)
    for spec in deployment_image_specs_by_role().values() if spec.runtime_module_contract is not None
])
def test_runtime_image_stages_governed_scripts(
    role: str, contract_path: str, tmp_path: Path, production_import_sources: frozenset[str],
) -> None:
    """按镜像声明实际生成脚本，并在同一份清单上核对角色入口、间接依赖和包边界。"""
    output = tmp_path / "runtime-source"
    files = stage_backend_runtime_sources(ROOT, ROOT / contract_path, output)
    assert files and all(path.parts[0] == "scripts" and (output / path).is_file() for path in files)
    _assert_entry_modules_use_installed_packages(files, production_import_sources | {"scripts"})
    if role == "backend":
        assert Path("scripts/operations/runtime/backend_maintenance_probe.py") in files
        assert Path("scripts/operations/runtime/deployment_self_check.py") in files
        assert Path("scripts/operations/runtime/model_configuration.py") in files
        assert all("business_integration" not in path.name for path in files)
    elif role == "operations":
        assert Path("scripts/operations/storage_generation/__main__.py") not in files
        assert Path("scripts/operations/storage_generation/cli.py") not in files
        assert Path("scripts/operations/runtime/config_preflight.py") in files
        assert Path("scripts/operations/runtime/business_integration_probe.py") not in files
        assert all("workbench" not in path.as_posix().lower() for path in files)


def test_docker_contexts_exclude_runtime_state_and_wrong_product_assets() -> None:
    """登记镜像的 Docker context 都排除本地状态并限制构建源码。"""

    backend_ignore = _read("deploy/backend.Dockerfile.dockerignore")
    gateway_ignore = _read("deploy/gateway.Dockerfile.dockerignore")
    root_ignore = _read(".dockerignore")
    required = required_docker_context_ignore_entries()

    assert {spec.relative_path.as_posix() for spec in RUNTIME_ROOT_SPECS} <= set(required)
    assert all(item in root_ignore.splitlines() for item in required)
    for ignore_document in (backend_ignore, gateway_ignore):
        rules = tuple(
            line.strip()
            for line in ignore_document.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )
        assert rules[0] == "**"
        exceptions = tuple(line.removeprefix("!") for line in rules if line.startswith("!"))
        assert all(
            not any(
                exception.removesuffix("/**").rstrip("/") == item
                or exception.startswith(f"{item}/")
                for exception in exceptions
            )
            for item in required
        )


def test_runtime_image_ci_requires_manual_selection_and_uses_the_public_builder() -> None:
    """远端真实镜像验收只接受手工输入，不引入额外候选作业。"""

    workflow = _read(".github/workflows/ci.yml")
    document = yaml.load(workflow, Loader=_UniqueKeyLoader)
    # PyYAML 按 YAML 1.1 解析未加引号的 on，GitHub Actions 将它作为触发器键。
    triggers = document.get("on", document.get(True))
    assert set(triggers) == {"workflow_dispatch"}
    assert triggers["workflow_dispatch"]["inputs"]["runtime_images"]["default"] is False
    jobs = document["jobs"]
    runtime_definition = jobs["runtime-image-candidate"]
    runtime_steps = runtime_definition["steps"]
    runtime_job = "\n".join(
        f"- name: {step['name']}\n{step.get('uses', '')}\n{step.get('run', '')}"
        for step in runtime_steps
    )
    validate_job = "\n".join(step.get("run", "") for step in jobs["validate"]["steps"])
    supply_chain = json.loads(_read("release/supply-chain.lock.json"))
    deployment_tools = supply_chain["deployment_tools"]
    assert isinstance(deployment_tools, dict)
    runtime_policy = json.loads(_read("deploy/runtime-policy.json"))
    control_path = runtime_policy["systemd"]["control_path"]

    assert "needs" not in runtime_definition
    assert runtime_definition["if"] == "${{ inputs.runtime_images }}"
    assert "verify-runtime-images" in runtime_job
    assert workflow.count("verify-runtime-images") == 1
    assert "scripts.operations.container.ci_evidence" in runtime_job
    assert "deploy/deploy.py candidate" not in workflow
    assert "deploy/deploy.py promote" not in workflow
    assert "docker compose" not in workflow
    assert "verify-runtime-images" not in validate_job
    assert "docker buildx" not in validate_job
    assert "docker/setup-buildx-action" not in runtime_job
    assert "docker/build-push-action" not in runtime_job
    assert "docker buildx " not in runtime_job
    assert "matrix" not in runtime_definition.get("strategy", {})
    assert "upload-artifact" not in runtime_job
    image_validation = runtime_job[runtime_job.index("$imageValidation = @'"):]
    assert image_validation.index("Clear-ValidationExecutionOverrides") < image_validation.index(
        "Initialize-BackendDependencies"
    )
    assert (
        "python -B -m scripts.assets exec @assetArguments -- pwsh -NoProfile -Command $imageValidation" in runtime_job
    )
    assert "uv run" not in runtime_job
    assert "'.venv/bin/python'" in runtime_job

    trust_step = "- name: Establish hosted runner control-path trust"
    assert trust_step in runtime_job
    assert "for control_directory in /usr/local/bin /opt; do" in runtime_job
    assert 'test -d "$control_directory"' in runtime_job
    assert 'test ! -L "$control_directory"' in runtime_job
    assert '/usr/bin/sudo /usr/bin/chown --no-dereference root:root -- "$control_directory"' in runtime_job
    assert '/usr/bin/sudo /usr/bin/chmod 0755 -- "$control_directory"' in runtime_job
    assert "/usr/bin/stat --format='%u:%g:%a' -- \"$control_directory\"" in runtime_job
    assert runtime_job.index(trust_step) < runtime_job.index("- name: Prepare external image evidence path")
    assert "/usr/local/bin" in control_path

    buildx, = (step["run"] for step in runtime_steps
               if "scripts.operations.container.install_buildx" in step.get("run", ""))
    assert "-P -S -B -m" in buildx
    assert '--asset-root "$OFFLINE_ASSET_ROOT"' in buildx
    assert "/usr/bin/sudo -n /usr/bin/env" in buildx
    assert "--client-uid" not in buildx and "--client-gid" not in buildx
    assert "'/usr/bin/sudo', '-n', '/usr/bin/env'" in image_validation
    assert "github.com/docker/buildx/releases" not in runtime_job
    assert "/usr/local/lib/docker/cli-plugins" not in runtime_job
    assert all(value not in workflow for value in deployment_tools.values())


def test_manual_ci_runs_one_linux_suite_without_platform_matrix() -> None:
    """Linux 验证使用项目的离线资产和本地准出入口。"""
    jobs = yaml.load(_read(".github/workflows/ci.yml"), Loader=_UniqueKeyLoader)["jobs"]
    validation = jobs["validate"]
    assert validation["runs-on"].startswith("ubuntu-")
    assert "matrix" not in validation.get("strategy", {})
    paths, = (step["run"] for step in validation["steps"] if "VALIDATION_ROOT=$validation_root" in step.get("run", ""))
    assert 'validation_root="${RUNNER_TEMP}/' in paths
    admission, = (step["run"] for step in validation["steps"] if "./scripts/validate_local.ps1" in step.get("run", ""))
    assert "$env:ASSET_BOOTSTRAP_PYTHON -I -S -B" in admission
    assert "'exec' @assetArguments '--' pwsh -NoProfile -File ./scripts/validate_local.ps1" in admission
    assert all(not step.get("uses", "").startswith("actions/setup-python@") for step in validation["steps"])
    assert all(not step.get("uses", "").startswith("actions/setup-node@")
               for job in jobs.values() for step in job.get("steps", ()))


def _non_comment_lines(relative_path: str) -> tuple[str, ...]:
    """读取配置资产并排除不参与语义比较的空行和整行注释。

    参数:
        relative_path（str）表示相对仓库根定位待检查配置文件的路径。

    返回:
        tuple[str, ...]: 保持原顺序、已去除首尾空白的有效配置行。
    """

    return tuple(
        line.strip() for line in _read(relative_path).splitlines() if line.strip() and not line.lstrip().startswith("#")
    )


def _docker_context_copy_sources(dockerfile: str) -> tuple[str, ...]:
    """提取直接来自 build context 的 Dockerfile ``COPY`` source。

    多阶段及合同登记的离线依赖 ``--from`` 不读取宿主源码 context，故不在返回集合中；其他
    外部引用、JSON COPY、``ADD``、变量、通配、绝对路径、点段和非规范 source 仍拒绝。
    离线 context 的锁定成员与 Buildx 绑定由资产准备入口和部署构建入口验证。

    参数:
        dockerfile（str）表示需要按续行与 ``COPY`` 指令规则解析的完整 Dockerfile 文本。

    返回:
        tuple[str, ...]: 按出现顺序列出所有直接来自宿主 build context 的 COPY source。
    """

    try:
        instructions = parse_dockerfile_instructions(dockerfile)
        declarations = dockerfile_stage_declarations(instructions)
    except ValueError as exc:
        raise AssertionError(str(exc)) from exc
    stage_aliases = {
        declaration.alias.casefold()
        for declaration in declarations
        if declaration.alias is not None
    }
    sources: list[str] = []
    for instruction in instructions:
        assert instruction.keyword != "ADD", "正式 Dockerfile 禁止使用可绕过 COPY 闭包的 ADD"
        if instruction.keyword != "COPY":
            continue
        try:
            copy = parse_dockerfile_copy_instruction(instruction)
        except ValueError as exc:
            raise AssertionError(str(exc)) from exc
        if copy.from_stage is not None:
            assert is_canonical_container_stage_alias(copy.from_stage) and (
                copy.from_stage.casefold() in stage_aliases
                or copy.from_stage in {
                    DEPLOYMENT_BACKEND_DEPENDENCY_CONTEXT, DEPLOYMENT_SOURCE_DEPENDENCY_CONTEXT,
                }
            ), f"正式 Dockerfile COPY --from 只能引用已声明 stage 或登记的离线 context: {copy.from_stage!r}"
            continue
        for source in copy.sources:
            _assert_static_context_source(source)
            sources.append(source)
    return tuple(sources)


def _assert_static_context_source(source: str) -> None:
    """要求 build-context COPY source 是可静态审计的规范仓库相对路径。

    参数:
        source（str）表示 Dockerfile 中一个直接来自 build context 的 source token。
    """

    assert is_canonical_deployment_repository_path(
        source
    ), f"正式 Dockerfile COPY source 必须是规范静态仓库相对路径: {source!r}"


def _python_copy_roots(dockerfile: str) -> tuple[frozenset[str], tuple[Path, ...]]:
    """从正式 Docker COPY source 动态发现 package 根与顶层 module。

    import-linter 只能把 package 作为 graph root，不能接受 ``start.py`` 这类顶层 module。
    因此返回值显式区分两类：package 交给 import-linter 覆盖间接边，顶层 module 交给本文件的
    AST 闭包检查覆盖直接边与其他本地顶层 module 的递归边。

    参数:
        dockerfile（str）表示需要发现 build-context Python source 的正式 Dockerfile 文本。

    返回:
        tuple[frozenset[str], tuple[Path, ...]]: package 名闭集，以及按仓库相对路径排序的顶层
        Python module 文件。
    """

    packages: set[str] = set()
    modules: set[Path] = set()
    repository_packages = repository_layout_packages()
    for raw_source in _docker_context_copy_sources(dockerfile):
        source = raw_source
        relative = Path(source)
        if len(relative.parts) == 1 and relative.suffix == ".py":
            modules.add(relative)
            continue
        for package in repository_packages:
            try:
                Path(package.source_path).relative_to(relative)
            except ValueError:
                continue
            packages.add(package.import_name)
    return frozenset(packages), tuple(sorted(modules, key=lambda item: item.as_posix()))


def _expected_default_deny_exceptions(dockerfile: str) -> frozenset[str]:
    """由真实 context COPY source 反推 default-deny dockerignore 的最小例外。"""

    exceptions: set[str] = set()
    for source in _docker_context_copy_sources(dockerfile):
        path = PurePosixPath(source)
        for parent in reversed(path.parents):
            if parent.parts:
                exceptions.add(f"!{parent.as_posix()}/")
        if (ROOT / Path(source)).is_dir():
            exceptions.update({f"!{source}/", f"!{source}/**"})
        else:
            exceptions.add(f"!{source}")
    return frozenset(exceptions)


def _allowlist_exception_covers(pattern: str, relative_path: str) -> bool:
    """判断一个受限正向例外是否会重新纳入给定仓库相对路径。"""

    value = pattern.removeprefix("!")
    if value.endswith("/**"):
        root = value.removesuffix("/**").rstrip("/")
        return relative_path == root or relative_path.startswith(f"{root}/")
    return relative_path.rstrip("/") == value.rstrip("/")


def _assert_entry_modules_use_installed_packages(
    entry_modules: tuple[Path, ...],
    governed_packages: frozenset[str],
) -> None:
    """递归检查正式顶层 module 的本地 import 闭包不接入宿主安装器和测试代码。

    顶层 module 的动态 import 无法由 import-linter 建图，故一律失败关闭；普通本地 package
    import 必须属于 production contract 的 source_modules，其他本地顶层 module 则继续递归。

    参数:
        entry_modules（tuple[Path, ...]）表示 Docker 从 build context 复制的顶层 Python 文件。
        governed_packages（frozenset[str]）表示 import-linter 已覆盖间接依赖的正式 package 根。
    """

    pending = list(entry_modules)
    visited: set[Path] = set()
    forbidden = {"deploy", "tests", "devtools"}
    while pending:
        relative = pending.pop()
        if relative in visited:
            continue
        visited.add(relative)
        tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"), filename=relative.as_posix())
        imported_roots: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported_roots.update(alias.name.partition(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported_roots.add(node.module.partition(".")[0])
            elif isinstance(node, ast.Call):
                is_dynamic_import = (
                    isinstance(node.func, ast.Name)
                    and node.func.id == "__import__"
                    or isinstance(node.func, ast.Attribute)
                    and node.func.attr == "import_module"
                )
                assert (
                    not is_dynamic_import
                ), f"正式顶层 module {relative.as_posix()} 禁止使用无法纳入静态闭包的动态 import"

        assert imported_roots.isdisjoint(forbidden), (
            f"正式顶层 module {relative.as_posix()} 不得导入安装器或测试包: " f"{sorted(imported_roots & forbidden)}"
        )
        for imported_root in imported_roots:
            local_package = ROOT / imported_root / "__init__.py"
            local_module = Path(f"{imported_root}.py")
            if local_package.is_file() or (ROOT / "src" / imported_root / "__init__.py").is_file():
                assert imported_root in governed_packages, (
                    f"正式顶层 module {relative.as_posix()} 导入的本地 package 未纳入 production "
                    f"正式包约束: {imported_root}"
                )
            elif (ROOT / local_module).is_file():
                pending.append(local_module)


@pytest.fixture(scope="module")
def production_import_sources() -> frozenset[str]:
    """读取生产依赖约束实际覆盖的包，保留对重复声明的诊断。"""
    parser = configparser.ConfigParser(interpolation=None, strict=True)
    parser.read(ROOT / ".importlinter", encoding="utf-8")
    section = "importlinter:contract:wheel_excludes_host_installers"
    values = [line.strip() for line in parser.get(section, "source_modules").splitlines() if line.strip()]
    assert len(values) == len(set(values)), f"{section}.source_modules 不得重复"
    return frozenset(values)


def test_formal_docker_artifacts_do_not_directly_copy_lyraflock_server_or_ui() -> None:
    """backend、operations 与 gateway 的构建上下文只包含受控输入，不直接复制开发工具或 UI。"""

    backend = _read("deploy/backend.Dockerfile")
    gateway = _read("deploy/gateway.Dockerfile")

    for relative_path, source in (
        ("deploy/backend.Dockerfile", backend),
        ("deploy/gateway.Dockerfile", gateway),
    ):
        context_sources = _docker_context_copy_sources(source)
        assert context_sources, f"{relative_path} 必须保留可审计的显式 COPY source"
        assert all(item not in {".", "./", "*"} for item in context_sources)
        assert all("*" not in item for item in context_sources)
        assert all(not item.rstrip("/").startswith("business_workbench") for item in context_sources)
        assert all(not item.rstrip("/").startswith("devtools") for item in context_sources)

    forbidden_roots = {
        *required_docker_context_ignore_entries(),
        ".github",
        "contracts",
        "devtools",
        "docs",
        "release",
        "tests",
    }
    for role, dockerfile, ignore_path in (
        ("backend", backend, "deploy/backend.Dockerfile.dockerignore"),
        ("gateway", gateway, "deploy/gateway.Dockerfile.dockerignore"),
    ):
        lines = _non_comment_lines(ignore_path)
        assert lines[0] == "**"
        exceptions = frozenset(line for line in lines if line.startswith("!"))
        assert exceptions == _expected_default_deny_exceptions(dockerfile)
        assert not {
            (exception, forbidden)
            for exception in exceptions
            for forbidden in forbidden_roots
            if _allowlist_exception_covers(exception, forbidden)
        }, f"{role} Docker context 正向例外不得覆盖本地状态或非构建输入类别"


@pytest.mark.parametrize(
    ("dockerfile", "message"),
    (
        ("FROM scratch\nADD app /app\n", "ADD"),
        ("FROM scratch\nCOPY ${SOURCE_ROOT} /app\n", "规范静态仓库相对路径"),
        ("FROM scratch\nCOPY app* /app\n", "规范静态仓库相对路径"),
        ("FROM scratch\nCOPY app[12] /app\n", "规范静态仓库相对路径"),
        ("FROM scratch\nCOPY ../app /app\n", "规范静态仓库相对路径"),
        ("FROM scratch\nCOPY /app /app\n", "规范静态仓库相对路径"),
        ("FROM scratch\nCOPY . /app\n", "规范静态仓库相对路径"),
        ('FROM scratch\nCOPY ["app", "/app"]\n', "JSON COPY"),
        ("FROM scratch\nCOPY --from=external /app /app\n", "已声明 stage"),
        ("FROM scratch AS builder\nCOPY --from=0 /app /app\n", "已声明 stage"),
        ("FROM scratch AS builder\nCOPY --from=${STAGE} /app /app\n", "已声明 stage"),
    ),
)
def test_formal_docker_parser_rejects_unbounded_context_sources(
    dockerfile: str,
    message: str,
) -> None:
    """动态、宽范围或未解析的 source 不能静默退出 生产到开发包 门禁。"""

    with pytest.raises(AssertionError, match=message):
        _docker_context_copy_sources(dockerfile)


@pytest.mark.parametrize("copy_from", (
    "builder", DEPLOYMENT_BACKEND_DEPENDENCY_CONTEXT, DEPLOYMENT_SOURCE_DEPENDENCY_CONTEXT,
))
def test_formal_docker_parser_excludes_only_explicit_multistage_copy(copy_from: str) -> None:
    """显式 stage 或登记依赖 context 与宿主源码分开核验，不能省略真正的源码 COPY。"""

    dockerfile = "\n".join(
        (
            "FROM scratch AS builder",
            "COPY app /build/app",
            "FROM scratch",
            f"COPY --chown=10001:10001 --from={copy_from} /build/app /app",
        )
    )

    assert _docker_context_copy_sources(dockerfile) == ("app",)


def test_formal_compose_does_not_publish_or_mount_development_assets() -> None:
    """正式 Compose 只启动一个工作台服务，不能挂载源码或临时调试入口。"""

    compose = _read("deploy/docker-compose.yml")
    normalized = compose.replace("\\", "/")

    assert normalized.count('["python", "-m", "lyraflock_server"]') == 1
    assert "devtools" not in normalized and "enable-business-entry" not in normalized
    assert "src/business_workbench" not in normalized
    assert re.search(r"(?m)^\s{2}workbench(?:[-_][A-Za-z0-9_.-]+)?:\s*$", compose) is None


def test_every_formal_python_copy_root_is_covered_by_production_development_exclusion(
    production_import_sources: frozenset[str],
) -> None:
    """backend 从构建上下文复制的 Python 包和顶层模块均受生产依赖约束。"""
    copied_packages, copied_modules = _python_copy_roots(_read("deploy/backend.Dockerfile"))
    assert copied_packages
    assert copied_modules
    assert copied_packages - {"scripts"} <= production_import_sources, (
        "backend Docker COPY 的 Python 包缺少生产依赖约束: "
        f"{sorted(copied_packages - production_import_sources - {'scripts'})}"
    )
    _assert_entry_modules_use_installed_packages(copied_modules, production_import_sources)
